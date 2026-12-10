"""A minimal in-process OAuth 2.0 / OIDC provider for the unit tests.

Serves discovery, a token endpoint (client_credentials, refresh_token, device_code)
and a device-authorization endpoint on 127.0.0.1, and records every request.
"""

from __future__ import annotations

import base64
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional


def make_jwt(claims: Dict[str, Any]) -> str:
    """An unsigned JWT-shaped string (the adapter never verifies signatures)."""

    def b64(obj: Dict[str, Any]) -> str:
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{b64({'alg': 'none', 'typ': 'JWT'})}.{b64(claims)}.sig"


class FakeOidc:
    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.client_id = "dbt-robot"
        self.client_secret = "s3cr3t-value"
        self.expires_in: Optional[int] = 3600  # None: rely on the JWT exp claim
        self.issue_refresh_tokens = False
        self.refresh_ok = True
        self.auth_methods = ["client_secret_post", "client_secret_basic"]
        self.scopes_supported: Optional[List[str]] = None  # None: not advertised
        self.device_pending = 1  # authorization_pending answers before success
        self.device_slow_down = 0
        self.token_down = False  # the token endpoint answers 503
        self.redirect_get_to: Optional[str] = None  # every GET answers 302 to this URL
        self.redirect_post_to: Optional[str] = None  # every POST answers 302 to this URL
        self.issued = 0
        self.lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.base = f"http://127.0.0.1:{self._server.server_address[1]}"
        self.issuer = self.base + "/realms/test"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    # -- helpers

    def requests_to(self, suffix: str) -> List[Dict[str, Any]]:
        return [r for r in self.requests if r["path"].endswith(suffix)]

    def _new_token(self) -> Dict[str, Any]:
        with self.lock:
            self.issued += 1
            n = self.issued
        now = int(time.time())
        access = make_jwt({"sub": "robot", "exp": now + 3600, "n": n})
        body: Dict[str, Any] = {"access_token": access, "token_type": "Bearer"}
        if self.expires_in is not None:
            body["expires_in"] = self.expires_in
        if self.issue_refresh_tokens:
            body["refresh_token"] = f"refresh-{n}"
        return body

    def _client_ok(self, form: Dict[str, str], headers: Dict[str, str]) -> bool:
        auth = headers.get("Authorization", "")
        if auth.startswith("Basic "):
            user, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
            return (urllib.parse.unquote(user), urllib.parse.unquote(pw)) == (
                self.client_id,
                self.client_secret,
            )
        if "client_secret" in form:
            return (form.get("client_id"), form["client_secret"]) == (
                self.client_id,
                self.client_secret,
            )
        return form.get("client_id") == self.client_id  # public client

    # -- HTTP

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # silence
                pass

            def _send(self, status: int, body: Dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _redirect(self, location: str) -> None:
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                headers = {k: v for k, v in self.headers.items()}
                fake.requests.append(
                    {"path": self.path, "method": "GET", "form": {}, "headers": headers}
                )
                if fake.redirect_get_to:
                    self._redirect(fake.redirect_get_to)
                elif self.path == "/realms/test/.well-known/openid-configuration":
                    self._send(
                        200,
                        {
                            "issuer": fake.issuer,
                            "token_endpoint": fake.base + "/token",
                            "device_authorization_endpoint": fake.base + "/device",
                            "token_endpoint_auth_methods_supported": fake.auth_methods,
                            **(
                                {"scopes_supported": fake.scopes_supported}
                                if fake.scopes_supported is not None
                                else {}
                            ),
                        },
                    )
                else:
                    self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                form = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode()))
                headers = {k: v for k, v in self.headers.items()}
                fake.requests.append(
                    {"path": self.path, "method": "POST", "form": form, "headers": headers}
                )
                if fake.redirect_post_to:
                    self._redirect(fake.redirect_post_to)
                    return
                if fake.token_down and self.path == "/token":
                    self._send(503, {"error": "temporarily_unavailable"})
                    return
                if not fake._client_ok(form, headers):
                    self._send(
                        401,
                        {"error": "invalid_client", "error_description": "bad client\nsecond"},
                    )
                    return
                if self.path == "/device":
                    self._send(
                        200,
                        {
                            "device_code": "dev-code",
                            "user_code": "ABCD-EFGH",
                            "verification_uri": fake.base + "/activate",
                            "expires_in": 600,
                            "interval": 1,
                        },
                    )
                    return
                grant = form.get("grant_type")
                if grant == "client_credentials":
                    self._send(200, fake._new_token())
                elif grant == "refresh_token":
                    if fake.refresh_ok and form.get("refresh_token", "").startswith("refresh-"):
                        self._send(200, fake._new_token())
                    else:
                        self._send(400, {"error": "invalid_grant", "error_description": "expired"})
                elif grant == "urn:ietf:params:oauth:grant-type:device_code":
                    if fake.device_slow_down > 0:
                        fake.device_slow_down -= 1
                        self._send(400, {"error": "slow_down"})
                    elif fake.device_pending > 0:
                        fake.device_pending -= 1
                        self._send(400, {"error": "authorization_pending"})
                    else:
                        self._send(200, fake._new_token())
                else:
                    self._send(400, {"error": "unsupported_grant_type"})

        return Handler
