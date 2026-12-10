# dbt-qod

[![CI](https://github.com/starlake-ai/dbt-qod-adapter/actions/workflows/ci.yml/badge.svg)](https://github.com/starlake-ai/dbt-qod-adapter/actions/workflows/ci.yml)

A [dbt](https://www.getdbt.com/) adapter for the
[Quack-on-Demand](https://github.com/starlake-ai/quack-on-demand) FlightSQL edge.

qod is a multi-tenant Arrow Flight SQL gateway in front of DuckDB Quack + DuckLake.
`dbt-qod` lets dbt build models, seeds, snapshots, and tests against it over the
Arrow ADBC FlightSQL driver, with the qod tenant/pool routing and RBAC applied.

Verified end-to-end (views, table, incremental, seed, snapshot, tests) against a
live edge, and the full `dbt-tests-adapter` conformance suite passes (12/12) - see
[`examples/jaffle_tpch/RUN_REPORT.md`](examples/jaffle_tpch/RUN_REPORT.md).

## Install

```bash
pip install dbt-core dbt-qod      # dbt-qod from this checkout: pip install -e .
```

Requires Python 3.10-3.13 (dbt-core does not yet support 3.14).

## Profile

```yaml
# ~/.dbt/profiles.yml
my_project:
  target: dev
  outputs:
    dev:
      type: qod
      host: localhost
      port: 31338
      database: acme_tpch     # qod tenant-db / DuckLake catalog
      schema: dbt_jaffle      # where dbt writes models
      tenant: acme            # gRPC routing header
      pool: bi                # gRPC routing header
      username: admin
      password: admin
      superuser: true         # optional; system-realm login
      use_tls: true           # grpc+tls (default)
      tls_skip_verify: true   # self-signed dev cert
      threads: 4
```

`dbt init` is supported too (a `profile_template.yml` ships with the adapter).

## Authentication

`auth_method` picks the credential the adapter presents to the edge. Without it, a
profile with `username` uses `password` (Basic), as before; a profile with only `token`
or `token_file` uses `token`, and one with only `token_command` uses `token_command`.

| `auth_method` | for | fields |
| --- | --- | --- |
| `password` | qod database users | `username`, `password` |
| `token` | a QoD personal access token (`qod_pat_...`) or an OIDC access token obtained elsewhere | `token`, or `token_file` |
| `client_credentials` | service principals / robots (OAuth 2.0 client credentials) | `client_id`, `client_secret`, `issuer` or `token_endpoint`, `scope` and/or `audience` |
| `device_code` | people (OAuth 2.0 device authorization grant) | `client_id`, `issuer` (or `token_endpoint` + `device_authorization_endpoint`), `scope` |
| `token_command` | anything else: `az`, `gcloud`, vault, a workload-identity helper... | `token_command` |

The token methods send `Authorization: Bearer <token>` with the usual `tenant` / `pool`
headers. The adapter speaks plain OAuth 2.0 / OpenID Connect on the Python standard
library, so any provider QoD's tenant sign-in accepts works (Keycloak, Microsoft Entra
ID, Okta, Auth0, Google...): there is no provider-specific code and no extra dependency.

Common fields:

- `issuer`: the OIDC issuer; the adapter reads `token_endpoint` and
  `device_authorization_endpoint` from `<issuer>/.well-known/openid-configuration`.
  Set `token_endpoint` (and `device_authorization_endpoint`) to skip discovery.
  These URLs, and the endpoints a discovery document names, must be `https://`: they
  receive the client secret and refresh tokens. `http://` is accepted for localhost only.
- `scope`, `audience`: sent as is on token requests (`audience` only when set).
- `token_endpoint_auth_method`: `client_secret_post` or `client_secret_basic`; by
  default `client_secret_post`, unless discovery lists only `client_secret_basic`.
- `token_refresh_margin_s` (default `300`): renew a token this many seconds before it
  expires (capped at half its lifetime).
- `max_connection_age_s` (default `3300`, `password` only, `0` disables): reopen a
  connection older than this before its next statement (see *Session lifetime*).
- `token_cache_dir`: where `device_code` keeps its refresh token (default: the user
  cache directory, `%LOCALAPPDATA%\dbt-qod`, `~/Library/Caches/dbt-qod` or
  `~/.cache/dbt-qod`).

Secrets (`password`, `token`, `client_secret`, `token_command`) are never shown by
`dbt debug` nor logged. Keep them out of `profiles.yml` with `env_var()`.

**Which QoD user is it?** The edge validates the token's signature, issuer and audience
against the tenant's OIDC settings, then names the user by `preferred_username`, else
`email` (only when the provider marks it verified), else `sub`. That user must exist in
the tenant with a grant on the pool. An app-only token (client credentials) usually has
no `preferred_username` nor `email`: its user is its `sub` (in Entra ID, the service
principal's object id).

### Examples

Keycloak, service account:

```yaml
    prod:
      type: qod
      host: qod.example.com
      database: acme_tpch
      schema: analytics
      tenant: acme
      pool: bi
      auth_method: client_credentials
      issuer: https://sso.example.com/realms/qod
      client_id: dbt-prod
      client_secret: "{{ env_var('QOD_CLIENT_SECRET') }}"
      threads: 4
```

Microsoft Entra ID, service principal (only generic settings: the v2 issuer of the
directory and the `.default` scope of QoD's app registration):

```yaml
      auth_method: client_credentials
      issuer: https://login.microsoftonline.com/<directory-tenant-id>/v2.0
      client_id: <service-principal-client-id>
      client_secret: "{{ env_var('QOD_CLIENT_SECRET') }}"
      scope: <qod-app-client-id>/.default
```

QoD validates the v2 issuer, so QoD's app registration must issue v2 tokens
(`requestedAccessTokenVersion: 2` in its manifest).

Device code, for a person running dbt on their machine:

```yaml
      auth_method: device_code
      issuer: https://sso.example.com/realms/qod
      client_id: qod-cli                 # a public client with the device grant enabled
      scope: openid
```

The first run prints a URL and a code on stderr; once signed in, the refresh token is
cached (file mode 0600) and later runs sign in silently until it expires. A run with no
terminal (neither stdin nor stderr: CI, a scheduler) never prompts: it uses the cached
refresh token, and fails at once when there is none or it was refused. Use
`client_credentials`, `token_file` or `token_command` for unattended runs. Many providers
issue a refresh token only for the `offline_access` scope (Entra ID among them), so
`device_code` adds it to `scope` when the issuer's discovery document lists it in
`scopes_supported`, and never otherwise (some providers refuse a scope they do not
know). Without `issuer` (explicit endpoints) the scope is sent as written. If no refresh
token comes back the adapter warns, and the next run asks to sign in again. Entra ID
example: `scope: <qod-app-client-id>/.default`. The token's audience must be the client
id QoD validates (Keycloak: an audience mapper on the client).

Runs of one profile share the cached refresh token. With a provider that rotates refresh
tokens and revokes them on reuse (Okta and Auth0 can be set up so), two runs renewing at
the same time can revoke it, and the next run asks to sign in again. Give concurrent
runs their own `token_cache_dir` to avoid it.

A QoD personal access token (tenant users only; not with `superuser: true`):

```yaml
      auth_method: token
      token: "{{ env_var('QOD_PAT') }}"
```

A token file injected by the platform (CI OIDC, Kubernetes projected tokens), re-read
whenever it changes:

```yaml
      auth_method: token
      token_file: /var/run/secrets/qod/token
```

Any command that prints a token (the bare token, or JSON with `access_token` and
optionally `expires_in`), run through the shell:

```yaml
      auth_method: token_command
      token_command: az account get-access-token --scope <qod-app-client-id>/.default --query accessToken -o tsv
```

### Token expiry

- One token provider per profile per process, shared by all dbt threads: a token is
  requested once, not per thread.
- The expiry comes from the token response's `expires_in`, else the JWT `exp` claim
  (read without verification, for timing only), else it is unknown (a PAT).
- Before each statement, a connection whose token is within `token_refresh_margin_s` of
  expiry is closed and reopened with a new token (refresh-token grant when one was
  issued, else the original grant, a re-read `token_file`, or a re-run
  `token_command`). This is safe because the adapter keeps no session state on the
  edge (autocommit, no TEMP relations, no prepared statements across calls).
- A statement the edge refuses as `UNAUTHENTICATED` is retried once on a new connection,
  with a renewed token when the method can renew one. The edge authenticates a call, and
  checks its session, before running anything, so the refused statement had not run.
  The retry is decided on the driver's status code (or its gRPC trailer), never on the
  word appearing in an error message.
- An inline `token` cannot be renewed: the adapter warns when it is about to expire.
- A renewal that fails (the identity provider down, a `device_code` run with no
  terminal) keeps the current token while it is valid, with one warning, and is tried
  again every 30 s; the open connection keeps working, since the edge checked the token
  at its handshake. Only a new connection needs a valid token: if the token has expired
  when the session ends, the retry's new connection fails with the renewal's error.
- Once a statement is running, its token expiring does not stop it: the edge checks
  the session when the statement starts, not while it streams the result.

### Session lifetime

The edge validates a credential once, at a connection's first call, and answers with a
session bearer that the driver sends on every later call. That session ends at a fixed
time after the handshake, whatever the credential (password, PAT or OIDC token) and
however busy the connection: `QOD_SESSION_TTL_SEC` on the edge, 3600 s by default. A
call after it is refused as `UNAUTHENTICATED`.

- `password`: before each statement the adapter reopens a connection older than
  `max_connection_age_s` (default 3300 s). The new Basic handshake opens a new session.
  Keep `max_connection_age_s` below the edge's `QOD_SESSION_TTL_SEC` (lower it if your
  edge uses a shorter TTL); `0` turns the check off and leaves only the retry on
  `UNAUTHENTICATED`.
- Bearer tokens: the edge keeps one session per token (with the same `tenant` and
  `pool`), shared by every connection that presents it, dbt's threads included. A
  reopen on the same token lands in that session, which still ends at the same time, so
  the adapter does not reopen by age. A connection moves to a new session when its token
  is renewed. When the session ends first (a PAT, a token living longer than the
  session, a `token_file` or `token_command` that hands back the same token), the next
  statement is refused as `UNAUTHENTICATED` and retried once on a new connection, which
  opens a new session. That costs one refused call per session; no statement runs twice.

## Supported

| dbt feature | status |
| --- | --- |
| `view` / `table` materializations | yes |
| `incremental` (append, delete+insert) | yes |
| `seed` | yes |
| `snapshot` (timestamp / check) | yes |
| generic tests, sources, refs | yes |
| `dbt docs generate` (catalog) | yes |

## How it works

The backend SQL dialect is DuckDB, so the adapter reuses dbt's default macros and
overrides only the DuckDB/Flight specifics. Three design decisions matter:

1. **`database` = tenant-db, `schema` = DuckLake schema.** dbt's three-part
   relations render as `<database>.<schema>.<identifier>`
   (e.g. `acme_tpch.dbt_jaffle.stg_customer`). That both satisfies the edge's ACL
   qualification and targets the shared DuckLake catalog, so objects are visible
   across every node of a pool.
2. **No TEMP intermediates.** dbt's table/incremental/snapshot flows build
   intermediate relations. DuckDB `TEMPORARY` tables are node-local and would break
   across a multi-node pool, so the adapter materializes intermediates as real,
   uniquely-suffixed DuckLake tables (visible everywhere) and drops them after.
3. **Eager execution in the connection manager.** The qod edge executes a statement
   on `do_get` (fetch), not at prepare, so the ADBC cursor is wrapped to pull the
   result and force execution of DDL/DML. Update-count statements (DROP/INSERT/...)
   return an empty stream against a `Count` schema, which ADBC flags as
   `inconsistent schema`; that one case is treated as benign. ACL denials surface
   earlier (at prepare) and propagate as dbt errors.

Other adapter notes:

- The edge does not implement parameter-bound statements, so `dbt seed` inlines
  literal values instead of using `%s` bindings.
- DuckDB exposes a single unqualified `information_schema` spanning all catalogs;
  metadata macros filter by `catalog_name` / `table_catalog` rather than qualifying
  the path.

## Example project

[`examples/jaffle_tpch`](examples/jaffle_tpch) is a runnable project (sources over
`tpch1`, staging views, a mart table, an incremental model, a seed, a snapshot, and
tests). With a qod stack up and TPC-H loaded:

```bash
cd examples/jaffle_tpch
dbt build --full-refresh --profiles-dir .
```

## Layout

```
dbt/adapters/qod/    credentials, auth (OAuth/OIDC tokens), connections (ADBC), relation, column, impl, Plugin
dbt/include/qod/     dbt_project.yml, profile_template.yml, macros/ (DuckDB dialect)
examples/jaffle_tpch/  runnable demo project + RUN_REPORT.md
```

## Development & publishing

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e '.[test]'          # adapter + dbt-tests-adapter conformance suite

# unit tests (no edge: fake OIDC provider + fake ADBC driver)
pytest tests/unit

# conformance suite (needs a live qod edge + TPC-H demo; override via QOD_* env;
# QOD_AUTH_METHOD / QOD_OIDC_* run it with a bearer token, see tests/conftest.py)
pytest tests/functional

# build + validate distributions
python -m build && twine check dist/*
```

Publishing is automated: pushing a `vX.Y.Z` tag triggers
[`.github/workflows/publish.yml`](.github/workflows/publish.yml), which builds and
uploads to PyPI via **Trusted Publishing** (OIDC, no stored token). One-time setup:
on PyPI, add a GitHub trusted publisher for this repo pointing at `publish.yml` and
the `pypi` environment. The version is single-sourced from
`dbt/adapters/qod/__version__.py`.

To get listed in dbt's adapter docs, run the full `dbt-tests-adapter` suite green
and open a PR to `dbt-labs/docs.getdbt.com`.

## License

Apache-2.0