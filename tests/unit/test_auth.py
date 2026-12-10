"""Token providers against a fake OIDC provider (no network beyond 127.0.0.1)."""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time

import pytest

from dbt.adapters.qod import auth
from dbt.adapters.qod.auth import (
    AccessToken,
    AuthSettings,
    OAuthError,
    QodAuthError,
    jwt_expiry,
    provider_for,
)
from fake_oidc import FakeOidc, make_jwt


@pytest.fixture(autouse=True)
def _fresh_registry():
    auth.reset_providers()
    yield
    auth.reset_providers()


@pytest.fixture
def idp():
    server = FakeOidc()
    yield server
    server.close()


@pytest.fixture
def clock(monkeypatch):
    """A controllable wall clock for auth._now."""

    class Clock:
        t = time.time()

        def advance(self, seconds: float) -> None:
            self.t += seconds

    c = Clock()
    monkeypatch.setattr(auth, "_now", lambda: c.t)
    return c


def cc_settings(idp: FakeOidc, **kw) -> AuthSettings:
    base = dict(
        method="client_credentials",
        issuer=idp.issuer,
        client_id=idp.client_id,
        client_secret=idp.client_secret,
        scope="api://qod/.default",
    )
    base.update(kw)
    return AuthSettings(**base)


# --------------------------------------------------------------------------- JWT timing


def test_jwt_expiry_reads_exp_without_verification():
    assert jwt_expiry(make_jwt({"exp": 1700000000})) == 1700000000.0


@pytest.mark.parametrize("value", ["qod_pat_abcdef", "a.b", "not.a.jwt", make_jwt({"sub": "x"})])
def test_jwt_expiry_unknown(value):
    assert jwt_expiry(value) is None


def test_refresh_margin_is_capped_at_half_the_lifetime():
    tok = AccessToken("t", expires_at=1060.0, obtained_at=1000.0)  # lives 60 s
    assert not tok.refresh_due(300, now=1020.0)  # margin capped to 30 s
    assert tok.refresh_due(300, now=1031.0)
    assert not AccessToken("pat", expires_at=None).refresh_due(300)


# --------------------------------------------------------------------------- client credentials


def test_client_credentials_through_discovery(idp):
    p = provider_for(cc_settings(idp, audience="qod"))
    tok = p.token()
    assert tok.value.count(".") == 2
    assert tok.expires_at == pytest.approx(time.time() + 3600, abs=5)
    (req,) = idp.requests_to("/token")
    assert req["form"]["grant_type"] == "client_credentials"
    assert req["form"]["scope"] == "api://qod/.default"
    assert req["form"]["audience"] == "qod"
    assert req["form"]["client_secret"] == idp.client_secret  # client_secret_post
    # cached: no second request, same provider object for the same settings
    assert provider_for(cc_settings(idp, audience="qod")).token() is tok
    assert len(idp.requests_to("/token")) == 1
    assert len(idp.requests_to("openid-configuration")) == 1


def test_client_secret_basic_when_post_is_not_advertised(idp):
    idp.auth_methods = ["client_secret_basic", "private_key_jwt"]
    provider_for(cc_settings(idp)).token()
    (req,) = idp.requests_to("/token")
    assert req["headers"]["Authorization"].startswith("Basic ")
    assert "client_secret" not in req["form"]


def test_explicit_token_endpoint_skips_discovery(idp):
    s = cc_settings(idp, issuer=None, token_endpoint=idp.base + "/token")
    provider_for(s).token()
    assert idp.requests_to("openid-configuration") == []
    assert len(idp.requests_to("/token")) == 1


def test_expiry_from_jwt_when_no_expires_in(idp):
    idp.expires_in = None
    tok = provider_for(cc_settings(idp)).token()
    assert tok.expires_at == pytest.approx(time.time() + 3600, abs=5)


def test_renewed_within_margin(idp, clock):
    p = provider_for(cc_settings(idp, refresh_margin_s=300))
    first = p.token()
    clock.advance(3600 - 301)
    assert p.token() is first
    clock.advance(2)
    second = p.token()
    assert second.value != first.value
    assert len(idp.requests_to("/token")) == 2


def test_refresh_token_grant_is_used_when_issued(idp, clock):
    idp.issue_refresh_tokens = True
    p = provider_for(cc_settings(idp))
    p.token()
    clock.advance(3500)
    p.token()
    grants = [r["form"]["grant_type"] for r in idp.requests_to("/token")]
    assert grants == ["client_credentials", "refresh_token"]
    assert idp.requests_to("/token")[1]["form"]["refresh_token"] == "refresh-1"


def test_refused_refresh_falls_back_to_client_credentials(idp, clock):
    idp.issue_refresh_tokens = True
    p = provider_for(cc_settings(idp))
    p.token()
    idp.refresh_ok = False
    clock.advance(3500)
    p.token()
    grants = [r["form"]["grant_type"] for r in idp.requests_to("/token")]
    assert grants == ["client_credentials", "refresh_token", "client_credentials"]


def test_rejected_token_is_replaced_once(idp):
    p = provider_for(cc_settings(idp))
    old = p.token()
    new = p.token(reject=old)
    assert new.value != old.value
    # another thread rejecting the same, already replaced token does not fetch again
    assert p.token(reject=old) is new
    assert len(idp.requests_to("/token")) == 2


def test_concurrent_threads_share_one_token(idp):
    p = provider_for(cc_settings(idp))
    results = []
    threads = [threading.Thread(target=lambda: results.append(p.token())) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({r.value for r in results}) == 1
    assert len(idp.requests_to("/token")) == 1


def test_refusal_names_the_error_never_the_secret(idp):
    p = provider_for(cc_settings(idp, client_secret="wrong-secret-xyz"))
    with pytest.raises(OAuthError) as exc:
        p.token()
    msg = str(exc.value)
    assert "invalid_client" in msg and "HTTP 401" in msg and "bad client" in msg
    assert "second" not in msg  # first line of error_description only
    assert "wrong-secret-xyz" not in msg
    assert "wrong-secret-xyz" not in repr(p.settings)


def test_unreachable_endpoint(idp):
    s = cc_settings(idp, issuer=None, token_endpoint="http://127.0.0.1:9/token")
    with pytest.raises(QodAuthError, match="could not reach"):
        provider_for(s).token()


@pytest.mark.parametrize(
    "url",
    [
        "http://idp.example/token",
        "file:///etc/passwd",
        "ftp://idp.example/token",
        "idp.example/token",
        "https:///token",
        "http://localhost.evil.example/token",
    ],
)
def test_insecure_endpoint_is_refused_before_any_request(idp, url):
    s = cc_settings(idp, issuer=None, token_endpoint=url)
    with pytest.raises(QodAuthError, match="must be an https:// URL"):
        provider_for(s).token()
    assert idp.requests_to("/token") == []


def test_insecure_discovered_endpoint_is_refused(idp, monkeypatch):
    doc = {"token_endpoint": "http://idp.example/token"}
    monkeypatch.setattr(auth, "discover", lambda issuer: doc)
    with pytest.raises(QodAuthError, match="must be an https:// URL"):
        provider_for(cc_settings(idp)).token()


@pytest.mark.parametrize(
    "url", ["https://idp.example/t", "http://localhost:8080/t", "http://[::1]:8080/t"]
)
def test_secure_and_loopback_urls_are_accepted(url):
    auth.require_secure_url(url)


@pytest.fixture
def sink():
    """A second provider: where a redirect points."""
    server = FakeOidc()
    yield server
    server.close()


@pytest.mark.parametrize("client_auth", ["client_secret_basic", "client_secret_post"])
def test_token_endpoint_redirect_is_refused_and_sends_nothing_there(idp, sink, client_auth):
    # urllib would follow it as a GET carrying the client's Authorization header.
    idp.redirect_post_to = sink.base + "/token"
    s = cc_settings(
        idp,
        issuer=None,
        token_endpoint=idp.base + "/token",
        token_endpoint_auth_method=client_auth,
    )
    with pytest.raises(QodAuthError, match=r"answered with a redirect \(HTTP 302\)") as exc:
        provider_for(s).token()
    assert idp.client_secret not in str(exc.value)
    assert len(idp.requests_to("/token")) == 1
    assert sink.requests == []


def test_discovery_redirect_to_an_insecure_url_is_refused(idp, sink):
    port = sink.base.rsplit(":", 1)[1]
    idp.redirect_get_to = f"http://127.1:{port}/realms/test/.well-known/openid-configuration"
    with pytest.raises(QodAuthError, match="redirect target .* must be an https:// URL"):
        provider_for(cc_settings(idp)).token()
    assert sink.requests == []


def test_discovery_redirect_to_an_accepted_url_is_followed(idp, sink):
    idp.redirect_get_to = sink.issuer + "/.well-known/openid-configuration"
    assert provider_for(cc_settings(idp)).token().value
    assert len(sink.requests_to("openid-configuration")) == 1
    assert len(sink.requests_to("/token")) == 1  # the endpoint the moved document names


# --------------------------------------------------------------------------- failed renewal


def test_failed_renewal_keeps_the_valid_token_and_backs_off(idp, clock, monkeypatch):
    warnings = []
    monkeypatch.setattr(auth.logger, "warning", lambda m: warnings.append(m))
    p = provider_for(cc_settings(idp, refresh_margin_s=300))
    first = p.token()
    idp.token_down = True
    clock.advance(3600 - 200)  # due
    assert p.token() is first
    assert len(idp.requests_to("/token")) == 2
    clock.advance(auth.RENEW_RETRY_S - 1)
    assert p.token() is first  # within the back-off: no request
    assert len(idp.requests_to("/token")) == 2
    clock.advance(2)
    assert p.token() is first
    assert len(idp.requests_to("/token")) == 3
    assert len(warnings) == 1 and "keeping the current one" in warnings[0]
    assert first.value not in warnings[0] and idp.client_secret not in warnings[0]
    idp.token_down = False
    clock.advance(auth.RENEW_RETRY_S)
    assert p.token().value != first.value


def test_failed_renewal_is_raised_once_the_token_has_expired(idp, clock):
    p = provider_for(cc_settings(idp))
    p.token()
    idp.token_down = True
    clock.advance(3600)
    with pytest.raises(QodAuthError, match="expired and could not be renewed.*HTTP 503"):
        p.token()
    with pytest.raises(QodAuthError, match="expired and could not be renewed"):
        p.token()  # within the back-off: raised again without a request
    assert len(idp.requests_to("/token")) == 2


def test_a_rejected_token_is_never_kept(idp):
    p = provider_for(cc_settings(idp))
    old = p.token()
    idp.token_down = True
    with pytest.raises(OAuthError, match="HTTP 503"):
        p.token(reject=old)


# --------------------------------------------------------------------------- device code


@pytest.fixture
def no_wait(monkeypatch):
    sleeps = []
    prompts = []
    monkeypatch.setattr(auth, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(auth, "prompt", lambda m: prompts.append(m))
    monkeypatch.setattr(auth, "interactive", lambda: True)
    return sleeps, prompts


def dc_settings(idp: FakeOidc, cache_dir, **kw) -> AuthSettings:
    base = dict(
        method="device_code",
        issuer=idp.issuer,
        client_id=idp.client_id,
        scope="openid offline_access",
        token_cache_dir=str(cache_dir),
    )
    base.update(kw)
    return AuthSettings(**base)


def test_device_code_prompts_then_caches_the_refresh_token(idp, tmp_path, no_wait):
    sleeps, prompts = no_wait
    idp.issue_refresh_tokens = True
    idp.device_pending = 2
    p = provider_for(dc_settings(idp, tmp_path))
    tok = p.token()
    assert tok.value
    assert len(prompts) == 1 and "ABCD-EFGH" in prompts[0] and "/activate" in prompts[0]
    assert len(sleeps) == 3  # two pending answers, then success
    (dev,) = idp.requests_to("/device")
    assert dev["form"] == {"client_id": idp.client_id, "scope": "openid offline_access"}
    cache = p.cache_path()
    assert cache.parent == tmp_path
    assert json.loads(cache.read_text())["refresh_token"] == "refresh-1"
    if os.name != "nt":
        assert stat.S_IMODE(cache.stat().st_mode) == 0o600

    # a later run (new process: fresh registry) signs in silently with the cached token
    auth.reset_providers()
    tok2 = provider_for(dc_settings(idp, tmp_path)).token()
    assert tok2.value != tok.value
    assert len(prompts) == 1
    assert idp.requests_to("/token")[-1]["form"]["grant_type"] == "refresh_token"
    # the rotated refresh token replaced the cached one
    assert json.loads(cache.read_text())["refresh_token"] == "refresh-2"


def test_device_code_refused_refresh_token_signs_in_again(idp, tmp_path, no_wait):
    _, prompts = no_wait
    idp.issue_refresh_tokens = True
    p = provider_for(dc_settings(idp, tmp_path))
    p.token()
    auth.reset_providers()
    idp.refresh_ok = False
    idp.device_pending = 0
    provider_for(dc_settings(idp, tmp_path)).token()
    assert len(prompts) == 2


def test_device_code_fails_fast_without_a_terminal(idp, tmp_path, no_wait, monkeypatch):
    sleeps, prompts = no_wait
    monkeypatch.setattr(auth, "interactive", lambda: False)
    with pytest.raises(QodAuthError, match="not attached to a terminal"):
        provider_for(dc_settings(idp, tmp_path)).token()
    assert prompts == [] and sleeps == []
    assert idp.requests_to("/device") == []


def test_device_code_without_a_terminal_still_uses_the_cached_refresh_token(
    idp, tmp_path, no_wait, monkeypatch
):
    idp.issue_refresh_tokens = True
    idp.device_pending = 0
    provider_for(dc_settings(idp, tmp_path)).token()  # signed in once, from a terminal
    auth.reset_providers()
    monkeypatch.setattr(auth, "interactive", lambda: False)
    assert provider_for(dc_settings(idp, tmp_path)).token().value


def test_device_code_slow_down_backs_off(idp, tmp_path, no_wait):
    sleeps, _ = no_wait
    idp.device_pending = 0
    idp.device_slow_down = 1
    provider_for(dc_settings(idp, tmp_path)).token()
    assert sleeps == [1.0, 6.0]


@pytest.mark.parametrize(
    "supported, scope, expected",
    [
        (["openid", "offline_access"], "openid", "openid offline_access"),
        (["openid", "offline_access"], None, "offline_access"),
        (["openid", "offline_access"], "offline_access openid", "offline_access openid"),
        (["openid"], "openid", "openid"),
        (None, "openid", "openid"),
    ],
)
def test_device_code_adds_offline_access_only_when_advertised(
    idp, tmp_path, no_wait, supported, scope, expected
):
    idp.scopes_supported = supported
    idp.issue_refresh_tokens = True
    idp.device_pending = 0
    p = provider_for(dc_settings(idp, tmp_path, scope=scope))
    p.token()
    (dev,) = idp.requests_to("/device")
    assert dev["form"].get("scope") == expected
    # the refresh grant asks for the same scope
    auth.reset_providers()
    provider_for(dc_settings(idp, tmp_path, scope=scope)).token()
    refresh = idp.requests_to("/token")[-1]["form"]
    assert refresh["grant_type"] == "refresh_token" and refresh.get("scope") == expected


def test_device_code_without_discovery_leaves_the_scope(idp, tmp_path, no_wait):
    idp.device_pending = 0
    s = dc_settings(
        idp,
        tmp_path,
        issuer=None,
        token_endpoint=idp.base + "/token",
        device_authorization_endpoint=idp.base + "/device",
        scope="openid",
    )
    provider_for(s).token()
    assert idp.requests_to("/device")[0]["form"]["scope"] == "openid"
    assert idp.requests_to("openid-configuration") == []


def test_device_code_warns_when_no_refresh_token(idp, tmp_path, no_wait, monkeypatch):
    warnings = []
    monkeypatch.setattr(auth.logger, "warning", lambda m: warnings.append(m))
    idp.scopes_supported = ["openid", "offline_access"]
    idp.device_pending = 0  # issue_refresh_tokens stays False
    provider_for(dc_settings(idp, tmp_path, scope="openid")).token()
    assert len(warnings) == 1 and "no refresh token" in warnings[0]


# ------------------------------------------------------------------- static, file, command


def test_static_token_warns_near_expiry(monkeypatch):
    warnings = []
    monkeypatch.setattr(auth.logger, "warning", lambda m: warnings.append(m))
    now = int(time.time())
    value = make_jwt({"iat": now - 3540, "exp": now + 60})  # a 60-minute token, 1 minute left
    p = provider_for(AuthSettings(method="token", token=value))
    assert not p.renewable
    tok = p.token()
    assert tok.value == value
    p.token(reject=tok)
    assert len(warnings) == 1 and "cannot be renewed" in warnings[0]
    assert value not in warnings[0]


def test_pat_has_no_expiry():
    p = provider_for(AuthSettings(method="token", token="qod_pat_0123456789"))
    assert p.token().expires_at is None


def test_token_file_is_reread_when_it_changes(tmp_path):
    f = tmp_path / "token"
    f.write_text("first-token\n")
    p = provider_for(AuthSettings(method="token", token_file=str(f)))
    assert p.renewable
    assert p.token().value == "first-token"
    assert p.token().value == "first-token"
    f.write_text("second-token-longer")
    assert p.token().value == "second-token-longer"


def test_token_file_unchanged_keeps_the_token(tmp_path, clock):
    f = tmp_path / "token"
    f.write_text(make_jwt({"exp": int(clock.t) + 600}))
    p = provider_for(AuthSettings(method="token", token_file=str(f)))
    first = p.token()
    clock.advance(500)
    assert p.token() is first


def test_token_file_missing(tmp_path):
    p = provider_for(AuthSettings(method="token", token_file=str(tmp_path / "none")))
    with pytest.raises(QodAuthError, match="cannot read token_file"):
        p.token()


def _command(tmp_path, body: str) -> str:
    script = tmp_path / "emit.py"
    script.write_text(body)
    return f'"{sys.executable}" "{script}"'


def test_token_command_bare_token(tmp_path):
    jwt = make_jwt({"exp": 2000000000})
    cmd = _command(tmp_path, f"print({jwt!r})")
    tok = provider_for(AuthSettings(method="token_command", token_command=cmd)).token()
    assert tok.value == jwt and tok.expires_at == 2000000000.0


def test_token_command_json(tmp_path):
    cmd = _command(
        tmp_path, "import json; print(json.dumps({'access_token': 'opaque', 'expires_in': 120}))"
    )
    tok = provider_for(AuthSettings(method="token_command", token_command=cmd)).token()
    assert tok.value == "opaque"
    assert tok.expires_at == pytest.approx(time.time() + 120, abs=5)


def test_token_command_failure_reports_stderr_tail(tmp_path):
    cmd = _command(tmp_path, "import sys; sys.stderr.write('boom: not signed in\\n'); sys.exit(3)")
    with pytest.raises(QodAuthError, match="exited with code 3: boom: not signed in"):
        provider_for(AuthSettings(method="token_command", token_command=cmd)).token()
