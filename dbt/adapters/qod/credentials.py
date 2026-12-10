from dataclasses import dataclass, field
from typing import Optional, Tuple

from dbt.adapters.contracts.connection import Credentials
from dbt_common.exceptions import DbtRuntimeError

from dbt.adapters.qod.auth import (
    AUTH_METHODS,
    TOKEN_METHODS,
    AuthSettings,
    require_secure_url,
)


@dataclass
class QodCredentials(Credentials):
    """Profile fields for the Quack-on-Demand FlightSQL edge.

    `database` is the qod tenant-db / DuckLake catalog (e.g. `acme_tpch`) and
    `schema` is the DuckLake schema (e.g. `tpch1`); both are inherited from the
    base Credentials. dbt's three-part relations then render as
    `<database>.<schema>.<identifier>`, which both satisfies the edge's ACL
    qualification and targets the shared DuckLake catalog (visible across all
    nodes of a pool).

    `tenant` and `pool` are the gRPC routing headers the edge requires; the ADBC
    driver forwards them on every RPC including the Basic-auth handshake.

    `auth_method` picks the credential sent to the edge:

    - `password`: Basic `username` / `password` (the default when `username` is set).
    - `token`: a static bearer, an OIDC access token or a QoD personal access token,
      inline (`token`) or read from `token_file` (re-read whenever it changes).
    - `client_credentials`: OAuth 2.0 client credentials (`client_id`, `client_secret`).
    - `device_code`: the OAuth 2.0 device flow, for people; the refresh token is cached.
    - `token_command`: the token printed by `token_command`.

    The OAuth methods take the token endpoint from `issuer` (OIDC discovery) or from
    an explicit `token_endpoint`. Tokens are renewed `token_refresh_margin_s` seconds
    before they expire, and a password connection older than `max_connection_age_s` is
    reopened before its next statement.
    """

    host: str = "localhost"
    port: int = 31338
    tenant: str = ""
    pool: str = ""
    username: Optional[str] = None
    password: Optional[str] = field(default=None, repr=False)
    superuser: bool = False
    use_tls: bool = True
    tls_skip_verify: bool = False
    # Bearer-token authentication (see the class docstring).
    auth_method: Optional[str] = None
    token: Optional[str] = field(default=None, repr=False)
    token_file: Optional[str] = None
    token_command: Optional[str] = field(default=None, repr=False)
    issuer: Optional[str] = None
    token_endpoint: Optional[str] = None
    device_authorization_endpoint: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = field(default=None, repr=False)
    token_endpoint_auth_method: Optional[str] = None
    scope: Optional[str] = None
    audience: Optional[str] = None
    token_cache_dir: Optional[str] = None
    token_refresh_margin_s: int = 300
    # Reopen a password connection older than this before its next statement (0 disables).
    # Keep it below the edge's session TTL (QOD_SESSION_TTL_SEC, 3600 s by default). A bearer
    # connection gets a new session from a renewed token, else from the UNAUTHENTICATED retry.
    max_connection_age_s: int = 3300

    _ALIASES = {"user": "username", "dbname": "database", "catalog": "database"}

    def __post_init__(self) -> None:
        if self.auth_method is None:
            if self.username:
                self.auth_method = "password"
            elif self.token or self.token_file:
                self.auth_method = "token"
            elif self.token_command:
                self.auth_method = "token_command"
            else:
                self.auth_method = "password"
        self.auth_method = self.auth_method.strip().lower()
        self._validate_auth()

    def _validate_auth(self) -> None:
        m = self.auth_method

        def need(*names: str) -> None:
            missing = [n for n in names if not getattr(self, n)]
            if missing:
                raise DbtRuntimeError(f"qod: auth_method '{m}' requires {', '.join(missing)}")

        if m not in AUTH_METHODS:
            raise DbtRuntimeError(
                f"qod: unknown auth_method '{m}' (expected one of {', '.join(AUTH_METHODS)})"
            )
        if self.token_refresh_margin_s < 0:
            raise DbtRuntimeError("qod: token_refresh_margin_s must be >= 0")
        if self.max_connection_age_s < 0:
            raise DbtRuntimeError("qod: max_connection_age_s must be >= 0 (0 disables it)")
        if self.token_endpoint_auth_method not in (
            None,
            "client_secret_post",
            "client_secret_basic",
        ):
            raise DbtRuntimeError(
                "qod: token_endpoint_auth_method must be client_secret_post or client_secret_basic"
            )
        if m == "token":
            if bool(self.token) == bool(self.token_file):
                raise DbtRuntimeError(
                    "qod: auth_method 'token' requires exactly one of token, token_file"
                )
        elif m == "client_credentials":
            need("client_id", "client_secret")
            if not (self.issuer or self.token_endpoint):
                raise DbtRuntimeError("qod: client_credentials requires issuer or token_endpoint")
        elif m == "device_code":
            need("client_id")
            if not (self.issuer or (self.token_endpoint and self.device_authorization_endpoint)):
                raise DbtRuntimeError(
                    "qod: device_code requires issuer, or token_endpoint and "
                    "device_authorization_endpoint"
                )
        elif m == "token_command":
            need("token_command")
        if m in ("client_credentials", "device_code"):
            # These endpoints receive the client secret and refresh tokens.
            for name in ("issuer", "token_endpoint", "device_authorization_endpoint"):
                url = getattr(self, name)
                if url:
                    require_secure_url(url, f"qod: {name}")

    @property
    def uses_bearer_token(self) -> bool:
        return self.auth_method in TOKEN_METHODS

    def auth_settings(self) -> AuthSettings:
        return AuthSettings(
            method=self.auth_method or "password",
            issuer=self.issuer,
            token_endpoint=self.token_endpoint,
            device_authorization_endpoint=self.device_authorization_endpoint,
            client_id=self.client_id,
            client_secret=self.client_secret,
            token_endpoint_auth_method=self.token_endpoint_auth_method,
            scope=self.scope,
            audience=self.audience,
            token=self.token,
            token_file=self.token_file,
            token_command=self.token_command,
            token_cache_dir=self.token_cache_dir,
            refresh_margin_s=self.token_refresh_margin_s,
        )

    @property
    def type(self) -> str:
        return "qod"

    @property
    def unique_field(self) -> str:
        # Used by dbt to scope the connection cache; one per edge + tenant-db.
        return f"{self.host}:{self.port}/{self.database}"

    def _connection_keys(self) -> Tuple[str, ...]:
        # Shown by `dbt debug` (values for non-secret keys). Never list password,
        # token, client_secret or token_command (which may embed a secret).
        return (
            "host",
            "port",
            "database",
            "schema",
            "tenant",
            "pool",
            "auth_method",
            "username",
            "superuser",
            "use_tls",
            "tls_skip_verify",
            "max_connection_age_s",
            "issuer",
            "token_endpoint",
            "client_id",
            "scope",
            "audience",
            "token_file",
        )
