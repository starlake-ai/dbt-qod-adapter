"""Connection open, margin-triggered reopen and the single UNAUTHENTICATED retry (fake ADBC)."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import adbc_driver_manager
import pytest
from adbc_driver_flightsql import DatabaseOptions
from adbc_driver_manager import AdbcStatusCode
from dbt.adapters.contracts.connection import Connection, ConnectionState
from dbt_common.exceptions import DbtRuntimeError

from dbt.adapters.qod import auth, connections
from dbt.adapters.qod.auth import AccessToken, AuthSettings, QodAuthError, TokenProvider
from dbt.adapters.qod.connections import QodConnectionHandle, QodConnectionManager
from dbt.adapters.qod.credentials import QodCredentials

AUTH = DatabaseOptions.AUTHORIZATION_HEADER.value
HDR = DatabaseOptions.RPC_CALL_HEADER_PREFIX.value


def unauthenticated() -> Exception:
    return adbc_driver_manager.ProgrammingError(
        "UNAUTHENTICATED: [FlightSQL] session expired (Unauthenticated; DoGet)",
        status_code=AdbcStatusCode.UNAUTHENTICATED,
    )


class FakeCursor:
    def __init__(self, conn: "FakeConn") -> None:
        self.conn = conn
        self.description = [("x", None)]
        self.rowcount = 1

    def execute(self, sql: str, *args: Any) -> None:
        self.conn.adbc.statements.append((self.conn.index, sql))
        if self.conn.adbc.failures:
            raise self.conn.adbc.failures.pop(0)

    def fetchall(self) -> List[tuple]:
        if self.conn.adbc.fetch_failures:
            raise self.conn.adbc.fetch_failures.pop(0)
        return [(1,)]

    def close(self) -> None:
        pass


class FakeConn:
    def __init__(self, adbc: "FakeAdbc", index: int) -> None:
        self.adbc = adbc
        self.index = index
        self.closed = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def close(self) -> None:
        self.closed = True


class FakeAdbc:
    """Stands in for adbc_driver_flightsql.dbapi.connect."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, str]] = []
        self.conns: List[FakeConn] = []
        self.statements: List[tuple] = []
        self.failures: List[Exception] = []  # raised by cursor.execute (GetFlightInfo)
        self.fetch_failures: List[Exception] = []  # raised by fetchall (DoGet)

    def connect(self, uri: str, db_kwargs: Dict[str, str]) -> FakeConn:
        self.calls.append(dict(db_kwargs, uri=uri))
        conn = FakeConn(self, len(self.conns))
        self.conns.append(conn)
        return conn


class ListProvider(TokenProvider):
    """Hands out the given tokens in order; a rejected or stale token moves to the next."""

    def __init__(self, tokens: List[AccessToken], renewable: bool = True) -> None:
        super().__init__(AuthSettings(method="token_command", token_command="x"))
        self._queue = list(tokens)
        self.renewable = renewable
        self.acquired = 0

    def _acquire(self, current: Optional[AccessToken], rejected: bool) -> AccessToken:
        self.acquired += 1
        return self._queue.pop(0) if self._queue else current  # type: ignore[return-value]


class FailingProvider(TokenProvider):
    """Hands out one token, then fails every renewal (an identity provider that is down)."""

    def __init__(self, first: AccessToken) -> None:
        super().__init__(AuthSettings(method="token_command", token_command="x"))
        self._first = first

    def _acquire(self, current: Optional[AccessToken], rejected: bool) -> AccessToken:
        if current is None:
            return self._first
        raise QodAuthError("idp down")


@pytest.fixture
def adbc(monkeypatch) -> FakeAdbc:
    fake = FakeAdbc()
    monkeypatch.setattr(connections.flight_sql, "connect", fake.connect)
    auth.reset_providers()
    yield fake
    auth.reset_providers()


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        t = time.time()

    c = Clock()
    monkeypatch.setattr(auth, "_now", lambda: c.t)
    return c


def creds(**kw) -> QodCredentials:
    base = {"database": "acme_tpch", "schema": "dbt", "tenant": "acme", "pool": "bi"}
    return QodCredentials.from_dict({**base, **kw})


def open_connection(c: QodCredentials) -> Connection:
    return QodConnectionManager.open(Connection(type="qod", name="test", credentials=c))


# --------------------------------------------------------------------------- open


def test_password_auth_unchanged(adbc):
    conn = open_connection(creds(username="admin", password="pw", superuser=True))
    assert conn.state == ConnectionState.OPEN
    (call,) = adbc.calls
    assert call["username"] == "admin" and call["password"] == "pw"
    assert AUTH not in call
    assert call[HDR + "tenant"] == "acme" and call[HDR + "pool"] == "bi"
    assert call[HDR + "superuser"] == "true"
    assert conn.handle.token_expires_at is None


def test_bearer_token_sent_instead_of_basic(adbc):
    conn = open_connection(creds(token="qod_pat_abc", tls_skip_verify=True))
    (call,) = adbc.calls
    assert call[AUTH] == "Bearer qod_pat_abc"
    assert "username" not in call and "password" not in call
    assert call[DatabaseOptions.TLS_SKIP_VERIFY.value] == "true"
    assert call["uri"] == "grpc+tls://localhost:31338"
    assert conn.handle.token_expires_at is None  # a PAT carries no expiry


def test_token_failure_marks_the_connection_failed(adbc, tmp_path):
    c = creds(token_file=str(tmp_path / "missing"))
    connection = Connection(type="qod", name="test", credentials=c)
    with pytest.raises(DbtRuntimeError, match="cannot read token_file"):
        QodConnectionManager.open(connection)
    assert connection.state == ConnectionState.FAIL
    assert adbc.calls == []


def test_threads_share_one_provider(adbc, tmp_path):
    f = tmp_path / "t"
    f.write_text("file-token")
    c = creds(token_file=str(f))
    open_connection(c)
    open_connection(creds(token_file=str(f)))
    assert [call[AUTH] for call in adbc.calls] == ["Bearer file-token"] * 2
    assert len(auth._providers) == 1


# --------------------------------------------------------------------------- renewal


def handle_with(adbc: FakeAdbc, provider: TokenProvider, **kw) -> QodConnectionHandle:
    return QodConnectionHandle(creds(token="unused", **kw), provider)


def test_reopens_on_a_fresh_token_within_the_margin(adbc, clock):
    now = clock.t
    t1 = AccessToken("tok-1", expires_at=now + 3600, obtained_at=now)
    t2 = AccessToken("tok-2", expires_at=now + 7200, obtained_at=now + 3400)
    h = handle_with(
        adbc, ListProvider([t1, t2]), token_refresh_margin_s=300, max_connection_age_s=0
    )
    cur = h.cursor()
    cur.execute("select 1")
    clock.t = now + 3200  # 400 s left: outside the margin
    cur.execute("select 2")
    assert len(adbc.conns) == 1
    clock.t = now + 3400  # 200 s left: renew before the statement
    cur.execute("select 3")
    assert [c[AUTH] for c in adbc.calls] == ["Bearer tok-1", "Bearer tok-2"]
    assert adbc.conns[0].closed
    assert adbc.statements == [(0, "select 1"), (0, "select 2"), (1, "select 3")]
    assert h.token_expires_at == now + 7200
    assert cur.fetchall() == [(1,)]


def test_no_reopen_when_the_provider_has_nothing_newer(adbc, clock):
    now = clock.t
    t1 = AccessToken("tok-1", expires_at=now + 3600, obtained_at=now)
    h = handle_with(adbc, ListProvider([t1]), max_connection_age_s=0)
    clock.t = now + 3500
    h.cursor().execute("select 1")
    h.cursor().execute("select 2")
    assert len(adbc.conns) == 1


def test_static_token_is_never_reopened(adbc, clock):
    now = clock.t
    t1 = AccessToken("tok-1", expires_at=now + 100, obtained_at=now - 3500)
    provider = ListProvider([t1], renewable=False)
    h = handle_with(adbc, provider, max_connection_age_s=0)
    h.cursor().execute("select 1")
    assert len(adbc.conns) == 1 and provider.acquired == 1


def test_failed_renewal_keeps_the_connection(adbc, clock):
    now = clock.t
    provider = FailingProvider(AccessToken("tok-1", expires_at=now + 3600, obtained_at=now))
    h = handle_with(adbc, provider)
    cur = h.cursor()
    clock.t = now + 3400  # due; the renewal fails while the token is still valid
    cur.execute("select 1")
    clock.t = now + 3700  # expired, and the renewal still fails
    cur.execute("select 2")
    assert len(adbc.conns) == 1
    assert adbc.statements == [(0, "select 1"), (0, "select 2")]
    # once the session ends, the retry's new connection needs a token: the failure surfaces
    adbc.failures.append(unauthenticated())
    with pytest.raises(QodAuthError, match="idp down"):
        cur.execute("select 3")


# --------------------------------------------------------------------------- retry


@pytest.mark.parametrize("stage", ["execute", "fetch"])
def test_unauthenticated_statement_is_retried_once(adbc, clock, stage):
    now = clock.t
    t1 = AccessToken("tok-1", expires_at=now + 3600, obtained_at=now)
    t2 = AccessToken("tok-2", expires_at=now + 3600, obtained_at=now)
    provider = ListProvider([t1, t2])
    h = handle_with(adbc, provider)
    (adbc.failures if stage == "execute" else adbc.fetch_failures).append(unauthenticated())
    cur = h.cursor()
    cur.execute("create table t as select 1")
    assert [c[AUTH] for c in adbc.calls] == ["Bearer tok-1", "Bearer tok-2"]
    assert adbc.conns[0].closed
    assert adbc.statements[-1] == (1, "create table t as select 1")
    assert cur.fetchone() == (1,)


def test_second_unauthenticated_propagates(adbc, clock):
    now = clock.t
    t1 = AccessToken("tok-1", expires_at=now + 3600, obtained_at=now)
    h = handle_with(adbc, ListProvider([t1]))
    adbc.failures.extend([unauthenticated(), unauthenticated()])
    with pytest.raises(adbc_driver_manager.ProgrammingError):
        h.cursor().execute("select 1")
    assert len(adbc.conns) == 2


def test_password_session_expiry_is_retried_too(adbc):
    conn = open_connection(creds(username="admin", password="pw"))
    adbc.failures.append(unauthenticated())
    conn.handle.cursor().execute("select 1")
    assert len(adbc.calls) == 2 and adbc.calls[1]["username"] == "admin"


def test_other_errors_are_not_retried(adbc, clock):
    now = clock.t
    h = handle_with(adbc, ListProvider([AccessToken("tok-1", now + 3600, now)]))
    adbc.failures.append(
        adbc_driver_manager.ProgrammingError(
            "permission denied", status_code=AdbcStatusCode.UNAUTHORIZED
        )
    )
    with pytest.raises(adbc_driver_manager.ProgrammingError, match="permission denied"):
        h.cursor().execute("select 1")
    assert len(adbc.conns) == 1


@pytest.mark.parametrize(
    "message",
    [
        # the word quoted from the statement, with and without a driver trailer
        "Binder Error: column \"unauthenticated\" not found",
        "[FlightSQL] no table 'UNAUTHENTICATED: x (Unauthenticated; DoGet)' (InvalidArgument; DoGet)",
    ],
)
def test_error_only_mentioning_unauthenticated_is_not_retried(adbc, clock, message):
    now = clock.t
    h = handle_with(adbc, ListProvider([AccessToken("tok-1", now + 3600, now)]))
    adbc.fetch_failures.append(RuntimeError(message))  # no status code
    with pytest.raises(RuntimeError):
        h.cursor().execute("insert into t select 1")
    assert len(adbc.conns) == 1 and len(adbc.statements) == 1


def test_unauthenticated_without_status_code_is_recognised_by_the_trailer(adbc, clock):
    now = clock.t
    t1 = AccessToken("tok-1", now + 3600, now)
    t2 = AccessToken("tok-2", now + 3600, now)
    h = handle_with(adbc, ListProvider([t1, t2]))
    adbc.fetch_failures.append(
        OSError("[FlightSQL] session expired (Unauthenticated; DoGet: endpoint 0: [])")
    )
    h.cursor().execute("select 1")
    assert len(adbc.conns) == 2


def test_update_count_statements_still_succeed(adbc):
    conn = open_connection(creds(token="x"))
    adbc.fetch_failures.append(RuntimeError("inconsistent schema: Count vs empty"))
    cur = conn.handle.cursor()
    cur.execute("drop table t")
    assert cur.fetchall() == []


# --------------------------------------------------------------------------- connection age


def test_old_password_connection_is_reopened(adbc, clock):
    conn = open_connection(creds(username="admin", password="pw"))
    start = clock.t
    cur = conn.handle.cursor()
    clock.t = start + 3299
    cur.execute("select 1")
    assert len(adbc.conns) == 1
    clock.t = start + 3300
    cur.execute("select 2")
    assert len(adbc.conns) == 2 and adbc.conns[0].closed
    assert adbc.calls[1]["username"] == "admin" and AUTH not in adbc.calls[1]
    assert adbc.statements[-1] == (1, "select 2")
    clock.t = start + 3400  # the age counts from the reopen
    cur.execute("select 3")
    assert len(adbc.conns) == 2


def test_old_bearer_connection_with_an_unchanged_token_is_not_reopened(adbc, clock):
    # The edge keeps one session per token: a reopen on the same token would land in it.
    conn = open_connection(creds(token="qod_pat_abc", max_connection_age_s=600))
    clock.t += 600
    conn.handle.cursor().execute("select 1")
    assert len(adbc.conns) == 1
    # the session's end is left to the retry, whose new connection opens a new session
    adbc.failures.append(unauthenticated())
    conn.handle.cursor().execute("select 2")
    assert [c[AUTH] for c in adbc.calls] == ["Bearer qod_pat_abc"] * 2
    assert adbc.statements[-1] == (1, "select 2")


def test_bearer_connection_is_reopened_on_a_renewed_token_not_by_age(adbc, clock):
    now = clock.t
    t1 = AccessToken("tok-1", expires_at=now + 7200, obtained_at=now)
    t2 = AccessToken("tok-2", expires_at=now + 14400, obtained_at=now + 6950)
    provider = ListProvider([t1, t2])
    h = handle_with(adbc, provider, max_connection_age_s=3300)
    clock.t = now + 3400  # older than max_connection_age_s, the token not due
    h.cursor().execute("select 1")
    assert len(adbc.conns) == 1 and provider.acquired == 1
    clock.t = now + 6950  # 250 s left: renewed, so a new session
    h.cursor().execute("select 2")
    assert [c[AUTH] for c in adbc.calls] == ["Bearer tok-1", "Bearer tok-2"]
    assert provider.acquired == 2


def test_zero_disables_the_age_check(adbc, clock):
    conn = open_connection(creds(username="admin", password="pw", max_connection_age_s=0))
    clock.t += 100000
    conn.handle.cursor().execute("select 1")
    assert len(adbc.conns) == 1
