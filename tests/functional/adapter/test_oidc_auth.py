"""Bearer-token authentication against a LIVE qod edge.

Skipped unless the edge's OIDC provider is configured through environment variables:

    QOD_OIDC_ISSUER         issuer URL (discovery), or QOD_OIDC_TOKEN_ENDPOINT
    QOD_OIDC_CLIENT_ID      a confidential client the edge accepts tokens of
    QOD_OIDC_CLIENT_SECRET  its secret
    QOD_OIDC_SCOPE          optional (Entra: "<qod-app-id>/.default")
    QOD_OIDC_AUDIENCE       optional

plus the usual QOD_HOST / QOD_PORT / QOD_TENANT / QOD_POOL / QOD_DATABASE. QOD_PAT, when
set, also runs the static-token variant with a QoD personal access token. The client's
token user (preferred_username, else email, else sub) must exist in the tenant.

To run the whole conformance suite with a bearer token instead, set QOD_AUTH_METHOD
(see tests/conftest.py).
"""

import os

import pytest
from dbt.tests.adapter.basic.test_validate_connection import BaseValidateConnection
from dbt.tests.util import run_dbt

_CC = bool(
    (os.getenv("QOD_OIDC_ISSUER") or os.getenv("QOD_OIDC_TOKEN_ENDPOINT"))
    and os.getenv("QOD_OIDC_CLIENT_ID")
    and os.getenv("QOD_OIDC_CLIENT_SECRET")
)


def _target(**auth) -> dict:
    return {
        "type": "qod",
        "host": os.getenv("QOD_HOST", "localhost"),
        "port": int(os.getenv("QOD_PORT", "31338")),
        "database": os.getenv("QOD_DATABASE", "acme_tpch"),
        "tenant": os.getenv("QOD_TENANT", "acme"),
        "pool": os.getenv("QOD_POOL", "bi"),
        "use_tls": os.getenv("QOD_USE_TLS", "true").lower() == "true",
        "tls_skip_verify": os.getenv("QOD_TLS_SKIP_VERIFY", "true").lower() == "true",
        "threads": 2,
        **{k: v for k, v in auth.items() if v},
    }


_models = {"oidc_model.sql": "select 1 as id"}


@pytest.mark.skipif(not _CC, reason="QOD_OIDC_ISSUER/CLIENT_ID/CLIENT_SECRET not set")
class TestClientCredentialsQod(BaseValidateConnection):
    @pytest.fixture(scope="class")
    def dbt_profile_target(self):
        return _target(
            auth_method="client_credentials",
            issuer=os.getenv("QOD_OIDC_ISSUER"),
            token_endpoint=os.getenv("QOD_OIDC_TOKEN_ENDPOINT"),
            client_id=os.getenv("QOD_OIDC_CLIENT_ID"),
            client_secret=os.getenv("QOD_OIDC_CLIENT_SECRET"),
            scope=os.getenv("QOD_OIDC_SCOPE"),
            audience=os.getenv("QOD_OIDC_AUDIENCE"),
        )

    @pytest.fixture(scope="class")
    def models(self):
        return _models

    def test_run_with_client_credentials(self, project):
        assert len(run_dbt(["run"])) == 1


@pytest.mark.skipif(not os.getenv("QOD_PAT"), reason="QOD_PAT not set")
class TestPersonalAccessTokenQod(BaseValidateConnection):
    @pytest.fixture(scope="class")
    def dbt_profile_target(self):
        return _target(auth_method="token", token=os.getenv("QOD_PAT"))

    @pytest.fixture(scope="class")
    def models(self):
        return _models

    def test_run_with_pat(self, project):
        assert len(run_dbt(["run"])) == 1
