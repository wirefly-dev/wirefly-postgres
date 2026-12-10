"""A pool of connections to a PostgreSQL database, shared by the nodes wired to a PostgreSQL server node.

It opens the pool (retrying every few seconds while the database cannot be reached), checks it every
CHECK seconds, and reports its state to the nodes listening.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl as ssl_module
from collections.abc import Callable
from typing import Any

import asyncpg

log = logging.getLogger("wirefly.postgres")

StatusFn = Callable[[bool, str], None]

RETRY = 5.0  # seconds between two attempts to open the pool
CHECK = 30.0  # seconds between two checks of an open pool
CONNECT_TIMEOUT = 10.0
CHECK_TIMEOUT = 3.0


class NotConnected(ConnectionError):
    """The database is not connected (yet, or any more)."""


def describe_error(exc: BaseException) -> str:
    """A short, readable reason for a failure to reach or use the database."""
    if isinstance(exc, asyncpg.PostgresError):
        text = str(getattr(exc, "message", "") or exc).strip()
        detail = getattr(exc, "detail", None)
        return f"{text} ({detail})" if detail else text or type(exc).__name__
    if isinstance(exc, TimeoutError):
        return "no answer (timeout)"
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused (is PostgreSQL running, on this host and port?)"
    if isinstance(exc, OSError) and getattr(exc, "strerror", None):
        return str(exc.strerror)
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def ssl_of(mode: str) -> Any:
    """asyncpg's ssl argument for a mode: disable, prefer, require (encrypted, certificate not checked)
    or verify (encrypted, certificate and host name checked against the system's authorities)."""
    if mode == "verify":
        return ssl_module.create_default_context()
    return mode


async def _setup(conn: asyncpg.Connection) -> None:
    for kind in ("json", "jsonb"):
        await conn.set_type_codec(kind, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


class PgConnection:
    def __init__(
        self, host: str, port: int, database: str, user: str, password: str, ssl: str = "prefer", pool_size: int = 5
    ) -> None:
        self.options: dict[str, Any] = {
            "host": host,
            "port": port,
            "database": database or None,
            "user": user or None,
            "password": password or None,
            "ssl": ssl_of(ssl),
        }
        self.pool_size = pool_size
        self.pool: asyncpg.Pool | None = None
        self.connected = False
        self.version = ""
        self.status_listeners: set[StatusFn] = set()
        self._task: asyncio.Task[None] | None = None
        self.retry = RETRY
        self.check = CHECK
        self._wake = asyncio.Event()  # set by lost(): check now

    def start(self) -> None:
        self._set(False, "connecting…")
        self._task = asyncio.get_running_loop().create_task(self._run(), name=f"postgres {self.options['host']}")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        await self._drop()
        self.connected = False

    def get_pool(self) -> asyncpg.Pool:
        """The pool while it is open, even after a node lost a connection (the pool opens new ones)."""
        if self.pool is None:
            raise NotConnected("the database is not connected")
        return self.pool

    def lost(self, exc: BaseException) -> None:
        """A node's query failed because its connection did (the database restarted, or closed it): the pool
        opens new connections for the next queries; until the next check says the database answers, the
        node shows it."""
        if self.pool is not None:
            asyncio.get_running_loop().create_task(self._expire(self.pool))
        if self.connected:
            self._set(False, f"disconnected: {describe_error(exc)}")
        self._wake.set()

    @staticmethod
    async def _expire(pool: asyncpg.Pool) -> None:
        with contextlib.suppress(Exception):
            await pool.expire_connections()

    async def _run(self) -> None:
        while True:
            opened = False
            try:
                self.pool = await asyncio.wait_for(
                    asyncpg.create_pool(
                        min_size=1,
                        max_size=self.pool_size,
                        timeout=CONNECT_TIMEOUT,
                        init=_setup,
                        **self.options,
                    ),
                    CONNECT_TIMEOUT + 5,
                )
                self.version = str(await self.pool.fetchval("SHOW server_version")).split(" ")[0]
                opened = True
                self._set(True, f"connected · PostgreSQL {self.version}")
                while True:  # checked now and then (every second after a node lost its connection)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            self._wake.wait(), self.check if self.connected else min(self.check, 1.0)
                        )
                    self._wake.clear()
                    await self._check()
                    if not self.connected:
                        self._set(True, f"connected · PostgreSQL {self.version}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — any failure is a lost connection: shown, then retried
                reason = describe_error(exc)
                if self.connected:
                    log.warning("PostgreSQL %s: connection lost: %s", self.options["host"], reason)
                self._set(False, f"disconnected: {reason}")
            await self._drop()
            if not opened:  # the database could not be reached: wait before trying again
                await asyncio.sleep(self.retry)
            self._set(False, "connecting…")

    async def _check(self) -> None:
        """SELECT 1 on a connection of its own, outside the pool: a pool holding a connection the database
        closed can hang on it. The pool replaces such connections itself (see lost())."""
        conn = await asyncpg.connect(timeout=CHECK_TIMEOUT, **self.options)
        try:
            await asyncio.wait_for(conn.fetchval("SELECT 1"), CHECK_TIMEOUT)
        finally:
            conn.terminate()

    async def _drop(self) -> None:
        pool, self.pool = self.pool, None
        if pool is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(pool.close(), 5)
            if not pool._closed:
                pool.terminate()

    def _set(self, connected: bool, text: str) -> None:
        self.connected = connected
        for listener in list(self.status_listeners):
            try:
                listener(connected, text)
            except Exception:
                log.exception("PostgreSQL status listener failed")
