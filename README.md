# PostgreSQL for Lakekeeper on UBI 9

A security-oriented PostgreSQL **18.7** container on Red Hat UBI **9.9 Micro**,
for **Lakekeeper's Iceberg catalog metadata only**. Native Linux AMD64 and ARM64.
No image has been published; this is a development increment, not a supported
production release. General-purpose PostgreSQL belongs in
[datopsis/postgresql-ubi](https://github.com/datopsis/postgresql-ubi).

The five add-on extensions are `uuid-ossp`, `pgcrypto`, `pg_trgm`, `btree_gin`,
and `btree_gist`. All other PGDG contrib payload is removed at build time.
Core `plpgsql`, which `initdb` installs in the template databases, remains.
The five add-ons are **not created automatically**. See [extensions](docs/EXTENSIONS.md)
for the explicit opt-in and complete removal inventory.

## Build and run

Requires Python 3, GnuPG and rootless Podman. The build acquires exact locked
RPMs, verifies hashes, NEVRAs, signatures and full signing-key fingerprints,
then assembles without network access or package resolution. No sibling image
is needed. Run from this checkout on the image's native architecture:

```sh
CONTAINER_RUNTIME=podman IMAGE=localhost/postgresql-lakekeeper-ubi:development \
  bash scripts/build-offline.sh
```

Provision an operator-supplied password as a regular file without a trailing
newline. Inside the container it must be owned by UID 0 or the runtime UID,
mode 0400/0600, or mode 0440/0640 with GID 0. Account for rootless UID mappings.
No passwords are generated, defaulted or logged by the image. Alternatively,
set `POSTGRES_PASSWORD` in the operator's environment and pass it by name;
container inspect APIs can retain environment secrets, so prefer a mounted file.

Example using a pre-provisioned `secrets/postgres-password` and operator-issued
`tls/postgres/server.crt` / `server.key` (SAN `DNS:postgres`). Mount only this
service's files; follow the key ownership rules in [TLS configuration](docs/CONFIGURATION.md):

```sh
podman volume create lakekeeper-postgres-data
podman network create lakekeeper-metadata
podman run --detach --name lakekeeper-postgres \
  --network lakekeeper-metadata --network-alias postgres \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777 \
  --mount type=volume,src=lakekeeper-postgres-data,dst=/var/lib/pgsql \
  --volume "$PWD/secrets/postgres-password:/run/secrets/postgres-password:ro,Z" \
  --env POSTGRES_PASSWORD_FILE=/run/secrets/postgres-password \
  --env POSTGRES_DB=lakekeeper \
  --volume "$PWD/tls/postgres/server.crt:/run/tls/server.crt:ro,Z" \
  --volume "$PWD/tls/postgres/server.key:/run/tls/server.key:ro,Z" \
  --env POSTGRESQL_TLS_CERT_FILE=/run/tls/server.crt \
  --env POSTGRESQL_TLS_KEY_FILE=/run/tls/server.key \
  --publish 127.0.0.1:5432:5432 \
  --cap-drop ALL --security-opt no-new-privileges \
  localhost/postgresql-lakekeeper-ubi:development
```

On fresh initialization, `POSTGRES_USER` defaults to `postgres` and
`POSTGRES_DB` defaults to `POSTGRES_USER` when unset or empty. The entrypoint
creates that database owned by `POSTGRES_USER`, including when the names match.
`postgres` uses the database already created by `initdb`; no extra database is
created. `template0` and `template1` are rejected as application database names,
and role/database names cannot contain line breaks. Existing data is never
reinitialized: changing `POSTGRES_DB` on restart does not create a database.

Network authentication is SCRAM-SHA-256 over TLS. Clients use `postgres` as
the verified DNS name, `sslmode=verify-full`, and their own read-only CA mount.
The alias resolves inside `lakekeeper-metadata`; host clients must provision
matching DNS for the published loopback port. The default `hybrid-pq` crypto profile requires TLS 1.3, prefers
X25519MLKEM768 and permits explicit X25519/P-256 fallback. Select
`POSTGRESQL_CRYPTO_PROFILE=classical-compat` for classical TLS 1.3 only.
See [crypto profiles and outside-only legacy opt-in](docs/CRYPTO-PROFILES.md).
The TLS profile rejects plaintext
TCP; client-certificate auth is outside this profile. PostgreSQL runs as `26:0`,
with no privilege transition, package manager,
or writable root requirement. Arbitrary nonzero UIDs in GID 0 use `nss_wrapper`.
The image cannot force runtime flags: the operator must retain the hardening above.

## Enable extensions explicitly

After initializing the `lakekeeper` database, run the packaged idempotent SQL
as an authorized database administrator. This example uses the container-local
socket, which is trusted within the container boundary:

```sh
podman exec lakekeeper-postgres psql -X --host=/tmp \
  --username=postgres --dbname=lakekeeper \
  --file=/usr/share/lakekeeper/init.sql
```

For a remote administrator, run `init/lakekeeper-extensions.sql` with `psql -X`,
`ON_ERROR_STOP` (also set in the file), a protected password file and
`sslmode=verify-full`. Select the Lakekeeper database explicitly. Provision a
separate application role and privileges; do not give Lakekeeper the bootstrap
superuser. Run Lakekeeper's migrations separately using its documented process.
This image never runs migrations or startup SQL hooks.

## Verification and operations

[CI](docs/CI.md) runs lint, negative tests, native builds, hardened runtime/TLS/
storage tests, SBOM generation and blocking Trivy/Grype gates for fixed
High/Critical findings under the [UBI availability rule](SECURITY.md), with no
exemption lists. It retains complete JSON reports
for both architectures. Nothing publishes an image, tag, signature or release.

- [Configuration and TLS](docs/CONFIGURATION.md)
- [Storage, shutdown and recovery](docs/STORAGE.md)
- [Locked inputs and updates](docs/ARTIFACT-ACQUISITION.md)
- [Shared design and maintenance](docs/SHARED-DESIGN.md)
- [Support boundary](docs/SUPPORT.md), [roadmap](docs/ROADMAP.md), [version](docs/VERSION.md)
- [Security policy](SECURITY.md), [third-party terms](THIRD_PARTY_NOTICES.md)
