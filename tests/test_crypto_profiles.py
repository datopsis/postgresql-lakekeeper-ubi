"""Fail-closed registry validation and public ServerHello parser regressions."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tls_wire import HELLO_RETRY_RANDOM, server_hello


ROOT = Path(__file__).resolve().parents[1]
REGISTRY = (ROOT / 'container/crypto-profiles.conf').read_text()


class CryptoProfilesTests(unittest.TestCase):
    def resolve(self, text=REGISTRY, **environment):
        with tempfile.NamedTemporaryFile(mode='w') as registry:
            registry.write(text)
            registry.flush()
            return subprocess.run(['sh', '-ec',
                'fatal() { echo "$*" >&2; exit 1; }; . "$1"; resolve_crypto_profile "$2"',
                'sh', str(ROOT / 'container/crypto-profile.sh'), registry.name],
                env={**os.environ, 'POSTGRESQL_CRYPTO_PROFILE': 'hybrid-pq',
                     'POSTGRESQL_TLS_LEGACY_OUTSIDE_CLIENTS': 'false', **environment},
                capture_output=True, text=True)

    def test_select_and_restart_policy(self):
        for profile in ('hybrid-pq', 'classical-compat'):
            result = self.resolve(POSTGRESQL_CRYPTO_PROFILE=profile)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('profile=' + profile, result.stderr)
            self.assertIn('min=TLSv1.3 max=TLSv1.3', result.stderr)
            groups = result.stderr.split('groups=')[1].split()[0]
            self.assertEqual('X25519MLKEM768' in groups, profile == 'hybrid-pq')
        legacy = self.resolve(POSTGRESQL_TLS_LEGACY_OUTSIDE_CLIENTS='true')
        self.assertEqual(legacy.returncode, 0, legacy.stderr)
        self.assertIn('min=TLSv1.2 max=TLSv1.3', legacy.stderr)

    def test_unknown_empty_unavailable_and_invalid_opt_in(self):
        for profile in ('', 'unknown', 'cnsa2', 'hybrid-pq\n'):
            self.assertNotEqual(self.resolve(POSTGRESQL_CRYPTO_PROFILE=profile).returncode, 0)
        for value in ('', '1', 'TRUE', 'yes'):
            self.assertNotEqual(self.resolve(POSTGRESQL_TLS_LEGACY_OUTSIDE_CLIENTS=value).returncode, 0)

    def test_registry_mutations_fail_closed(self):
        for text in (REGISTRY.replace('TLSv1.3', 'TLSv1.2'),
                     REGISTRY.replace('X25519:', 'unknown:'),
                     REGISTRY.replace('prime256v1', 'secp192r1'),
                     REGISTRY.replace('TLS_AES_256_GCM_SHA384', 'TLS_UNKNOWN'),
                     REGISTRY.replace('ECDHE-RSA-AES256-GCM-SHA384', 'RC4-SHA'),
                     REGISTRY.replace('X25519:', 'X25519:X25519:'),
                     REGISTRY.replace('X25519:', 'X25519::'),
                     REGISTRY.replace('|X25519MLKEM768:X25519', '|X25519:X25519MLKEM768'),
                     REGISTRY.replace('|X25519:prime256v1|', '|X25519MLKEM768:X25519:prime256v1|'),
                     REGISTRY + REGISTRY,
                     REGISTRY.replace('|TLS_AES_256_GCM_SHA384:', '|:'),
                     REGISTRY.replace('hybrid-pq|', 'hybrid-pq|extra|')):
            with self.subTest(text=text):
                self.assertNotEqual(self.resolve(text).returncode, 0)


class ServerHelloTests(unittest.TestCase):
    @staticmethod
    def wire(group=0x11EC, version=b'\x03\x04', retry=False):
        share = group.to_bytes(2, 'big') + b'\x00\x01K'
        if retry:
            share = share[:2]
        extensions = b'\x00\x2b\x00\x02' + version + b'\x00\x33' + len(share).to_bytes(2, 'big') + share
        hello = b'\x03\x03' + (HELLO_RETRY_RANDOM if retry else bytes(32)) + b'\x00\x13\x02\x00' + len(extensions).to_bytes(2, 'big') + extensions
        handshake = b'\x02' + len(hello).to_bytes(3, 'big') + hello
        return b'S\x16\x03\x03' + len(handshake).to_bytes(2, 'big') + handshake

    def test_fragmented_fresh_server_hello(self):
        wire = self.wire()
        for i in range(len(wire)):
            self.assertIsNone(server_hello(wire[:i]))
        selected = server_hello(wire)
        self.assertEqual(selected['group'], 'X25519MLKEM768')
        self.assertEqual(selected['cipher'], 'TLS_AES_256_GCM_SHA384')
        self.assertEqual(selected['protocol'], 'TLSv1.3')
        handshake = wire[6:]
        fragmented = b'S' + b''.join(b'\x16\x03\x03' + len(part).to_bytes(2, 'big') + part
                                    for part in (handshake[:10], handshake[10:]))
        self.assertEqual(server_hello(fragmented), selected)
        self.assertEqual(server_hello(self.wire(29))['group'], 'X25519')

    def test_retry_is_not_negotiation_evidence(self):
        retry = self.wire(29, retry=True)
        self.assertIsNone(server_hello(retry))
        ccs = b'\x14\x03\x03\x00\x01\x01'
        selected = server_hello(retry + ccs + self.wire(29)[1:])
        self.assertEqual(selected['group'], 'X25519')
        self.assertEqual(selected['handshake'], 'fresh ServerHello after HRR')

    def test_unknown_group_and_old_protocol_fail(self):
        with self.assertRaises(KeyError):
            server_hello(self.wire(65535))
        with self.assertRaises(AssertionError):
            server_hello(self.wire(version=b'\x03\x03'))
        with self.assertRaises(AssertionError):
            server_hello(b'N')


if __name__ == '__main__':
    unittest.main()
