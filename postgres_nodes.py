"""PostgreSQL: a database server node, and a node that runs a query with the message's parameters."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Literal

import asyncpg
from wirefly.node import Field, Msg, Node, SendFn, Server

from wirefly_postgres.connection import NotConnected, PgConnection, describe_error
from wirefly_postgres.values import count_of, param_for, row_of

NO_SERVER = "connect a PostgreSQL server"
CONNECTION_ERRORS = (
    asyncpg.ConnectionDoesNotExistError,
    asyncpg.PostgresConnectionError,
    asyncpg.InternalClientError,
    ConnectionError,
    OSError,
)


class PostgresFailure(RuntimeError):
    """The query failed: the message says why (PostgreSQL's own words), a Catch node can handle it."""


class PostgresServer(Server):
    """A PostgreSQL database: a pool of connections, shared by the PostgreSQL query nodes wired to it.

    Wire its service port to the **server** port of PostgreSQL query nodes.

    ### Configuration
    - **Host** — the server's name or address. Default `localhost`. `${VAR}` reads an environment variable,
      as in every field.
    - **Port** — default `5432`.
    - **Database** — the database's name. Empty: the user's name.
    - **User** — the role Wirefly signs in as. Give it only the rights the flows need (`GRANT INSERT ON …`).
    - **Password** — kept out of the flow files, in the project's `secrets.yaml` (not shared through git).
      `${VAR}` reads it from an environment variable instead.
    - **TLS** — `prefer` (default: encrypted when the server offers it), `disable`, `require` (always
      encrypted, certificate not checked) or `verify` (always encrypted, certificate and host name checked
      against the system's authorities).
    - **Connections** — at most this many queries run at once (1 to 50). Default `5`.

    ### Details
    - Status under the node: yellow `connecting…`, green `connected · PostgreSQL 18.1`, red with the reason
      while waiting to reconnect (every 5 seconds). The connection is checked every 30 seconds.
    - `json` and `jsonb` columns are read and written as values (a dict, a list…), not as text.
    """

    type = "postgres-server"
    label = "PostgreSQL server"
    icon = "database"
    provides = "postgres"

    class Config(Server.Config):
        host: str = Field(default="localhost", title="Host", check="required", max_length=500)
        port: int = Field(default=5432, ge=1, le=65535, title="Port")
        database: str = Field(default="", title="Database", max_length=200)
        user: str = Field(default="", title="User", max_length=200)
        password: str = Field(default="", title="Password", max_length=1000, json_schema_extra={"format": "password"})
        tls: Literal["prefer", "disable", "require", "verify"] = Field(default="prefer", title="TLS")
        connections: int = Field(default=5, ge=1, le=50, title="Connections")

    connection: PgConnection | None = None

    async def on_start(self) -> None:
        c = self.config
        self.connection = PgConnection(c.host, c.port, c.database, c.user, c.password, c.tls, c.connections)
        self.connection.status_listeners.add(self._on_status)
        self.connection.start()

    def _on_status(self, connected: bool, text: str) -> None:
        self.status("green" if connected else ("yellow" if "connecting" in text else "red"), text)

    async def on_stop(self) -> None:
        if self.connection is not None:
            await self.connection.close()
            self.connection = None


class PostgresQuery(Node):
    """Runs a SQL query on a PostgreSQL database, with values taken from the message.

    ### Inputs
    - **Input** — runs the query once per message (several can run at once, up to the server's
      **Connections**). `msg.params` is the list of values for `$1`, `$2`…, in order: never put values in
      the query's text. With **Query** empty, `msg.query` is the query.

    ### Outputs
    - **Output** — the incoming message once the query is done:
      - `payload` — `rows`: the rows (a list of `{column: value}`, `[]` for a command that returns none);
        `row`: the first row, or `null`;
      - `count` — the rows the command touched (`INSERT`, `UPDATE`, `DELETE`), or the rows returned.

    ### Configuration
    - **Query** — one SQL statement, e.g.
      `INSERT INTO readings (time, sensor, value) VALUES (now(), $1, $2)` or
      `SELECT * FROM readings WHERE sensor = $1 ORDER BY time DESC LIMIT 10`. A `WITH … INSERT … RETURNING`
      counts as one statement.
    - **Output** — `rows` (default) or `row`.
    - **Timeout** — seconds after which the query is cancelled and fails. Default `30`; `0`: no limit.

    ### Details
    - Values: numbers stay numbers (`numeric` → int or float), dates and times become ISO 8601 text,
      `json`/`jsonb` the decoded value, `uuid` text, arrays lists, `bytea` bytes. In `msg.params`, a value is
      converted to what its `$n` expects: ISO text (`2026-12-10T08:00:00Z`) or milliseconds since 1970
      for a timestamp (`Date.now()`-style), ISO text for a date, text of digits or a number for a number, a
      number for text; a dict or a list for `json`/`jsonb`. A timestamp without a time zone is taken in
      this machine's.
    - A failed query (syntax, constraint, rights, wrong type of parameter…) is an error with PostgreSQL's
      message, that a Catch node can handle; the message is not sent on.
    - Status: green with the count of the last query, red with the last error.
    """

    type = "postgres-query"
    label = "PostgreSQL query"
    category = "storage"
    icon = "database"
    inputs = 1
    outputs = 1
    uses = {"server": "postgres"}  # noqa: RUF012 - class-level declaration, never mutated

    class Config(Node.Config):
        query: str = Field(default="", title="Query", max_length=100_000, json_schema_extra={"format": "textarea"})
        output: Literal["rows", "row"] = Field(default="rows", title="Output")
        timeout: float = Field(default=30, ge=0, le=86400, title="Timeout")

    _conn: PgConnection | None = None

    async def on_start(self) -> None:
        server = self.server("server")
        conn = getattr(server, "connection", None)
        if not isinstance(conn, PgConnection):
            self.status("red", NO_SERVER)
            return
        self._conn = conn
        conn.status_listeners.add(self._on_conn_status)
        self._on_conn_status(conn.connected, "connected" if conn.connected else "connecting…")

    def _on_conn_status(self, connected: bool, text: str) -> None:
        self.status("green" if connected else ("yellow" if "connecting" in text else "red"), text)

    async def on_message(self, msg: Msg, send: SendFn) -> None:
        if self._conn is None:
            raise PostgresFailure(NO_SERVER)
        query = self.config.query.strip() or (msg.get("query").strip() if isinstance(msg.get("query"), str) else "")
        if not query:
            raise PostgresFailure("no query (set Query, or msg.query)")
        params = msg.get("params", [])
        if params is None:
            params = []
        if not isinstance(params, list | tuple):
            raise PostgresFailure(f"msg.params must be a list of values for $1, $2…, not {type(params).__name__}")
        try:
            pool = self._conn.get_pool()
        except NotConnected as exc:
            raise PostgresFailure("the PostgreSQL server is not connected") from exc
        timeout = self.config.timeout or None
        try:
            async with asyncio.timeout(timeout):
                async with pool.acquire() as conn:
                    try:
                        stmt = await conn.prepare(query)
                        types = [t.name for t in stmt.get_parameters()]
                        if len(params) != len(types):
                            raise PostgresFailure(
                                f"the query takes {len(types)} value{'s' if len(types) != 1 else ''} ($1…), "
                                f"msg.params has {len(params)}"
                            )
                        records = await stmt.fetch(*[param_for(p, t) for p, t in zip(params, types, strict=True)])
                        status = stmt.get_statusmsg()
                    except CONNECTION_ERRORS:
                        with contextlib.suppress(Exception):
                            conn.terminate()  # broken: never handed out again, the pool opens a new one
                        raise
        except TimeoutError as exc:
            self.status("red", "timeout")
            raise PostgresFailure(f"no answer after {self.config.timeout:g} s (the query was cancelled)") from exc
        except asyncpg.DataError as exc:  # a parameter of the wrong type
            self.status("red", "wrong parameter")
            raise PostgresFailure(f"msg.params: {exc}") from exc
        except asyncpg.PostgresError as exc:
            if isinstance(exc, asyncpg.PostgresConnectionError):
                self._conn.lost(exc)
            self.status("red", describe_error(exc)[:120])
            raise PostgresFailure(describe_error(exc)) from exc
        except CONNECTION_ERRORS as exc:
            self._conn.lost(exc)
            self.status("red", "connection lost")
            raise PostgresFailure(f"connection lost: {describe_error(exc)}") from exc
        except (TypeError, ValueError, OverflowError) as exc:  # a parameter of the wrong type
            self.status("red", "wrong parameter")
            raise PostgresFailure(f"msg.params: {exc}") from exc
        except asyncpg.InterfaceError as exc:
            self.status("red", describe_error(exc)[:120])
            raise PostgresFailure(describe_error(exc)) from exc
        rows = [row_of(r) for r in records]
        count = count_of(status)
        if count is None or status.startswith("SELECT"):
            count = len(rows)
        self.status("green", f"{status or 'done'}" if not status.startswith("SELECT") else f"{len(rows)} rows")
        msg["payload"] = rows if self.config.output == "rows" else (rows[0] if rows else None)
        msg["count"] = count
        await send(msg)

    async def on_stop(self) -> None:
        if self._conn is not None:
            self._conn.status_listeners.discard(self._on_conn_status)
            self._conn = None
