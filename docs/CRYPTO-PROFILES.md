# PostgreSQL crypto profiles (PQ Step 1)

The owner contract is [PQ-PLAN §5–§8 at ed986f6](https://github.com/datopsis/lakehouse-integration/blob/ed986f6/docs/PQ-PLAN.md#5-why-nginx-goes-in-front-of-trino-now).
Select `POSTGRESQL_CRYPTO_PROFILE=hybrid-pq` (default) or `classical-compat`,
then recreate the container. Selection needs no source edit. Empty, unknown and
reserved `cnsa2` selections fail before initialization or readiness. `cnsa2`
remains unavailable pending end-to-end qualification; no CNSA/FIPS claim is made.

The single packaged [registry](../container/crypto-profiles.conf), schema 1,
contains protocol bounds, ordered groups and cipher allowlists. Both supported
profiles require TLS 1.3. `hybrid-pq` prefers X25519MLKEM768 with explicit X25519
and P-256 fallback. `classical-compat` offers only X25519 and P-256. Both allow
TLS_AES_256_GCM_SHA384, TLS_CHACHA20_POLY1305_SHA256 and
TLS_AES_128_GCM_SHA256. These are commercial profiles with **classical certificate
authentication**, not post-quantum signatures.

```mermaid
flowchart TD
  E[POSTGRESQL_CRYPTO_PROFILE] --> R[Packaged schema 1 profile registry]
  R --> V[Validate names, groups, suites, bounds and duplicates]
  V -->|invalid or unavailable| F[Fail startup]
  V --> P[PostgreSQL native settings and OpenSSL provider validation]
  P -->|unavailable algorithms or bad certificate| F
  P --> S[postgres:5432 TLS 1.3 and hostssl SCRAM]
  C[Real verify-full psql client] --> W[Test-only bounded ServerHello relay]
  W --> S
  O[Verified openssl -starttls postgres probe] --> S
  S --> J[Per-arch coverage JSON: effective settings and selected algorithms]
```

The entrypoint validates every registry entry against approved algorithm names,
rejecting empty/duplicate lists, weak/unknown names and protocol bounds below
TLS 1.3. PostgreSQL applies the explicit lists against its actual linked OpenSSL
provider before opening a listener; unavailable groups/suites fail startup.
The entrypoint appends enforced settings after operator command/config options.
It logs schema, profile, registry SHA-256, groups, bounds, suites and the legacy
exception flag. Existing certificate/key checks and PostgreSQL's native key
matching remain. This increment does not add certificate algorithm/issuer policy,
JWS configuration, provider switching or full platform crypto agility.

## Outside-only TLS 1.2 exception

`POSTGRESQL_TLS_LEGACY_OUTSIDE_CLIENTS=true` explicitly lowers the minimum to
TLS 1.2, retaining TLS 1.3 and the chosen profile's groups. Only
ECDHE-RSA-AES256-GCM-SHA384 and ECDHE-ECDSA-AES256-GCM-SHA384 are permitted for
TLS 1.2. The default is `false`; any other value fails startup.

PostgreSQL has one TCP listener. Therefore enable this exception **only on a
separate, outside-only instance/listener**, with network policy excluding all
internal service clients. Never enable it on the Lakekeeper serving or migration
database endpoint. There is no client classifier inside PostgreSQL: an instance
with this flag accepts TLS 1.2 from every reachable client. Operators must record
the external client, listener, reason, owner, review/expiry date and allowed suites.
The repository's isolated runtime test instance tests acceptance and rejection
again after removing the opt-in. Compose deliberately has no legacy opt-in.

## Evidence and limits

The existing native amd64/arm64 TLS jobs exercise both profiles with real image
psql/libpq using verify-full and fresh connections. The client explicitly loads
a profile-rendered OpenSSL configuration too; the server cannot select a group
that the client does not offer. Initial CI on both CPUs measured X25519 with
stock UBI client policy despite OpenSSL 3.5.10 and a hybrid-preferring server.
That unconfigured-client result is classical fallback, not hybrid evidence. A test-only host relay binds
the isolated CI bridge gateway on port 5432 and forwards one connection
unchanged. It decodes only the public ServerHello (maximum 64 KiB), including
selected key_share, supported_version and cipher. It retains only those fields,
correlating them with protocol/cipher from that same authenticated SQL session.
It fails on absent/unknown groups or a hybrid-capable pair choosing classical.
No session secrets or packet/application captures are saved. The independent
verified `openssl s_client -starttls postgres` probe also proves hybrid and
classical fallback; a hybrid-only probe fails against classical-compat.

Coverage JSON includes profile digest, effective SHOW settings, library inventory,
selected algorithms, restart/profile switch outcomes, default TLS 1.2 refusal,
explicit exception acceptance and invalid-profile startup refusal. Existing
wrong-CA/SAN, expiry, future validity, rotation, plaintext, secret-isolation and
five-extension tests remain required. Group evidence for Lakekeeper SQLx is an
integration follow-up; server capability and libpq success cannot prove SQLx PQ.
Performance, deployed traffic, strict CNSA, PQ certificates and metrics are not
qualified by this slice.

Follow-up in `lakehouse-integration/docs/diagrams/`: update `pq-target` and
`crypto-profiles` after this owning-image PR is accepted, linking its native
libpq evidence and retaining the SQLx provider/group residual. This PR changes
only this image repository, leaving the integration diagrams and sibling image
for their separately scoped PRs.

For a libpq application using OpenSSL, supply an `OPENSSL_CONF` file with
`openssl_conf` → `ssl_conf` → `system_default` sections selecting `Groups`,
`MinProtocol`, `MaxProtocol`, `Ciphersuites` and `CipherString` from the chosen
registry row. Preserve application-specific provider/trust configuration; test
the actual client. The qualification harness renders these fields into separate
read-only client configs. Keep `sslmode=verify-full` and an explicit CA/hostname
on the connection URL. This does not configure non-OpenSSL clients such as
Lakekeeper SQLx/rustls.
