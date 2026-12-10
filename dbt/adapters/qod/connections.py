import re
from contextlib import contextmanager
from typing import Any, ContextManager, Optional

import adbc_driver_flightsql.dbapi as flight_sql
from adbc_driver_flightsql import DatabaseOptions
from adbc_driver_manager import AdbcStatusCode

from dbt.adapters.contracts.connection import (
    AdapterResponse,
    Connection,
    ConnectionState,
)
from dbt.adapters.events.logging import AdapterLogger
from dbt.adapters.sql import SQLConnectionManager
from dbt_common.exceptions import DbtRuntimeError

from dbt.adapters.qod import auth
from dbt.adapters.qod.auth import AccessToken, QodAuthError, TokenProvider, provider_for
from dbt.adapters.qod.credentials import QodCredentials

logger = AdapterLogger("qod")

# Substring of the benign ADBC error raised when an update-count statement
# (DROP / INSERT / UPDATE / DELETE) advertises a `Count` FlightInfo schema but
# returns an empty stream. The statement has still executed.
_INCONSISTENT_SCHEMA = "inconsistent schema"


# The trailer the ADBC FlightSQL driver appends to an error: "(<gRPC code>; <RPC> ...".
_GRPC_TRAILER = re.compile(r"\(([A-Za-z]+); ")


def _is_unauthenticated(error: BaseException) -> bool:
    """Whether the edge refused the call's credential or session (gRPC UNAUTHENTICATED).

    The answer decides whether a statement is run a second time, so it never rests on the
    word appearing somewhere in the message (an error may quote the SQL). The driver's
    status code decides; when an error carries none (one raised while reading the result
    stream), only the driver's own trailer does: the LAST "(<code>; " of the message, which
    comes after anything the server or the statement put in it.
    """
    code = getattr(error, "status_code", None)
    if code is not None and code != AdbcStatusCode.UNKNOWN:
        return code == AdbcStatusCode.UNAUTHENTICATED
    trailers = _GRPC_TRAILER.findall(str(error))
    return bool(trailers) and trailers[-1] == "Unauthenticated"


def _adbc_connect(creds: QodCredentials, token: Optional[AccessToken]) -> Any:
    """Open an ADBC FlightSQL connection: Basic credentials, or `Authorization: Bearer`."""
    scheme = "tls" if creds.use_tls else "tcp"
    uri = f"grpc+{scheme}://{creds.host}:{creds.port}"

    header = DatabaseOptions.RPC_CALL_HEADER_PREFIX.value
    db_kwargs = {
        header + "tenant": str(creds.tenant),
        header + "pool": str(creds.pool),
    }
    if token is not None:
        db_kwargs[DatabaseOptions.AUTHORIZATION_HEADER.value] = f"Bearer {token.value}"
    else:
        if creds.username:
            db_kwargs["username"] = str(creds.username)
        if creds.password:
            db_kwargs["password"] = str(creds.password)
    if creds.use_tls and creds.tls_skip_verify:
        db_kwargs[DatabaseOptions.TLS_SKIP_VERIFY.value] = "true"
    if creds.superuser:
        db_kwargs[header + "superuser"] = "true"

    try:
        return flight_sql.connect(uri=uri, db_kwargs=db_kwargs)
    except Exception as e:  # noqa: BLE001
        # The driver's message never echoes option values (the token).
        logger.debug(f"Error connecting to qod edge at {uri}: {e}")
        raise DbtRuntimeError(f"Could not connect to qod edge at {uri}: {e}") from e


class QodCursor:
    """DBAPI cursor wrapper that forces server-side execution.

    The qod edge runs a statement on `do_get` (fetch), not at prepare, so DDL/DML
    only takes effect once the result is pulled. We fetch eagerly into a buffer on
    `execute()` and serve dbt's later `fetch*` calls from it. SELECTs are buffered
    the same way (dbt materializes them to agate tables anyway). ACL denials raise
    at prepare (inside `execute`) and propagate.

    Before each statement the handle renews a bearer token that is within its
    refresh margin (reopening the ADBC connection). A statement the edge refuses as
    UNAUTHENTICATED is retried once on a fresh connection: the edge authenticates a
    call, and checks its session, before it runs anything, so the refused statement
    did not run.
    """

    def __init__(self, handle: "QodConnectionHandle") -> None:
        self._handle = handle
        self._cursor: Any = None
        self._buffer: list = []
        self._pos = 0

    def execute(self, sql: str, bindings: Optional[Any] = None) -> None:
        self._handle.ensure_fresh()
        try:
            self._run(sql, bindings)
        except Exception as e:  # noqa: BLE001
            if not _is_unauthenticated(e):
                raise
            logger.debug("qod: the edge refused the session (UNAUTHENTICATED); reconnecting once")
            self._handle.reconnect(reject=self._handle.token)
            self._run(sql, bindings)

    def _run(self, sql: str, bindings: Optional[Any]) -> None:
        self._close_raw()
        self._pos = 0
        self._buffer = []
        self._cursor = self._handle.raw_cursor()
        if bindings is None:
            self._cursor.execute(sql)
        else:
            self._cursor.execute(sql, bindings)
        try:
            self._buffer = self._cursor.fetchall()
        except Exception as e:  # noqa: BLE001
            if _INCONSISTENT_SCHEMA in str(e):
                self._buffer = []  # update-count statement; it still ran
            else:
                raise

    @property
    def description(self):
        return self._cursor.description if self._cursor is not None else None

    @property
    def rowcount(self) -> int:
        try:
            rc = self._cursor.rowcount
            return rc if rc is not None else -1
        except Exception:  # noqa: BLE001
            return -1

    def fetchone(self):
        if self._pos >= len(self._buffer):
            return None
        row = self._buffer[self._pos]
        self._pos += 1
        return row

    def fetchmany(self, size: int = 1):
        chunk = self._buffer[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk

    def fetchall(self):
        rest = self._buffer[self._pos :]
        self._pos = len(self._buffer)
        return rest

    def _close_raw(self) -> None:
        if self._cursor is not None:
            try:
                self._cursor.close()
            except Exception:  # noqa: BLE001
                pass
            self._cursor = None

    def close(self) -> None:
        self._close_raw()


class QodConnectionHandle:
    """DBAPI connection wrapper around an ADBC FlightSQL connection it can reopen.

    The adapter keeps no session state on the edge (autocommit, no BEGIN/COMMIT, no
    TEMP relations, no prepared statement kept across calls), so closing the ADBC
    connection and opening a new one between two statements is invisible to dbt.
    """

    def __init__(
        self, credentials: QodCredentials, provider: Optional[TokenProvider] = None
    ) -> None:
        self._creds = credentials
        self._provider = provider
        self._conn: Any = None
        self.token: Optional[AccessToken] = None
        self.opened_at: float = 0.0
        self._open(provider.token() if provider is not None else None)

    @property
    def token_expires_at(self) -> Optional[float]:
        """Epoch seconds at which the bearer token expires; None if unknown or no token."""
        return self.token.expires_at if self.token is not None else None

    def _open(self, token: Optional[AccessToken]) -> None:
        self._conn = _adbc_connect(self._creds, token)
        self.token = token
        self.opened_at = auth._now()

    def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None

    def ensure_fresh(self) -> None:
        """Reopen before a statement when that gives the connection a new edge session.

        QoD ends a session at a fixed TTL after its handshake, whatever the credential.

        - Password: a connection older than `max_connection_age_s` is reopened; its new
          Basic handshake opens a new session.
        - Bearer token: the edge keeps one session per token (and tenant / pool headers),
          so a reopen on the same token lands in the same session, which still ends at the
          same time. The connection is reopened when its token, within
          `token_refresh_margin_s` of expiry, has been renewed: a new token opens a new
          session. Otherwise the session's end is left to the retry on UNAUTHENTICATED.
          A renewal that fails keeps the connection: the edge checked the token at the
          handshake and does not check it again for that session.
        """
        p = self._provider
        if p is None:
            max_age = self._creds.max_connection_age_s
            if max_age > 0 and auth._now() - self.opened_at >= max_age:
                logger.debug("qod: reopening the connection (older than max_connection_age_s)")
                self._close_conn()
                self._open(None)
            return
        current = self.token
        if current is None or not p.renewable:
            return
        if not current.refresh_due(self._creds.token_refresh_margin_s):
            return
        try:
            fresh = p.token()
        except QodAuthError as e:
            logger.debug(f"qod: keeping the connection; its token could not be renewed: {e.reason}")
            return
        if fresh.value != current.value:
            logger.debug("qod: reopening the connection (token renewed)")
            self._close_conn()
            self._open(fresh)

    def reconnect(self, reject: Optional[AccessToken] = None) -> None:
        """Reopen the connection; a token the edge refused (`reject`) is renewed first."""
        token = self._provider.token(reject=reject) if self._provider is not None else None
        self._close_conn()
        self._open(token)

    def raw_cursor(self) -> Any:
        return self._conn.cursor()

    def cursor(self) -> QodCursor:
        return QodCursor(self)

    def cancel(self) -> None:
        pass

    def commit(self) -> None:
        pass  # edge is autocommit

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        self._close_conn()


class QodConnectionManager(SQLConnectionManager):
    TYPE = "qod"

    @classmethod
    def open(cls, connection: Connection) -> Connection:
        if connection.state == ConnectionState.OPEN:
            logger.debug("Connection is already open, skipping open.")
            return connection

        creds: QodCredentials = connection.credentials
        try:
            provider = provider_for(creds.auth_settings()) if creds.uses_bearer_token else None
            handle = QodConnectionHandle(creds, provider)
        except Exception as e:  # noqa: BLE001
            connection.handle = None
            connection.state = ConnectionState.FAIL
            if isinstance(e, DbtRuntimeError):
                raise
            raise DbtRuntimeError(f"Could not connect to qod edge: {e}") from e

        connection.handle = handle
        connection.state = ConnectionState.OPEN
        return connection

    @contextmanager
    def exception_handler(self, sql: str) -> ContextManager:  # type: ignore[override]
        try:
            yield
        except DbtRuntimeError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Error running SQL: {sql}")
            raise DbtRuntimeError(str(e)) from e

    def cancel(self, connection: Connection) -> None:
        # FlightSQL statements run server-side per-call; nothing to cancel here.
        pass

    @classmethod
    def get_response(cls, cursor: Any) -> AdapterResponse:
        rows = getattr(cursor, "rowcount", -1)
        rows = rows if rows is not None else -1
        return AdapterResponse(_message="OK", rows_affected=rows)

    @classmethod
    def data_type_code_to_name(cls, type_code) -> str:
        """Map a result column's type to a DuckDB SQL type name.

        The ADBC FlightSQL driver reports `cursor.description` type codes as
        pyarrow DataType objects (used by dbt for snapshots / schema inference).
        """
        import pyarrow as pa

        t = type_code
        if not isinstance(t, pa.DataType):
            return str(t).upper()
        if pa.types.is_boolean(t):
            return "BOOLEAN"
        if pa.types.is_decimal(t):
            return f"DECIMAL({t.precision},{t.scale})"
        if pa.types.is_integer(t):
            return "BIGINT"
        if pa.types.is_floating(t):
            return "DOUBLE"
        if pa.types.is_timestamp(t):
            return "TIMESTAMP"
        if pa.types.is_date(t):
            return "DATE"
        if pa.types.is_time(t):
            return "TIME"
        if pa.types.is_string(t) or pa.types.is_large_string(t):
            return "VARCHAR"
        if pa.types.is_binary(t) or pa.types.is_large_binary(t):
            return "BLOB"
        return str(t).upper()

    # The edge is autocommit and statements may route across pool nodes, so never
    # emit BEGIN / COMMIT (they would be node-local and meaningless).
    def add_begin_query(self):
        pass

    def add_commit_query(self):
        pass

    def begin(self):
        connection = self.get_thread_connection()
        connection.transaction_open = True
        return connection

    def commit(self):
        connection = self.get_thread_connection()
        connection.transaction_open = False
        return connection
