import os

import pytest

# Loads the dbt adapter test project fixtures (creates a temp project + unique
# schema per test class against the target below).
pytest_plugins = ["dbt.tests.fixtures.project"]


def pytest_addoption(parser):
    parser.addoption("--profile", action="store", default="qod", type=str)


# QOD_* variable -> profile field, for the bearer-token methods (QOD_AUTH_METHOD).
_AUTH_ENV = {
    "QOD_TOKEN": "token",
    "QOD_TOKEN_FILE": "token_file",
    "QOD_TOKEN_COMMAND": "token_command",
    "QOD_OIDC_ISSUER": "issuer",
    "QOD_OIDC_TOKEN_ENDPOINT": "token_endpoint",
    "QOD_OIDC_CLIENT_ID": "client_id",
    "QOD_OIDC_CLIENT_SECRET": "client_secret",
    "QOD_OIDC_SCOPE": "scope",
    "QOD_OIDC_AUDIENCE": "audience",
}


def auth_fields() -> dict:
    """Credential fields: Basic by default, a bearer method when QOD_AUTH_METHOD is set."""
    method = os.getenv("QOD_AUTH_METHOD", "password")
    if method == "password":
        return {
            "username": os.getenv("QOD_USER", "admin"),
            "password": os.getenv("QOD_PASSWORD", "admin"),
        }
    fields = {"auth_method": method}
    fields.update({f: os.environ[v] for v, f in _AUTH_ENV.items() if os.getenv(v)})
    return fields


@pytest.fixture(scope="class")
def dbt_profile_target():
    """Connection target for the conformance suite.

    Point these at a running qod edge with a tenant-db the test user can create
    schemas in. Defaults match the local TPC-H demo (tenant=acme, db=acme_tpch).
    Override via QOD_* env vars (a .env file is honored via pytest-dotenv).
    QOD_AUTH_METHOD=token|client_credentials|token_command runs the whole suite
    with a bearer token instead of QOD_USER / QOD_PASSWORD (see _AUTH_ENV).
    """
    return {
        "type": "qod",
        "host": os.getenv("QOD_HOST", "localhost"),
        "port": int(os.getenv("QOD_PORT", "31338")),
        "database": os.getenv("QOD_DATABASE", "acme_tpch"),
        "tenant": os.getenv("QOD_TENANT", "acme"),
        "pool": os.getenv("QOD_POOL", "bi"),
        **auth_fields(),
        "superuser": os.getenv("QOD_SUPERUSER", "true").lower() == "true",
        "use_tls": os.getenv("QOD_USE_TLS", "true").lower() == "true",
        "tls_skip_verify": os.getenv("QOD_TLS_SKIP_VERIFY", "true").lower() == "true",
        "threads": int(os.getenv("QOD_THREADS", "4")),
    }
