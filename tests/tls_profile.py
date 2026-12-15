"""Qualify the mounted profile with the image's real libpq client, never mocks."""
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from tls_pki import generate
from tls_wire import observe


ROOT = Path(__file__).resolve().parents[1]


def validate_url(url, plaintext_probe=False):
    parsed = urlsplit(url)
    options = parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True)
    assert parsed.scheme == 'postgresql' and parsed.port == 5432
    assert parsed.username == 'postgres' and parsed.password is None
    assert parsed.path == '/lakekeeper'
    assert set(options) <= {'sslmode', 'sslrootcert', 'connect_timeout', 'hostaddr',
                            'ssl_min_protocol_version', 'ssl_max_protocol_version'}
    assert all(len(values) == 1 for values in options.values())
    assert options['sslmode'] == [('disable' if plaintext_probe else 'verify-full')]
    assert options['sslrootcert'][0].startswith('/run/tls/')
    return url


def url(host='postgres', ca='trusted', **options):
    return validate_url(f'postgresql://postgres@{host}:5432/lakekeeper?' + urlencode({
        'sslmode': 'verify-full', 'sslrootcert': f'/run/tls/{ca}.crt',
        'connect_timeout': '3', 'ssl_min_protocol_version': 'TLSv1.3', **options}))


class Profile:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.runtime = os.environ.get('CONTAINER_RUNTIME', 'podman')
        self.image = os.environ.get('IMAGE', 'localhost/postgresql-lakekeeper-ubi:development')
        self.prefix = 'pg-tls-' + secrets.token_hex(6)
        self.server = self.prefix + '-server'
        self.client = self.prefix + '-client'
        self.network = self.prefix + '-net'
        self.volumes = [self.prefix + suffix for suffix in ('-data', '-server-tls', '-client-tls')]
        self.password = secrets.token_hex(24)
        self.client_policy = '/run/tls/hybrid-pq.cnf'
        self.rows = []
        self.created_containers = set()
        self.created_volumes = []
        self.created_network = False
        self.report = {'revision': os.environ.get('GITHUB_SHA', 'local'), 'scope': 'PQ Step 1 and Phase A identity; psql/libpq, not Lakekeeper SQLx',
                       'image': self.image, 'coverage': self.rows, 'complete': False}

    def command(self, *args, check=True):
        result = subprocess.run(list(map(str, args)), capture_output=True, text=True, timeout=120)
        if result.returncode:
            diagnostics = ROOT / '.runtime' / 'tls-diagnostics.log'
            diagnostics.parent.mkdir(exist_ok=True)
            with diagnostics.open('a') as stream:
                stream.write(result.stderr.replace(self.password, '[REDACTED]'))
        if check and result.returncode:
            # Do not print command arguments, environment, PEMs or unfiltered logs.
            raise RuntimeError(f'command failed ({args[0]}), exit {result.returncode}')
        return result

    def run(self, *args, **kwargs):
        return self.command(self.runtime, *args, **kwargs)

    def hardened(self):
        option = 'no-new-privileges' if 'podman' in self.runtime else 'no-new-privileges:true'
        return ['--read-only', '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777',
                '--cap-drop', 'ALL', '--security-opt', option]

    def stage(self, source, volume):
        # Only this role's files are mounted; no signing key or sibling key directory.
        self.run('run', '--rm', '--network', 'none', '--user', '0',
                 '--mount', f'type=bind,src={source},dst=/source,readonly',
                 '--mount', f'type=volume,src={volume},dst=/target',
                 '--entrypoint', 'sh', self.image, '-ceu',
                 'rm -f /target/*; cp /source/* /target/; chown 0:0 /target/*; '
                 'chmod 0444 /target/*; '
                 'for f in /target/*.key /target/password /target/pgpass; do '
                 'test ! -f "$f" || chmod 0440 "$f"; done; '
                 'if test -f /target/pgpass; then chown 26:0 /target/pgpass; chmod 0400 /target/pgpass; fi')

    def select(self, leaf):
        self.stage(self.directory / leaf, self.volumes[1])

    def start(self, profile=None, legacy=False):
        self.run('rm', '-f', self.server, check=False)
        policy = ['--env', 'POSTGRESQL_TLS_LEGACY_OUTSIDE_CLIENTS=' + str(legacy).lower()]
        if profile is not None:
            policy += ['--env', 'POSTGRESQL_CRYPTO_PROFILE=' + profile]
        self.run('run', '-d', '--name', self.server, '--network', self.network,
                 '--network-alias', 'postgres', '--network-alias', 'alias', *self.hardened(),
                 '--mount', f'type=volume,src={self.volumes[0]},dst=/var/lib/pgsql',
                 '--mount', f'type=volume,src={self.volumes[1]},dst=/run/tls,readonly',
                 '--env', 'POSTGRES_DB=lakekeeper',
                 '--env', 'POSTGRES_PASSWORD_FILE=/run/tls/password',
                 '--env', 'POSTGRESQL_TLS_CERT_FILE=/run/tls/server.crt',
                 '--env', 'POSTGRESQL_TLS_KEY_FILE=/run/tls/server.key', *policy, self.image)
        self.created_containers.add(self.server)

    def ready(self):
        for _ in range(90):
            process = self.run('exec', self.server, 'cat', '/proc/1/comm', check=False)
            if process.stdout.strip() == 'postgres' and self.run('exec', self.server, 'pg_isready', '-h', '/tmp', check=False).returncode == 0:
                return
            time.sleep(1)
        raise RuntimeError('server readiness timeout')

    def query(self, connection=None, sql='SELECT 1', plaintext_probe=False):
        connection = validate_url(connection or url(), plaintext_probe)
        return self.run('exec', '--env', 'OPENSSL_CONF=' + self.client_policy, self.client,
                        'psql', '-XwqAt', connection,
                        '-v', 'ON_ERROR_STOP=1', '-c', sql, check=False)

    def control(self, connection=None):
        result = self.query(connection, "SELECT ssl || '|' || version FROM pg_stat_ssl WHERE pid=pg_backend_pid()")
        assert result.returncode == 0 and result.stdout.strip() in ('true|TLSv1.2', 'true|TLSv1.3'), 'verified SQL control failed: ' + result.stderr.replace(self.password, '[REDACTED]')
        return result.stdout.strip()

    def record(self, case, result, oracle, before, after, listener='postgres:5432'):
        assert result.returncode != 0 and re.search(oracle, result.stderr, re.I), f'{case}: missing expected rejection'
        assert 'password authentication failed' not in result.stderr.lower()
        # Only error lines, with no supplied credentials or PEM data, enter evidence.
        error = result.stderr.strip().replace(self.password, '[REDACTED]')
        assert 'PRIVATE KEY' not in error
        self.rows.append({'client': 'image psql/libpq', 'listener': listener, 'case': case,
                          'exit': result.returncode, 'error': error,
                          'control_before': before, 'control_after': after, 'result': 'rejected'})
        print(f'TLS PASS {case}: exit={result.returncode}, oracle={oracle}', flush=True)

    def client_negative(self, case, connection, oracle, plaintext_probe=False):
        before = self.control()
        result = self.query(connection, plaintext_probe=plaintext_probe)
        after = self.control()
        self.record(case, result, oracle, before, after)

    def plaintext_connection(self, address=None):
        # The sole intentional plaintext probe. Never used for a positive operation.
        options = {'sslmode': 'disable', 'sslrootcert': '/run/tls/trusted.crt', 'connect_timeout': '3'}
        if address:
            options['hostaddr'] = address
        connection = 'postgresql://postgres@postgres:5432/lakekeeper?' + urlencode(options)
        return connection

    def plaintext(self, address=None):
        self.client_negative('plaintext-' + (address or 'DNS'), self.plaintext_connection(address),
                             r'no pg_hba.conf entry.*no encryption', plaintext_probe=True)

    def server_negative(self, leaf, oracle):
        before = self.control()
        self.run('stop', self.server)
        self.select(leaf)
        self.start()
        self.ready()
        result = self.query()
        cleartext = self.query(self.plaintext_connection(), plaintext_probe=True)
        self.run('stop', self.server)
        self.select('valid')
        self.start()
        self.ready()
        after = self.control()
        self.record(leaf, result, oracle, before, after)
        self.record(leaf + '-plaintext', cleartext, r'no pg_hba.conf entry.*no encryption', before, after)

    def inspect(self):
        server = json.loads(self.run('inspect', self.server).stdout)[0]
        client = json.loads(self.run('inspect', self.client).stdout)[0]
        for obj, expected in ((server, self.volumes[1]), (client, self.volumes[2])):
            tls = [m for m in obj['Mounts'] if m['Destination'] == '/run/tls']
            assert len(tls) == 1 and tls[0]['Name'] == expected and not tls[0]['RW']
            assert obj['HostConfig']['ReadonlyRootfs']
            assert obj['Config']['User'] == '26:0'
            assert 'ALL' in [c.upper() for c in obj['HostConfig']['CapDrop']]
            assert any(x.startswith('no-new-privileges') for x in obj['HostConfig']['SecurityOpt'])
            assert not obj['HostConfig'].get('PortBindings')
            assert not any(e.startswith(('PGPASSWORD=', 'POSTGRES_PASSWORD=')) for e in obj['Config']['Env'])
        for container, paths in ((self.server, ['/run/tls/pgpass', '/authority/trusted.key', '/run/tls/catalog.key']),
                                 (self.client, ['/run/tls/server.key', '/run/tls/password', '/authority/trusted.key'])):
            for path in paths:
                assert self.run('exec', container, 'test', '-r', path, check=False).returncode != 0
        assert self.run('exec', self.server, 'stat', '-c', '%u:%g:%a', '/run/tls/server.key').stdout.strip() == '0:0:440'
        # A separate client namespace must not have access to the server's local socket.
        assert self.run('exec', self.client, 'test', '-S', '/tmp/.s.PGSQL.5432', check=False).returncode != 0
        settings = self.query(sql="SELECT name,setting FROM pg_settings WHERE name IN ('ssl','ssl_min_protocol_version','ssl_max_protocol_version','ssl_cert_file','ssl_key_file','port','unix_socket_directories') ORDER BY name")
        parsed = dict(line.split('|', 1) for line in settings.stdout.splitlines())
        assert parsed == {'ssl': 'on', 'ssl_min_protocol_version': 'TLSv1.3', 'ssl_max_protocol_version': 'TLSv1.3',
                          'ssl_cert_file': '/run/tls/server.crt', 'ssl_key_file': '/run/tls/server.key',
                          'port': '5432', 'unix_socket_directories': '/tmp'}
        hba = self.query(sql="SELECT type,address,auth_method FROM pg_hba_file_rules ORDER BY rule_number")
        assert hba.stdout.splitlines() == ['local||trust', 'hostssl|0.0.0.0|scram-sha-256', 'hostssl|::|scram-sha-256']
        sockets = {}
        for family in ('tcp', 'tcp6'):
            rows = self.run('exec', self.server, 'cat', '/proc/net/' + family).stdout.splitlines()[1:]
            listeners = [r.split()[1] for r in rows if r.split()[3] == '0A']
            # Docker's embedded DNS is the runtime's loopback resolver, not an image listener.
            app = [r for r in listeners if r.split(':')[0] != '0B00007F']
            assert app == [('00000000' if family == 'tcp' else '0' * 32) + ':1538'], app
            sockets[family] = app
        self.report.update(settings=parsed, sockets=sockets, mounts_and_secret_isolation='passed',
                           unix_socket='owner-approved Phase A plaintext exception: container-local /tmp only; network clients require verify-full TLS')
        network = server['NetworkSettings']['Networks'][self.network]
        for address in (network['IPAddress'], network['GlobalIPv6Address']):
            assert address
            self.control(url(hostaddr=address))
            self.plaintext(address)

    def execute(self):
        self.report['certificates'] = generate(self.directory)
        # UBI's stock client policy can omit hybrid groups even with OpenSSL 3.5.
        # Qualify explicit client policies, resolved from the same profile registry.
        for line in (ROOT / 'container/crypto-profiles.conf').read_text().splitlines():
            if line and not line.startswith('#'):
                name, minimum, maximum, groups, suites, legacy = line.split('|')
                config = ('openssl_conf = init\n[init]\nssl_conf = ssl\n[ssl]\nsystem_default = policy\n'
                          f'[policy]\nGroups = {groups}\nMinProtocol = {minimum}\nMaxProtocol = {maximum}\n'
                          f'Ciphersuites = {suites}\nCipherString = {legacy}\n')
                (self.directory / 'client' / (name + '.cnf')).write_text(config)
        for name in self.report['certificates']:
            (self.directory / name / 'password').write_text(self.password)
        (self.directory / 'client' / 'pgpass').write_text(f'*:5432:lakekeeper:postgres:{self.password}\n')
        self.report['trust_anchors'] = {name: self.command('openssl', 'x509', '-in',
            self.directory / 'client' / f'{name}.crt', '-noout', '-fingerprint', '-sha256',
            '-dates', '-subject').stdout.strip() for name in ('trusted', 'unrelated')}
        self.run('network', 'create', '--ipv6', self.network)
        self.created_network = True
        for volume in self.volumes:
            self.run('volume', 'create', volume)
            self.created_volumes.append(volume)
        self.select('valid')
        self.stage(self.directory / 'client', self.volumes[2])
        self.run('run', '-d', '--name', self.client, '--network', self.network, *self.hardened(),
                 '--mount', f'type=volume,src={self.volumes[2]},dst=/run/tls,readonly',
                 '--env', 'PGPASSFILE=/run/tls/pgpass', '--env', 'OPENSSL_CONF=' + self.client_policy, '--entrypoint', 'sleep', self.image, 'infinity')
        self.created_containers.add(self.client)
        self.start()
        self.ready()
        self.control()
        self.report['architecture'] = json.loads(self.run('image', 'inspect', self.image).stdout)[0]['Architecture']
        self.report['image_id'] = json.loads(self.run('image', 'inspect', self.image).stdout)[0]['Id']
        self.report['client_version'] = self.run('exec', self.client, 'psql', '--version').stdout.strip()
        self.inspect()
        self.crypto_contract()
        self.plaintext()
        for case, connection, oracle in (
            ('wrong-client-ca', url(ca='unrelated'), r'certificate verify failed'),
            ('alias-not-in-san', url(host='alias'), r'does not match host name'),
            ('missing-ca', url(ca='missing'), r'root certificate file.*does not exist'),
            ('malformed-ca', url(ca='malformed'), r'could not read root certificate file')):
            self.client_negative(case, connection, oracle)
        for leaf, oracle in (('wrong-root', r'certificate verify failed'),
                             ('wrong-san', r'does not match host name'),
                             ('other-service', r'does not match host name'),
                             ('expired', r'certificate verify failed'),
                             ('future', r'certificate verify failed')):
            self.server_negative(leaf, oracle)
        self.rotate()
        self.fail_closed()
        self.inspect()
        self.report['complete'] = True

    def negotiated(self, profile, expected_group, offered=None):
        network = json.loads(self.run('inspect', self.server).stdout)[0]['NetworkSettings']['Networks'][self.network]
        with observe(network['Gateway'], network['IPAddress']) as (port, future):
            result = self.query(url(hostaddr=network['Gateway']),
                                "SELECT version,cipher FROM pg_stat_ssl WHERE pid=pg_backend_pid()")
            assert result.returncode == 0, 'verify-full libpq negotiation failed'
            selected = future.result(timeout=20)
        assert selected['group'] == expected_group, selected
        # OpenSSL TLS 1.3 and PostgreSQL use the same IANA cipher spelling.
        assert result.stdout.strip() == selected['protocol'] + '|' + selected['cipher']
        self.rows.append({'client': 'image psql/libpq verify-full', 'client_policy': self.client_policy, 'case': profile, 'listener': 'postgres:5432',
                          'relay': f"{network['Gateway']}:{port}",
                          'result': 'passed', **selected})
        print(f"TLS PASS {profile}: psql negotiated {selected}", flush=True)
        args = ['openssl', 's_client', '-starttls', 'postgres', '-connect', 'postgres:5432',
                '-CAfile', '/run/tls/trusted.crt', '-verify_hostname', 'postgres',
                '-verify_return_error', '-tls1_3', '-brief']
        if offered:
            args += ['-groups', offered]
        probe = self.run('exec', '-i', '--env', 'OPENSSL_CONF=' + self.client_policy, self.client, *args, check=False)
        output = probe.stdout + probe.stderr
        assert probe.returncode == 0 and 'TLSv1.3' in output and expected_group in output, output
        self.rows.append({'client': 'image openssl s_client -starttls postgres verify_hostname',
                          'case': profile, 'result': 'passed', 'negotiated': output.strip()})

    def crypto_contract(self):
        registry = (ROOT / 'container/crypto-profiles.conf').read_bytes()
        import hashlib
        self.report['profile_digest'] = hashlib.sha256(registry).hexdigest()
        self.report['openssl'] = self.run('exec', self.client, 'openssl', 'version', '-a').stdout.strip()
        expected = {}
        for line in registry.decode().splitlines():
            if line and not line.startswith('#'):
                name, minimum, maximum, groups, suites, legacy = line.split('|')
                expected[name] = {'ssl_min_protocol_version': minimum, 'ssl_max_protocol_version': maximum,
                                  'ssl_groups': groups, 'ssl_tls13_ciphers': suites, 'ssl_ciphers': legacy}
        self.negotiated('hybrid-pq-default', 'X25519MLKEM768', 'X25519MLKEM768')
        tls12 = url(ssl_min_protocol_version='TLSv1.2', ssl_max_protocol_version='TLSv1.2')
        self.client_negative('TLS1.2-default-refused', tls12, r'protocol version')
        # Restrict the real client to the explicit classical profile for fallback.
        self.client_policy = '/run/tls/classical-compat.cnf'
        try:
            self.negotiated('hybrid-pq-classical-fallback', 'X25519', 'X25519')
        finally:
            self.client_policy = '/run/tls/hybrid-pq.cnf'
        for profile in ('classical-compat', 'hybrid-pq'):
            self.run('stop', self.server)
            self.start(profile)
            self.ready()
            settings = self.query(sql="SELECT name,setting FROM pg_settings WHERE name IN ('ssl_min_protocol_version','ssl_max_protocol_version','ssl_groups','ssl_tls13_ciphers','ssl_ciphers')")
            actual = dict(line.split('|', 1) for line in settings.stdout.splitlines())
            assert actual == expected[profile], actual
            logs = self.run('logs', self.server)
            startup = logs.stdout + logs.stderr
            for field in ('profile=' + profile, 'digest=' + self.report['profile_digest'],
                          'groups=' + actual['ssl_groups'], 'min=TLSv1.3 max=TLSv1.3'):
                assert field in startup, 'missing startup policy evidence: ' + field
            self.report.setdefault('crypto_settings', {})[profile] = actual
            group = 'X25519' if profile == 'classical-compat' else 'X25519MLKEM768'
            self.negotiated(profile + '-restart', group)
            if profile == 'classical-compat':
                rejected = self.run('exec', self.client, 'openssl', 's_client', '-starttls', 'postgres',
                                    '-connect', 'postgres:5432', '-CAfile', '/run/tls/trusted.crt',
                                    '-verify_hostname', 'postgres', '-verify_return_error',
                                    '-tls1_3', '-groups', 'X25519MLKEM768', check=False)
                assert rejected.returncode != 0 and 'handshake failure' in rejected.stderr.lower()
                self.rows.append({'case': 'classical-compat-excludes-MLKEM', 'result': 'rejected'})
        # This isolated instance represents a dedicated outside-only listener.
        self.run('stop', self.server)
        self.start(legacy=True)
        self.ready()
        assert self.control(tls12) == 'true|TLSv1.2'
        legacy = self.query(tls12, "SELECT version,cipher FROM pg_stat_ssl WHERE pid=pg_backend_pid()")
        version, cipher = legacy.stdout.strip().split('|')
        assert cipher in expected['hybrid-pq']['ssl_ciphers'].split(':')
        self.rows.append({'case': 'outside-only-explicit-TLS1.2', 'result': 'passed',
                          'protocol': version, 'cipher': cipher})
        self.run('stop', self.server)
        self.start()
        self.ready()
        self.client_negative('TLS1.2-refused-after-opt-in-removed', tls12, r'protocol version')
        for profile in ('unknown', '', 'cnsa2'):
            self.run('stop', self.server)
            self.start(profile)
            for _ in range(30):
                state = json.loads(self.run('inspect', self.server).stdout)[0]['State']
                if not state['Running']:
                    break
                time.sleep(1)
            assert not state['Running'] and state['ExitCode'] != 0
            logs = self.run('logs', self.server)
            assert 'unknown or unavailable crypto profile' in logs.stdout + logs.stderr
            assert self.query().returncode != 0
            self.rows.append({'case': 'invalid-profile-' + repr(profile), 'result': 'refused startup'})
        self.start()
        self.ready()

    def fingerprint(self):
        # Strict verification even for inspection: never a verification-off diagnostic.
        result = self.run('exec', self.client, 'sh', '-c',
                          'openssl s_client -starttls postgres -connect postgres:5432 '
                          '-CAfile /run/tls/trusted.crt -verify_hostname postgres '
                          '-verify_return_error </dev/null', check=False)
        assert result.returncode == 0
        cert = subprocess.run(['openssl', 'x509', '-noout', '-fingerprint', '-sha256'],
                              input=result.stdout, text=True, capture_output=True, check=True)
        return cert.stdout.strip()

    def rotate(self):
        for leaf in ('rotated', 'valid'):
            before = self.control()
            self.select(leaf)
            self.run('kill', '--signal', 'HUP', self.server)
            expected = self.report['certificates'][leaf].splitlines()[0]
            for _ in range(30):
                if self.fingerprint().lower() == expected.lower():
                    break
                time.sleep(0.2)
            else:
                raise AssertionError('reload did not present the new certificate')
            after = self.control()
            self.rows.append({'client': 'image psql/libpq and verified OpenSSL',
                              'listener': 'postgres:5432', 'case': 'reload-' + leaf,
                              'control_before': before, 'control_after': after, 'result': 'passed'})

    def fail_closed(self):
        for filename, mutation, oracle in (
            ('server.crt', 'missing', 'POSTGRESQL_TLS_CERT_FILE must be a regular file'),
            ('server.key', 'missing', 'POSTGRESQL_TLS_KEY_FILE must be a regular file'),
            ('server.crt', 'malformed', 'could not load server certificate file'),
            ('server.key', 'malformed', 'could not load private key file')):
            before = self.control()
            source = self.directory / 'broken'
            shutil.copytree(self.directory / 'valid', source)
            target = source / filename
            if mutation == 'missing':
                target.unlink()
            else:
                target.write_text('malformed TLS material\n')
            self.run('stop', self.server)
            self.stage(source, self.volumes[1])
            self.start()
            for _ in range(30):
                state = json.loads(self.run('inspect', self.server).stdout)[0]['State']
                if not state['Running']:
                    break
                time.sleep(1)
            assert not state['Running'] and state['ExitCode'] != 0
            logs = self.run('logs', self.server).stdout + self.run('logs', self.server).stderr
            assert oracle in logs and self.password not in logs and 'PRIVATE KEY' not in logs
            # No usable old/default TCP listener after the failed restart.
            assert self.query(self.plaintext_connection(), plaintext_probe=True).returncode != 0
            self.select('valid')
            self.start()
            self.ready()
            after = self.control()
            self.plaintext()
            self.rows.append({'client': 'image startup and psql/libpq', 'listener': 'postgres:5432',
                              'case': mutation + '-' + filename, 'result': 'refused startup',
                              'error': oracle, 'exit': state['ExitCode'],
                              'control_before': before, 'control_after': after})
            shutil.rmtree(source)

    def cleanup(self):
        results = []
        for name in sorted(self.created_containers):
            results.append(self.run('rm', '-fv', name, check=False))
        for volume in self.created_volumes:
            results.append(self.run('volume', 'rm', '-f', volume, check=False))
        if self.created_network:
            results.append(self.run('network', 'rm', self.network, check=False))
        assert all(r.returncode == 0 for r in results), 'TLS resource cleanup failed'


def main():
    os.umask(0o077)
    runtime = ROOT / '.runtime'
    runtime.mkdir(exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='tls-', dir=runtime))
    profile = Profile(directory)

    def interrupted(signum, _frame):
        raise SystemExit(128 + signum)

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupted)
    try:
        profile.execute()
    finally:
        output = Path(os.environ.get('TLS_REPORT', runtime / 'tls-coverage.json'))
        output.parent.mkdir(parents=True, exist_ok=True)
        try:
            output.write_text(json.dumps(profile.report, indent=2) + '\n')
        finally:
            try:
                profile.cleanup()
            finally:
                shutil.rmtree(directory)


if __name__ == '__main__':
    main()
