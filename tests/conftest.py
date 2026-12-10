"""A throwaway PostgreSQL 18 in Docker for the session, a server node on it, query nodes wired to it."""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Callable
from typing import Any

import aiodocker
import asyncpg
import pytest
from wirefly.testing import NodeHarness

IMAGE = "postgres:18-alpine"
PASSWORD = "wirefly-tests"


def docker_available() -> bool:
    if os.environ.get("WIREFLY_NO_DOCKER") == "1":
        return False

    async def probe() -> bool:
        try:
            async with aiodocker.Docker() as d:
                await asyncio.wait_for(d.version(), 5)
                return True
        except Exception:  # noqa: BLE001 — whatever fails, there is no usable Docker here
            return False

    return asyncio.run(probe())


DOCKER = docker_available()
needs_pg = pytest.mark.skipif(not DOCKER, reason="no local Docker for PostgreSQL (or WIREFLY_NO_DOCKER=1)")


async def until(check: Callable[[], Any], timeout: float = 10.0, step: float = 0.05) -> Any:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        value = check()
        if value:
            return value
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"still false after {timeout} s")
        await asyncio.sleep(step)


async def start_postgres() -> tuple[str, int]:
    """A PostgreSQL container on a free port of 127.0.0.1: (its id, the port), once it accepts connections."""
    async with aiodocker.Docker() as d:
        try:
            await d.images.inspect(IMAGE)
        except aiodocker.DockerError:
            await d.images.pull(IMAGE)
        ctr = await d.containers.run(
            {
                "Image": IMAGE,
                "Env": [f"POSTGRES_PASSWORD={PASSWORD}"],
                "Labels": {"wirefly.test": "postgres"},
                "HostConfig": {
                    "PortBindings": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}]},
                    "AutoRemove": True,
                },
            },
            name=f"wftest-pg-{secrets.token_hex(3)}",
        )
        info = await ctr.show()
        port = int(info["NetworkSettings"]["Ports"]["5432/tcp"][0]["HostPort"])
    deadline = asyncio.get_running_loop().time() + 60
    while True:  # the image starts a first server for its setup, then the real one: wait for two answers
        try:
            conn = await asyncpg.connect(host="127.0.0.1", port=port, user="postgres", password=PASSWORD, timeout=2)
            await conn.close()
            await asyncio.sleep(1)
            conn = await asyncpg.connect(host="127.0.0.1", port=port, user="postgres", password=PASSWORD, timeout=2)
            await conn.close()
            return ctr.id, port
        except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, TimeoutError):
            if asyncio.get_running_loop().time() > deadline:
                raise
            await asyncio.sleep(0.3)


async def stop_postgres(cid: str) -> None:
    async with aiodocker.Docker() as d:
        try:
            await d.containers.container(cid).delete(force=True)
        except aiodocker.DockerError:
            pass


@pytest.fixture(scope="session")
def pg():
    """{"host", "port", "user", "password", "database"} of a PostgreSQL for the whole session."""
    if not DOCKER:
        pytest.skip("no local Docker")
    cid, port = asyncio.run(start_postgres())
    yield {"host": "127.0.0.1", "port": port, "user": "postgres", "password": PASSWORD, "database": "postgres"}
    asyncio.run(stop_postgres(cid))


@pytest.fixture
async def db(pg):
    """A fresh database for one test; its name."""
    name = f"t_{secrets.token_hex(4)}"
    conn = await asyncpg.connect(**pg)
    await conn.execute(f"CREATE DATABASE {name}")
    await conn.close()
    yield name
    conn = await asyncpg.connect(**pg)
    await conn.execute(f"DROP DATABASE {name} WITH (FORCE)")
    await conn.close()


@pytest.fixture
async def sql(pg, db):
    """sql(query, *args) -> rows, run as the superuser on the test's database (to set it up and check)."""
    conn = await asyncpg.connect(**{**pg, "database": db})

    async def run(query: str, *args: Any):
        return await conn.fetch(query, *args)

    yield run
    await conn.close()


@pytest.fixture
async def server(pg, db):
    """A started PostgreSQL server node on the test's database, connected."""
    from postgres_nodes import PostgresServer

    h = NodeHarness(
        PostgresServer,
        {
            "host": pg["host"],
            "port": pg["port"],
            "user": pg["user"],
            "password": pg["password"],
            "database": db,
            "tls": "disable",
        },
        node_id="pg",
    )
    await h.node.on_start()
    await until(lambda: h.node.connection.connected, 15)
    yield h
    await h.node.on_stop()


@pytest.fixture
async def wire(server):
    """wire(config) -> a started PostgreSQL query node wired to `server`."""
    from postgres_nodes import PostgresQuery

    started: list[NodeHarness] = []

    async def make(config=None, node_id="q"):
        h = NodeHarness(PostgresQuery, config or {}, node_id=node_id)
        h.node.servers["server"] = server.node
        await h.node.on_start()
        started.append(h)
        return h

    yield make
    for h in started:
        await h.stop()
