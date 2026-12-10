"""Profile parsing, auth_method inference and validation, secret redaction."""

from __future__ import annotations

import pytest
from dbt_common.exceptions import DbtRuntimeError

from dbt.adapters.qod.credentials import QodCredentials

BASE = {"database": "acme_tpch", "schema": "dbt", "tenant": "acme", "pool": "bi"}
SECRETS = {
    "password": "pw-SECRET-1",
    "token": "tok-SECRET-2",
    "client_secret": "cs-SECRET-3",
    "token_command": "vault read -field=token secret/SECRET-4",
}


def creds(**kw) -> QodCredentials:
    return QodCredentials.from_dict({**BASE, **kw})


def test_username_defaults_to_password_auth():
    c = creds(username="admin", password="admin")
    assert c.auth_method == "password"
    assert not c.uses_bearer_token


def test_max_connection_age_defaults_below_the_edge_session_ttl():
    c = creds(username="admin")
    assert c.max_connection_age_s == 3300
    assert dict(c.connection_info())["max_connection_age_s"] == 3300


def test_no_credentials_keeps_the_old_default():
    assert creds().auth_method == "password"


@pytest.mark.parametrize(
    "fields, method",
    [
        ({"token": "abc"}, "token"),
        ({"token_file": "/var/run/token"}, "token"),
        ({"token_command": "echo abc"}, "token_command"),
    ],
)
def test_auth_method_inferred(fields, method):
    c = creds(**fields)
    assert c.auth_method == method and c.uses_bearer_token


def test_auth_method_case_insensitive():
    assert creds(auth_method="Token", token="x").auth_method == "token"


@pytest.mark.parametrize(
    "fields, message",
    [
        ({"auth_method": "kerberos"}, "unknown auth_method"),
        ({"auth_method": "token"}, "exactly one of token, token_file"),
        ({"auth_method": "token", "token": "a", "token_file": "b"}, "exactly one"),
        ({"auth_method": "client_credentials", "client_id": "a", "issuer": "x"}, "client_secret"),
        (
            {"auth_method": "client_credentials", "client_id": "a", "client_secret": "b"},
            "issuer or token_endpoint",
        ),
        ({"auth_method": "device_code", "issuer": "x"}, "client_id"),
        (
            {"auth_method": "device_code", "client_id": "a", "token_endpoint": "x"},
            "device_authorization_endpoint",
        ),
        ({"auth_method": "token_command"}, "token_command"),
        (
            {
                "auth_method": "client_credentials",
                "client_id": "a",
                "client_secret": "b",
                "issuer": "http://idp.example/realms/qod",
            },
            "issuer .* must be an https:// URL",
        ),
        (
            {
                "auth_method": "device_code",
                "client_id": "a",
                "token_endpoint": "https://idp.example/token",
                "device_authorization_endpoint": "file:///tmp/device",
            },
            "device_authorization_endpoint .* must be an https:// URL",
        ),
        ({"token": "x", "token_refresh_margin_s": -1}, "token_refresh_margin_s"),
        ({"token": "x", "max_connection_age_s": -1}, "max_connection_age_s"),
        ({"token": "x", "token_endpoint_auth_method": "private_key_jwt"}, "client_secret_post"),
    ],
)
def test_validation(fields, message):
    with pytest.raises(DbtRuntimeError, match=message):
        creds(**fields)


def test_secrets_never_shown():
    c = creds(
        auth_method="client_credentials",
        issuer="https://idp.example/realms/qod",
        client_id="dbt-robot",
        username="u",
        **SECRETS,
    )
    shown = dict(c.connection_info())
    assert shown["auth_method"] == "client_credentials"
    assert shown["client_id"] == "dbt-robot"
    for key, secret in SECRETS.items():
        assert key not in shown
        assert secret not in repr(c)
        assert secret not in str(shown)
        assert secret not in repr(c.auth_settings())


def test_auth_settings_carry_the_margin():
    c = creds(token="x", token_refresh_margin_s=120)
    assert c.auth_settings().refresh_margin_s == 120
    assert c.auth_settings() == creds(token="x", token_refresh_margin_s=120).auth_settings()
