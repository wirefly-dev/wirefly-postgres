"""Values between PostgreSQL and messages: no database needed."""

from __future__ import annotations

import datetime as dt
import decimal
import ipaddress
import uuid

import asyncpg
import pytest

from wirefly_postgres.connection import describe_error, ssl_of
from wirefly_postgres.values import count_of, param_for, plain


@pytest.mark.parametrize(
    ("value", "out"),
    [
        (None, None),
        (True, True),
        (3, 3),
        (1.5, 1.5),
        ("x", "x"),
        (b"\x00", b"\x00"),
        (decimal.Decimal(12), 12),
        (decimal.Decimal("12.50"), 12.5),
        (decimal.Decimal("1E+2"), 100),
        (decimal.Decimal("NaN"), None),
        (decimal.Decimal("Infinity"), "Infinity"),
        (dt.datetime(2026, 12, 10, 8, 0, tzinfo=dt.UTC), "2026-12-10T08:00:00+00:00"),
        (dt.date(2026, 12, 10), "2026-12-10"),
        (dt.time(8, 30), "08:30:00"),
        (dt.timedelta(minutes=2), 120.0),
        (uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001"),
        (ipaddress.ip_address("192.168.1.1"), "192.168.1.1"),
        (ipaddress.ip_network("10.0.0.0/8"), "10.0.0.0/8"),
        ([1, decimal.Decimal("2.5"), None], [1, 2.5, None]),
        ({"a": decimal.Decimal(1)}, {"a": 1}),
    ],
)
def test_plain(value, out) -> None:
    assert plain(value) == out


def test_plain_range_and_unknown() -> None:
    r = plain(asyncpg.Range(1, 5))
    assert r == {"lower": 1, "upper": 5, "lowerInclusive": True, "upperInclusive": False, "empty": False}

    class Box:
        def __str__(self) -> str:
            return "(1,1),(0,0)"

    assert plain(Box()) == "(1,1),(0,0)"


@pytest.mark.parametrize(
    ("status", "count"),
    [
        ("INSERT 0 3", 3),
        ("UPDATE 2", 2),
        ("DELETE 0", 0),
        ("SELECT 5", 5),
        ("CREATE TABLE", None),
        ("", None),
        (None, None),
    ],
)
def test_count_of(status, count) -> None:
    assert count_of(status) == count


def test_param_timestamps() -> None:
    utc = param_for("2026-12-10T08:00:00Z", "timestamptz")
    assert utc == dt.datetime(2026, 12, 10, 8, 0, tzinfo=dt.UTC)
    local = param_for("2026-12-10T08:00:00", "timestamptz")
    assert local.tzinfo is not None and local.replace(tzinfo=None) == dt.datetime(2026, 12, 10, 8, 0)
    assert param_for(1_765_353_600_000, "timestamptz") == dt.datetime(2025, 12, 10, 8, 0, tzinfo=dt.UTC)
    assert param_for("2026-12-10T08:00:00+01:00", "timestamp") == dt.datetime(2026, 12, 10, 8, 0)
    assert param_for(0, "timestamp") == dt.datetime(1970, 1, 1)


@pytest.mark.parametrize(
    ("value", "kind", "out"),
    [
        ("2026-12-10", "date", dt.date(2026, 12, 10)),
        ("2026-12-10T08:00:00Z", "date", dt.date(2026, 12, 10)),
        ("08:30", "time", dt.time(8, 30)),
        (1.1, "numeric", decimal.Decimal("1.1")),
        (" 2 ", "numeric", decimal.Decimal(2)),
        (3, "numeric", decimal.Decimal(3)),
        ("42", "int4", 42),
        (42.0, "int8", 42),
        (42.5, "int4", 42.5),
        ("1.5", "float8", 1.5),
        (2, "float4", 2.0),
        (3, "text", "3"),
        (True, "varchar", "true"),
        (1.5, "text", "1.5"),
        ("TRUE", "bool", True),
        ("false", "bool", False),
        ("not a date", "date", "not a date"),
        ("x", "int4", "x"),
        ("x", "numeric", "x"),
        (None, "int4", None),
        ({"a": 1}, "jsonb", {"a": 1}),
        (True, "numeric", True),
        ("t", "text", "t"),
    ],
)
def test_param_for(value, kind, out) -> None:
    assert param_for(value, kind) == out


def test_describe_error_and_ssl() -> None:
    assert describe_error(TimeoutError()) == "no answer (timeout)"
    assert "refused" in describe_error(ConnectionRefusedError(111, "Connection refused"))
    assert describe_error(OSError(113, "No route to host")) == "No route to host"
    assert describe_error(RuntimeError("x")) == "RuntimeError: x"
    assert ssl_of("prefer") == "prefer" and ssl_of("disable") == "disable"
    assert ssl_of("verify").check_hostname is True
