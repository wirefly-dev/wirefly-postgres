"""The PostgreSQL nodes against a real PostgreSQL 18."""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest
from conftest import needs_pg, until
from pydantic import ValidationError
from wirefly.testing import NodeHarness

from postgres_nodes import NO_SERVER, PostgresFailure, PostgresQuery, PostgresServer

pytestmark = needs_pg

SOLAR_SCHEMA = """
CREATE TABLE solar_daily (sid text NOT NULL, day date NOT NULL, kwh numeric NOT NULL, PRIMARY KEY (sid, day));
CREATE TABLE solar_readings (time timestamptz NOT NULL, sid text NOT NULL, today numeric, month numeric,
                             year numeric, lifetime numeric, PRIMARY KEY (sid, time));
"""
SOLAR_QUERY = """WITH r AS (
    INSERT INTO solar_readings (time, sid, today, month, year, lifetime)
    VALUES (now(), $1, $2, $3, $4, $5)
    RETURNING time, sid, today
)
INSERT INTO solar_daily (sid, day, kwh)
SELECT sid, (time AT TIME ZONE 'Europe/Paris')::date, today FROM r WHERE today IS NOT NULL
ON CONFLICT (sid, day) DO UPDATE SET kwh = EXCLUDED.kwh;"""


def color(h):
    return (h.status or {}).get("color")


# ---------------------------------------------------------------------------------------------- server


async def test_server_connects(server) -> None:
    assert server.status["color"] == "green" and server.status["text"].startswith("connected · PostgreSQL 18")


async def test_wrong_password_is_red_with_the_reason(pg, db) -> None:
    h = NodeHarness(
        PostgresServer,
        {
            "host": pg["host"],
            "port": pg["port"],
            "user": "postgres",
            "password": "wrong",
            "database": db,
            "tls": "disable",
        },
    )
    await h.node.on_start()
    try:
        await until(lambda: color(h) == "red", 15)
        assert "password authentication failed" in h.status["text"]
    finally:
        await h.node.on_stop()


async def test_nobody_there_is_red_then_retried() -> None:
    h = NodeHarness(PostgresServer, {"host": "127.0.0.1", "port": 1, "tls": "disable"})
    await h.node.on_start()
    h.node.connection.retry = 0.1
    try:
        await until(lambda: color(h) == "red", 15)
        assert "refused" in h.status["text"]
        await until(lambda: color(h) == "yellow", 5)  # trying again
    finally:
        await h.node.on_stop()


async def test_reconnects_after_the_database_drops_it(server, wire, sql) -> None:
    q = await wire({"query": "SELECT 1 AS one"})
    await sql(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'postgres' AND pid <> pg_backend_pid()"
        " AND datname = current_database()"
    )
    with pytest.raises(PostgresFailure, match="connection"):  # the pool's connection was killed: this query fails…
        await q.input({})
    await q.input({})  # …the next one works at once (a new connection)…
    assert q.sent[-1][1]["payload"] == [{"one": 1}]
    await until(lambda: server.node.connection.connected, 5)  # …and the check, woken up, says so
    assert q.status["color"] == "green"


def test_server_settings() -> None:
    with pytest.raises(ValidationError):
        PostgresServer.Config.model_validate({"host": ""})
    with pytest.raises(ValidationError):
        PostgresServer.Config.model_validate({"port": 0})
    with pytest.raises(ValidationError):
        PostgresServer.Config.model_validate({"tls": "maybe"})
    schema = PostgresServer.Config.model_json_schema()
    assert schema["properties"]["password"]["format"] == "password"


# ---------------------------------------------------------------------------------------------- query


async def test_without_a_server() -> None:
    h = NodeHarness(PostgresQuery, {"query": "SELECT 1"})
    await h.node.on_start()
    assert h.status == {"color": "red", "text": NO_SERVER}
    with pytest.raises(PostgresFailure, match="connect a PostgreSQL server"):
        await h.input({})


async def test_insert_select_and_counts(wire, sql) -> None:
    await sql("CREATE TABLE t (id serial PRIMARY KEY, name text, v numeric, at timestamptz, doc jsonb)")
    ins = await wire({"query": "INSERT INTO t (name, v, at, doc) VALUES ($1, $2, $3, $4)"})
    await ins.input({"payload": "keep", "topic": "x", "params": ["a", 1.5, "2026-12-10T08:00:00Z", {"k": [1, 2]}]})
    msg = ins.sent[-1][1]
    assert msg["payload"] == [] and msg["count"] == 1 and msg["topic"] == "x"
    assert ins.status == {"color": "green", "text": "INSERT 0 1"}
    await ins.input({"params": ["b", "2", 1_765_353_600_000, None]})

    rows = await wire({"query": "SELECT name, v, at, doc FROM t ORDER BY id"}, node_id="rows")
    await rows.input({})
    assert rows.sent[-1][1]["payload"] == [
        {"name": "a", "v": 1.5, "at": "2026-12-10T08:00:00+00:00", "doc": {"k": [1, 2]}},
        {"name": "b", "v": 2, "at": "2025-12-10T08:00:00+00:00", "doc": None},
    ]
    assert rows.sent[-1][1]["count"] == 2 and rows.status == {"color": "green", "text": "2 rows"}

    one = await wire({"query": "SELECT name FROM t WHERE v > $1 ORDER BY id", "output": "row"}, node_id="row")
    await one.input({"params": [1]})
    assert one.sent[-1][1]["payload"] == {"name": "a"}
    await one.input({"params": [100]})
    assert one.sent[-1][1]["payload"] is None and one.sent[-1][1]["count"] == 0

    upd = await wire({"query": "UPDATE t SET v = v + 1"}, node_id="upd")
    await upd.input({})
    assert upd.sent[-1][1]["count"] == 2 and upd.status["text"] == "UPDATE 2"

    ret = await wire({"query": "DELETE FROM t WHERE name = $1 RETURNING id"}, node_id="del")
    await ret.input({"params": ["a"]})
    assert ret.sent[-1][1]["payload"] == [{"id": 1}] and ret.sent[-1][1]["count"] == 1


async def test_query_from_the_message(wire) -> None:
    q = await wire()
    await q.input({"query": "SELECT $1::int + 1 AS n", "params": ["41"]})
    assert q.sent[-1][1]["payload"] == [{"n": 42}]
    with pytest.raises(PostgresFailure, match="no query"):
        await q.input({})
    fixed = await wire({"query": "SELECT 1 AS n"}, node_id="fixed")
    await fixed.input({"query": "DROP TABLE x"})  # the node's query wins: msg.query is not run
    assert fixed.sent[-1][1]["payload"] == [{"n": 1}]


async def test_errors_are_postgres_own_words(wire, sql) -> None:
    await sql("CREATE TABLE u (id int PRIMARY KEY)")
    q = await wire({"query": "INSERT INTO u VALUES ($1)"})
    await q.input({"params": [1]})
    with pytest.raises(PostgresFailure, match="duplicate key value violates unique constraint"):
        await q.input({"params": [1]})
    assert color(q) == "red"
    with pytest.raises(PostgresFailure, match="the query takes 1 value"):
        await q.input({"params": []})
    with pytest.raises(PostgresFailure, match=r"msg\.params must be a list"):
        await q.input({"params": "1"})
    with pytest.raises(PostgresFailure, match=r"msg\.params: "):
        await q.input({"params": ["not a number"]})
    bad = await wire({"query": "SELEC 1"}, node_id="syntax")
    with pytest.raises(PostgresFailure, match="syntax error"):
        await bad.input({})
    two = await wire({"query": "SELECT 1; SELECT 2"}, node_id="two")
    with pytest.raises(PostgresFailure, match="multiple commands"):
        await two.input({})
    assert q.node._conn.connected  # none of these is a lost connection


async def test_no_params_is_fine(wire) -> None:
    q = await wire({"query": "SELECT 1 AS n"})
    await q.input({"params": None})
    assert q.sent[-1][1]["payload"] == [{"n": 1}]


async def test_timeout_cancels_the_query(wire, sql) -> None:
    q = await wire({"query": "SELECT pg_sleep(5)", "timeout": 0.3})
    with pytest.raises(PostgresFailure, match=r"no answer after 0\.3 s"):
        await q.input({})
    await asyncio.sleep(0.3)
    running = await sql(
        "SELECT count(*) AS n FROM pg_stat_activity WHERE query = 'SELECT pg_sleep(5)' AND state = 'active'"
    )
    assert running[0]["n"] == 0
    ok = await wire({"query": "SELECT 1 AS n"}, node_id="after")
    await ok.input({})  # the pool still works
    assert ok.sent[-1][1]["payload"] == [{"n": 1}]


async def test_queries_run_side_by_side(wire) -> None:
    q = await wire({"query": "SELECT pg_sleep(0.5), $1::int AS n"})
    started = asyncio.get_running_loop().time()
    await asyncio.gather(*(q.input({"params": [i]}) for i in range(5)))
    assert asyncio.get_running_loop().time() - started < 2  # 5 connections: not 2.5 s
    assert sorted(m["payload"][0]["n"] for _, m in q.sent) == [0, 1, 2, 3, 4]


async def test_types_come_back_as_plain_values(wire) -> None:
    q = await wire(
        {
            "query": "SELECT 1::int8 AS i, 1.25::numeric AS n, 2.5::float8 AS f, true AS b, 'x'::text AS t,"
            " '2026-12-10'::date AS d, '00000000-0000-0000-0000-000000000001'::uuid AS u,"
            " ARRAY[1,2] AS a, '\\x00ff'::bytea AS y, '[1,2]'::json AS j, NULL AS z,"
            " '1 day'::interval AS iv",
            "output": "row",
        }
    )
    await q.input({})
    assert q.sent[-1][1]["payload"] == {
        "i": 1,
        "n": 1.25,
        "f": 2.5,
        "b": True,
        "t": "x",
        "d": "2026-12-10",
        "u": "00000000-0000-0000-0000-000000000001",
        "a": [1, 2],
        "y": b"\x00\xff",
        "j": [1, 2],
        "z": None,
        "iv": 86400.0,
    }


async def test_stop_detaches(wire, server) -> None:
    q = await wire({"query": "SELECT 1"})
    await q.stop()
    assert q.node._on_conn_status not in server.node.connection.status_listeners
    server.node.connection._set(False, "disconnected: x")
    assert q.status["color"] == "green"  # no longer follows the server


async def test_follows_the_server_state(wire, server) -> None:
    q = await wire({"query": "SELECT 1"})
    assert color(q) == "green"
    server.node.connection._set(False, "disconnected: gone")
    assert q.status == {"color": "red", "text": "disconnected: gone"}
    await q.input({})  # the pool is still open: the query is tried
    server.node.connection._set(True, "connected")


# ---------------------------------------------------------------------------------------------- mainserv's solar flow


async def test_the_solar_query_as_node_red_ran_it(pg, db, sql) -> None:
    """The query and rights of mainserv's solar recording (ported from Node-RED), with its own role."""
    for statement in SOLAR_SCHEMA.strip().split(";\n"):
        if statement.strip():
            await sql(statement)
    await sql("DROP ROLE IF EXISTS writer")
    await sql("CREATE ROLE writer LOGIN PASSWORD 'w'")
    await sql(f"GRANT CONNECT ON DATABASE {db} TO writer")
    await sql("GRANT USAGE ON SCHEMA public TO writer")
    await sql("GRANT SELECT, INSERT ON solar_readings TO writer")
    await sql("GRANT SELECT, INSERT, UPDATE ON solar_daily TO writer")

    srv = NodeHarness(
        PostgresServer,
        {"host": pg["host"], "port": pg["port"], "user": "writer", "password": "w", "database": db, "tls": "disable"},
        node_id="srv",
    )
    await srv.node.on_start()
    try:
        await until(lambda: srv.node.connection.connected, 15)
        q = NodeHarness(PostgresQuery, {"query": SOLAR_QUERY})
        q.node.servers["server"] = srv.node
        await q.node.on_start()
        await q.input({"topic": "apsystems/ABC/system", "params": ["ABC", 3.2, 80.5, 900.25, 5000]})
        await q.input({"params": ["ABC", 4.1, 81.4, 901.15, 5000.9]})  # same day: the daily total follows
        await q.input({"params": ["ABC", None, None, 901.15, 5001]})  # ECU silent: reading kept, day untouched
        readings = await sql("SELECT sid, today, lifetime FROM solar_readings ORDER BY time")
        assert [(r["sid"], r["today"] and float(r["today"]), float(r["lifetime"])) for r in readings] == [
            ("ABC", 3.2, 5000),
            ("ABC", 4.1, 5000.9),
            ("ABC", None, 5001),
        ]
        daily = await sql("SELECT sid, day, kwh FROM solar_daily")
        paris_today = dt.datetime.now(dt.UTC).astimezone(__import__("zoneinfo").ZoneInfo("Europe/Paris")).date()
        assert [(r["sid"], r["day"], float(r["kwh"])) for r in daily] == [("ABC", paris_today, 4.1)]
        assert [m["count"] for _, m in q.sent] == [1, 1, 0]

        # the role cannot do more than that
        drop = NodeHarness(PostgresQuery, {"query": "DELETE FROM solar_readings"}, node_id="drop")
        drop.node.servers["server"] = srv.node
        await drop.node.on_start()
        with pytest.raises(PostgresFailure, match="permission denied"):
            await drop.input({})
    finally:
        await srv.node.on_stop()
        await sql("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM writer")
        await sql("REVOKE ALL ON SCHEMA public FROM writer")
        await sql(f"REVOKE ALL ON DATABASE {db} FROM writer")
