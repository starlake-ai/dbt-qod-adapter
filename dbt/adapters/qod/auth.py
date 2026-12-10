"""OAuth 2.0 / OpenID Connect bearer tokens for the qod FlightSQL edge.

Standard OAuth 2.0 only, on the standard library (urllib): no identity-provider SDK.
Any OIDC provider works through generic settings (an `issuer` with discovery, or an
explicit `token_endpoint`): Microsoft Entra ID, Keycloak, Okta, Auth0, Google, ...

One `TokenProvider` per set of auth settings per process (`provider_for`), shared by
every dbt thread and guarded by a lock. A provider returns an `AccessToken` with its
expiry, taken from the token response's `expires_in`, else from the JWT `exp` claim
(decoded WITHOUT verification, for timing only: the edge verifies the token), else
unknown (a QoD personal access token, `qod_pat_...`, carries none).

Secrets (client secret, tokens, refresh tokens) are never logged nor put in an error
message; an identity provider's refusal is reported by its `error` code and the first
line of its `error_description`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from dbt.adapters.events.logging import AdapterLogger
from dbt_common.exceptions import DbtRuntimeError

logger = AdapterLogger("qod")

HTTP_TIMEOUT_S = 30
COMMAND_TIMEOUT_S = 120
# Seconds before a failed renewal of a token that is still valid is tried again.
RENEW_RETRY_S = 30
DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
OFFLINE_ACCESS = "offline_access"

# auth_method values that send `Authorization: Bearer <token>`.
TOKEN_METHODS = ("token", "client_credentials", "device_code", "token_command")
AUTH_METHODS = ("password",) + TOKEN_METHODS


def _now() -> float:
    """Wall clock in epoch seconds (a function so tests can move time)."""
    return time.time()


class QodAuthError(DbtRuntimeError):
    """A token could not be obtained."""

    @property
    def reason(self) -> str:
        """The message alone, without the `Runtime Error` heading `str()` adds."""
        return str(self.msg)


class OAuthError(QodAuthError):
    """The token or device-authorization endpoint answered with an OAuth error."""

    def __init__(self, url: str, status: int, error: Optional[str], description: Optional[str]):
        self.status = status
        self.error = error or ""
        detail = (description or "").strip().splitlines()[0][:300] if description else ""
        msg = f"{url} refused the request (HTTP {status}"
        msg += f", {error})" if error else ")"
        if detail:
            msg += f": {detail}"
        super().__init__(msg)


# --------------------------------------------------------------------------- tokens


@dataclass(frozen=True)
class AccessToken:
    value: str = field(repr=False)
    expires_at: Optional[float] = None  # epoch seconds; None = unknown / never
    obtained_at: float = 0.0

    def refresh_due(self, margin_s: float, now: Optional[float] = None) -> bool:
        """True once the token is within `margin_s` of its expiry.

        The margin is capped at half the token's lifetime, so a token living less than
        twice the margin is not renewed on every statement.
        """
        if self.expires_at is None:
            return False
        lifetime = max(0.0, self.expires_at - self.obtained_at)
        margin = min(float(margin_s), lifetime / 2)
        return (now if now is not None else _now()) >= self.expires_at - margin

    def expired(self, now: Optional[float] = None) -> bool:
        return (
            self.expires_at is not None and (now if now is not None else _now()) >= self.expires_at
        )


def _jwt_claim(token: str, name: str) -> Optional[float]:
    """A numeric claim of a JWT, decoded without verifying it; None when not a JWT."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        value = json.loads(base64.urlsafe_b64decode(payload.encode("ascii"))).get(name)
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        return float(value) if ok else None
    except Exception:  # noqa: BLE001 - not a JWT we can read: unknown
        return None


def jwt_expiry(token: str) -> Optional[float]:
    """The `exp` claim of a JWT, decoded without verifying it; None when not a JWT."""
    return _jwt_claim(token, "exp")


def bearer_token(value: str, expires_at: Optional[float] = None) -> AccessToken:
    """An AccessToken for a token this process did not request (inline, file, command).

    Its lifetime starts at the JWT `iat` claim when present (the token may have been
    issued long before it was read), else now.
    """
    now = _now()
    iat = _jwt_claim(value, "iat")
    obtained = iat if iat is not None and iat <= now else now
    return AccessToken(value, expires_at if expires_at is not None else jwt_expiry(value), obtained)


def _token_from_response(payload: Dict[str, Any], source: str) -> Tuple[AccessToken, Optional[str]]:
    """(access token, refresh token or None) from a token endpoint's JSON answer."""
    value = payload.get("access_token")
    if not isinstance(value, str) or not value:
        raise QodAuthError(f"{source} returned no access_token")
    token_type = payload.get("token_type")
    if isinstance(token_type, str) and token_type and token_type.lower() != "bearer":
        raise QodAuthError(f"{source} returned a '{token_type}' token; only Bearer is supported")
    now = _now()
    expires_at: Optional[float] = None
    expires_in = payload.get("expires_in")
    try:
        if expires_in is not None and float(expires_in) > 0:
            expires_at = now + float(expires_in)
    except (TypeError, ValueError):
        expires_at = None
    if expires_at is None:
        expires_at = jwt_expiry(value)
    refresh = payload.get("refresh_token")
    return AccessToken(value, expires_at, now), refresh if isinstance(
        refresh, str
    ) and refresh else None


# --------------------------------------------------------------------------- HTTP

_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


def require_secure_url(url: str, what: str = "URL") -> None:
    """Refuse an identity-provider URL that is not https (http only to this machine).

    These requests carry the client secret, device codes and refresh tokens, so they
    never go out in clear; any other scheme (file:, ftp:, ...) is refused too.
    """
    parts = urllib.parse.urlsplit(url)
    scheme, host = parts.scheme.lower(), (parts.hostname or "").lower()
    if scheme == "https" and host:
        return
    if scheme == "http" and (host in _LOOPBACK_HOSTS or host.endswith(".localhost")):
        return
    # The URL may come from a discovery document: name it without its query string.
    shown = url.split("?", 1)[0][:200]
    raise QodAuthError(
        f"{what} '{shown}' must be an https:// URL (http:// is accepted for localhost only)"
    )


def _read_json_body(resp: Any) -> Dict[str, Any]:
    try:
        data = json.loads(resp.read().decode("utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


class _SecureRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a GET's redirect to a URL `require_secure_url` accepts; refuse a POST's.

    urllib follows a POST's 301, 302 or 303 as a GET that keeps the request's headers, the
    client's `Authorization: Basic` among them, to wherever the answer points, an http:// URL
    or another host alike. A token or device-authorization endpoint has no reason to move, so
    its redirect is refused; a discovery document may move, to a URL the same rule accepts.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        try:
            if req.get_method() != "GET":
                shown = req.full_url.split("?", 1)[0][:200]
                raise QodAuthError(
                    f"{shown} answered with a redirect (HTTP {code}); configure the URL it "
                    "redirects to"
                )
            require_secure_url(newurl, "redirect target")
        except QodAuthError:
            fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_SecureRedirects())


def http_json(
    url: str, form: Optional[Dict[str, str]] = None, headers: Optional[Dict[str, str]] = None
) -> Dict[str, Any]:
    """GET (no form) or POST an url-encoded form; return the JSON object answered."""
    require_secure_url(url)
    body = urllib.parse.urlencode(form).encode("ascii") if form is not None else None
    req = urllib.request.Request(url, data=body, method="POST" if body is not None else "GET")
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        # require_secure_url above, and _SecureRedirects for every redirect.
        with _opener.open(req, timeout=HTTP_TIMEOUT_S) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err = _read_json_body(e)
        raise OAuthError(url, e.code, err.get("error"), err.get("error_description")) from None
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise QodAuthError(f"could not reach {url}: {reason}") from None
    except ValueError:
        raise QodAuthError(f"{url} did not answer JSON") from None
    if not isinstance(payload, dict):
        raise QodAuthError(f"{url} did not answer a JSON object")
    return payload


_discovery_cache: Dict[str, Dict[str, Any]] = {}
_discovery_lock = threading.Lock()


def discover(issuer: str) -> Dict[str, Any]:
    """The issuer's OpenID Provider metadata (`/.well-known/openid-configuration`), cached."""
    url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    with _discovery_lock:
        doc = _discovery_cache.get(url)
        if doc is None:
            doc = http_json(url)
            _discovery_cache[url] = doc
        return doc


# --------------------------------------------------------------------------- settings


@dataclass(frozen=True)
class AuthSettings:
    """The auth part of a profile; one token provider per distinct value per process."""

    method: str
    issuer: Optional[str] = None
    token_endpoint: Optional[str] = None
    device_authorization_endpoint: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = field(default=None, repr=False)
    token_endpoint_auth_method: Optional[str] = None
    scope: Optional[str] = None
    audience: Optional[str] = None
    token: Optional[str] = field(default=None, repr=False)
    token_file: Optional[str] = None
    token_command: Optional[str] = field(default=None, repr=False)
    token_cache_dir: Optional[str] = None
    refresh_margin_s: int = 300

    def resolve_token_endpoint(self) -> str:
        if self.token_endpoint:
            return self.token_endpoint
        if not self.issuer:
            raise QodAuthError("set `issuer` (OIDC discovery) or `token_endpoint`")
        ep = discover(self.issuer).get("token_endpoint")
        if not ep:
            raise QodAuthError(f"the discovery document of {self.issuer} has no token_endpoint")
        return ep

    def resolve_device_endpoint(self) -> str:
        if self.device_authorization_endpoint:
            return self.device_authorization_endpoint
        if not self.issuer:
            raise QodAuthError("set `issuer` (OIDC discovery) or `device_authorization_endpoint`")
        ep = discover(self.issuer).get("device_authorization_endpoint")
        if not ep:
            raise QodAuthError(
                f"{self.issuer} advertises no device_authorization_endpoint: the provider does not "
                "support the device code flow, or set `device_authorization_endpoint`"
            )
        return ep

    def client_auth_method(self) -> str:
        """`client_secret_post` or `client_secret_basic` (RFC 6749 section 2.3.1)."""
        if self.token_endpoint_auth_method:
            return self.token_endpoint_auth_method
        supported = None
        if self.issuer and not self.token_endpoint:
            supported = discover(self.issuer).get("token_endpoint_auth_methods_supported")
        if isinstance(supported, list) and "client_secret_post" not in supported:
            if "client_secret_basic" in supported:
                return "client_secret_basic"
        return "client_secret_post"


# --------------------------------------------------------------------------- providers


class TokenProvider:
    """Returns a valid access token, renewing it within `refresh_margin_s` of expiry."""

    #: False when the provider can never produce another token (an inline `token`).
    renewable = True

    def __init__(self, settings: AuthSettings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self._token: Optional[AccessToken] = None
        self._failure: Optional[QodAuthError] = None  # the last failed renewal, until one works
        self._retry_at = 0.0

    def token(self, reject: Optional[AccessToken] = None) -> AccessToken:
        """The current token, renewed first when due.

        `reject` is a token the edge refused: it is replaced unless another thread already
        replaced it (so N threads refused at once fetch one new token, not N).

        A renewal that fails while the current token is still valid keeps that token, logs
        one warning and is tried again after RENEW_RETRY_S, so an identity provider that is
        down or slow holds no statement up; once the token has expired, the failure is
        raised. A first token, and the replacement of a rejected one, are never deferred.
        """
        with self._lock:
            tok = self._token
            rejected = reject is not None and tok is not None and tok.value == reject.value
            if tok is not None and not rejected and not self._stale(tok):
                return tok
            if tok is not None and not rejected and _now() < self._retry_at:
                return self._kept(tok)
            try:
                fresh = self._acquire(tok, rejected)
            except QodAuthError as e:
                if tok is None or rejected:
                    raise
                if self._failure is None:
                    logger.warning(
                        f"qod: could not renew the token; keeping the current one: {e.reason}"
                    )
                self._failure = e
                self._retry_at = _now() + RENEW_RETRY_S
                return self._kept(tok)
            self._token = fresh
            self._failure = None
            self._retry_at = 0.0
            return fresh

    def _kept(self, tok: AccessToken) -> AccessToken:
        """`tok` after a failed renewal, or the failure once `tok` has expired."""
        if tok.expired():
            why = self._failure.reason if self._failure is not None else "unknown"
            raise QodAuthError(f"the token expired and could not be renewed: {why}")
        return tok

    def _stale(self, tok: AccessToken) -> bool:
        return tok.refresh_due(self.settings.refresh_margin_s)

    def _acquire(self, current: Optional[AccessToken], rejected: bool) -> AccessToken:
        raise NotImplementedError


class StaticTokenProvider(TokenProvider):
    """An inline `token` (OIDC access token or QoD PAT): never renewed, only warned about."""

    renewable = False

    def __init__(self, settings: AuthSettings) -> None:
        super().__init__(settings)
        self._warned = False

    def _acquire(self, current: Optional[AccessToken], rejected: bool) -> AccessToken:
        value = (self.settings.token or "").strip()
        if not value:
            raise QodAuthError("`token` is empty")
        tok = current or bearer_token(value)
        if tok.refresh_due(self.settings.refresh_margin_s) and not self._warned:
            self._warned = True
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(tok.expires_at or 0))
            state = "has expired" if tok.expired() else "expires soon"
            logger.warning(
                f"qod: the profile's `token` {state} ({when}) and an inline token cannot be "
                "renewed; use token_file, token_command, client_credentials or device_code"
            )
        return tok


class TokenFileProvider(TokenProvider):
    """A token read from `token_file`, re-read whenever the file changes."""

    def __init__(self, settings: AuthSettings) -> None:
        super().__init__(settings)
        self._stamp: Optional[Tuple[int, int]] = None
        self._warned_stale = False

    def _file_stamp(self) -> Optional[Tuple[int, int]]:
        try:
            st = os.stat(self._path())
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _path(self) -> str:
        return os.path.expanduser(self.settings.token_file or "")

    def _stale(self, tok: AccessToken) -> bool:
        return self._file_stamp() != self._stamp or tok.refresh_due(self.settings.refresh_margin_s)

    def _acquire(self, current: Optional[AccessToken], rejected: bool) -> AccessToken:
        stamp = self._file_stamp()
        if current is not None and stamp == self._stamp:
            # Unchanged file: the token cannot be newer than what we hold.
            if not self._warned_stale:
                self._warned_stale = True
                logger.warning(
                    f"qod: the token in {self._path()} is due for renewal but the file has not "
                    "changed yet"
                )
            return current
        try:
            value = Path(self._path()).read_text(encoding="utf-8").strip()
        except OSError as e:
            raise QodAuthError(
                f"cannot read token_file {self._path()}: {e.strerror or e}"
            ) from None
        if not value:
            raise QodAuthError(f"token_file {self._path()} is empty")
        self._stamp = stamp
        self._warned_stale = False
        return bearer_token(value)


class TokenCommandProvider(TokenProvider):
    """Runs `token_command` (through the shell) and reads the token from its stdout.

    stdout is either the bare token, or a JSON object with `access_token` (or
    `accessToken`) and optionally `expires_in` (seconds) or `expires_at` / `expires_on`
    (epoch seconds). Otherwise the expiry comes from the JWT `exp` claim.
    """

    def _acquire(self, current: Optional[AccessToken], rejected: bool) -> AccessToken:
        cmd = self.settings.token_command or ""
        try:
            proc = subprocess.run(
                cmd, shell=True, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S
            )
        except subprocess.TimeoutExpired:
            raise QodAuthError(
                f"token_command did not finish within {COMMAND_TIMEOUT_S}s"
            ) from None
        if proc.returncode != 0:
            last = (proc.stderr or "").strip().splitlines()
            hint = f": {last[-1][:300]}" if last else ""
            raise QodAuthError(f"token_command exited with code {proc.returncode}{hint}")
        out = (proc.stdout or "").strip()
        if not out:
            raise QodAuthError("token_command printed nothing on stdout")
        if out.startswith("{"):
            try:
                data = json.loads(out)
            except ValueError:
                raise QodAuthError("token_command printed invalid JSON") from None
            value = data.get("access_token") or data.get("accessToken")
            if not isinstance(value, str) or not value:
                raise QodAuthError("token_command's JSON has no access_token")
            now = _now()
            expires_at: Optional[float] = None
            try:
                if data.get("expires_in") is not None:
                    expires_at = now + float(data["expires_in"])
                elif data.get("expires_at") is not None or data.get("expires_on") is not None:
                    expires_at = float(data.get("expires_at") or data.get("expires_on"))
            except (TypeError, ValueError):
                expires_at = None
            return bearer_token(value, expires_at)
        value = out.splitlines()[0].strip()
        return bearer_token(value)


class _OAuthProvider(TokenProvider):
    """Shared token-endpoint plumbing: client authentication and the refresh_token grant."""

    def __init__(self, settings: AuthSettings) -> None:
        super().__init__(settings)
        self._refresh_token: Optional[str] = None

    def _client_auth(self, form: Dict[str, str]) -> Dict[str, str]:
        """Add the client's credentials to `form`; return extra HTTP headers."""
        s = self.settings
        if not s.client_secret:
            form["client_id"] = s.client_id or ""  # public client
            return {}
        if s.client_auth_method() == "client_secret_basic":
            pair = (
                urllib.parse.quote(s.client_id or "", safe="")
                + ":"
                + urllib.parse.quote(s.client_secret, safe="")
            )
            return {"Authorization": "Basic " + base64.b64encode(pair.encode()).decode("ascii")}
        form["client_id"] = s.client_id or ""
        form["client_secret"] = s.client_secret
        return {}

    def _scope(self) -> Optional[str]:
        """The scope requested from the provider."""
        return self.settings.scope

    def _scope_params(self, form: Dict[str, str]) -> Dict[str, str]:
        scope = self._scope()
        if scope:
            form["scope"] = scope
        if self.settings.audience:
            form["audience"] = self.settings.audience
        return form

    def _grant(self, form: Dict[str, str]) -> AccessToken:
        endpoint = self.settings.resolve_token_endpoint()
        headers = self._client_auth(form)
        tok, refresh = _token_from_response(http_json(endpoint, form, headers), endpoint)
        if refresh:
            self._on_refresh_token(refresh)
        return tok

    def _on_refresh_token(self, refresh: str) -> None:
        self._refresh_token = refresh

    def _try_refresh(self) -> Optional[AccessToken]:
        """A token from the refresh_token grant, or None when there is none or it was refused."""
        if not self._refresh_token:
            return None
        form = self._scope_params(
            {"grant_type": "refresh_token", "refresh_token": self._refresh_token}
        )
        try:
            return self._grant(form)
        except OAuthError as e:
            logger.debug(
                f"qod: refresh_token grant refused ({e.error or e.status}); signing in again"
            )
            self._refresh_token = None
            self._on_refresh_token_rejected()
            return None

    def _on_refresh_token_rejected(self) -> None:
        pass


class ClientCredentialsProvider(_OAuthProvider):
    """The client_credentials grant (RFC 6749 section 4.4) for service principals / robots."""

    def _acquire(self, current: Optional[AccessToken], rejected: bool) -> AccessToken:
        tok = self._try_refresh()
        if tok is not None:
            return tok
        return self._grant(self._scope_params({"grant_type": "client_credentials"}))


class DeviceCodeProvider(_OAuthProvider):
    """The device authorization grant (RFC 8628) for people.

    Prints the verification URL and user code, polls the token endpoint, and caches the
    refresh token on disk (one file per issuer + client + scope, mode 0600) so later runs
    sign in silently. `offline_access` is added to the requested scope when the issuer's
    discovery document lists it in `scopes_supported` (providers such as Entra ID issue a
    refresh token only for it); never otherwise, since some providers refuse an unknown
    scope.
    """

    def __init__(self, settings: AuthSettings) -> None:
        super().__init__(settings)
        self._refresh_token = self._load_cached_refresh_token()
        self._effective_scope: Optional[str] = None
        self._scope_resolved = False

    def _scope(self) -> Optional[str]:
        if not self._scope_resolved:
            self._effective_scope = self._with_offline_access(self.settings.scope)
            self._scope_resolved = True
        return self._effective_scope

    def _with_offline_access(self, scope: Optional[str]) -> Optional[str]:
        words = (scope or "").split()
        if OFFLINE_ACCESS in words or not self.settings.issuer:
            return scope
        try:
            supported = discover(self.settings.issuer).get("scopes_supported")
        except QodAuthError:
            return scope  # no discovery: do not guess
        if isinstance(supported, list) and OFFLINE_ACCESS in supported:
            return " ".join(words + [OFFLINE_ACCESS])
        return scope

    # -- refresh-token cache

    def cache_path(self) -> Path:
        s = self.settings
        key = json.dumps(
            [s.issuer, s.token_endpoint, s.client_id, s.scope, s.audience], separators=(",", ":")
        )
        name = "device-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24] + ".json"
        base = (
            Path(os.path.expanduser(s.token_cache_dir))
            if s.token_cache_dir
            else default_cache_dir()
        )
        return base / name

    def _load_cached_refresh_token(self) -> Optional[str]:
        try:
            data = json.loads(self.cache_path().read_text(encoding="utf-8"))
            value = data.get("refresh_token")
            return value if isinstance(value, str) and value else None
        except (OSError, ValueError, AttributeError):
            return None

    def _on_refresh_token(self, refresh: str) -> None:
        super()._on_refresh_token(refresh)
        try:
            write_private_file(
                self.cache_path(),
                json.dumps({"refresh_token": refresh, "saved_at": int(_now())}),
            )
        except OSError as e:
            logger.warning(f"qod: could not cache the refresh token: {e.strerror or e}")

    def _on_refresh_token_rejected(self) -> None:
        try:
            self.cache_path().unlink()
        except OSError:
            pass

    # -- device flow

    def _acquire(self, current: Optional[AccessToken], rejected: bool) -> AccessToken:
        tok = self._try_refresh()
        if tok is not None:
            return tok
        return self._device_flow()

    def _device_flow(self) -> AccessToken:
        if not interactive():
            raise QodAuthError(
                "auth_method 'device_code' needs a person to sign in, but this run is not "
                "attached to a terminal and no usable cached refresh token was found; sign in "
                "once from a terminal (e.g. `dbt debug`), or use client_credentials, "
                "token_file or token_command for unattended runs"
            )
        device_ep = self.settings.resolve_device_endpoint()
        form = self._scope_params({})
        headers = self._client_auth(form)
        auth = http_json(device_ep, form, headers)
        device_code = auth.get("device_code")
        if not isinstance(device_code, str) or not device_code:
            raise QodAuthError(f"{device_ep} returned no device_code")
        # `verification_url` is the name Google's older endpoint uses.
        uri = auth.get("verification_uri") or auth.get("verification_url")
        user_code = auth.get("user_code", "")
        message = f"\nqod: to sign in, open {uri} and enter the code {user_code}"
        if auth.get("verification_uri_complete"):
            message += f"\n     (or open {auth['verification_uri_complete']})"
        prompt(message + "\n")
        interval = float(auth.get("interval") or 5)
        deadline = _now() + float(auth.get("expires_in") or 900)
        while True:
            if _now() >= deadline:
                raise QodAuthError("the device code expired before sign-in completed")
            sleep(interval)
            try:
                tok = self._grant({"grant_type": DEVICE_CODE_GRANT, "device_code": device_code})
            except OAuthError as e:
                if e.error == "authorization_pending":
                    continue
                if e.error == "slow_down":
                    interval += 5
                    continue
                raise
            if not self._refresh_token:
                logger.warning(
                    "qod: the provider issued no refresh token, so the next run will ask to sign "
                    "in again; add `offline_access` to `scope` if the provider requires it"
                )
            return tok


def sleep(seconds: float) -> None:
    """time.sleep, as a function tests can replace."""
    time.sleep(seconds)


def interactive() -> bool:
    """Whether someone can read a sign-in prompt and act on it.

    True when stdin or stderr is a terminal: `dbt run 2>&1 | tee log` still counts, a CI
    job or a scheduler (neither attached to a terminal) does not.
    """
    for stream in (sys.stdin, sys.stderr):
        try:
            if stream is not None and stream.isatty():
                return True
        except (AttributeError, ValueError):  # replaced or closed stream
            continue
    return False


def prompt(message: str) -> None:
    """Show a sign-in instruction to the person running dbt (stderr: visible under --quiet)."""
    print(message, file=sys.stderr, flush=True)


def default_cache_dir() -> Path:
    """The per-user cache directory for dbt-qod."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")
        return Path(base) / "dbt-qod"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "dbt-qod"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "dbt-qod"


def write_private_file(path: Path, text: str) -> None:
    """Write `text` to `path` readable by its owner only (0600; the user profile ACL on Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # One temporary file per process: two dbt runs saving at once never write into one file.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- registry

_PROVIDERS = {
    "client_credentials": ClientCredentialsProvider,
    "device_code": DeviceCodeProvider,
    "token_command": TokenCommandProvider,
}

_providers: Dict[AuthSettings, TokenProvider] = {}
_providers_lock = threading.Lock()


def provider_for(settings: AuthSettings) -> TokenProvider:
    """The process-wide provider for these settings (created on first use)."""
    with _providers_lock:
        provider = _providers.get(settings)
        if provider is None:
            if settings.method == "token":
                cls = TokenFileProvider if settings.token_file else StaticTokenProvider
            elif settings.method in _PROVIDERS:
                cls = _PROVIDERS[settings.method]
            else:
                raise QodAuthError(f"auth_method '{settings.method}' does not use a token")
            provider = cls(settings)
            _providers[settings] = provider
        return provider


def reset_providers() -> None:
    """Forget every provider and discovery document (tests)."""
    with _providers_lock:
        _providers.clear()
    with _discovery_lock:
        _discovery_cache.clear()
