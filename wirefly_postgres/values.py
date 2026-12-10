"""What PostgreSQL answers, as values a message can carry (JSON, plus bytes)."""

from __future__ import annotations

import datetime as dt
import decimal
import ipaddress
import json
import uuid
from typing import Any

import asyncpg


def plain(value: Any) -> Any:
    """A column's value as a message value: numeric → int or float, dates and times → ISO 8601 text,
    uuid and addresses → text, json/jsonb → the decoded value, arrays and records → lists."""
    if value is None or isinstance(value, bool | int | float | str | bytes):
        return value
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            return None if value.is_nan() else str(value)
        return int(value) if value == value.to_integral_value() and value.as_tuple().exponent >= 0 else float(value)
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(
        value,
        uuid.UUID
        | ipaddress.IPv4Address
        | ipaddress.IPv6Address
        | ipaddress.IPv4Network
        | ipaddress.IPv6Network
        | ipaddress.IPv4Interface
        | ipaddress.IPv6Interface,
    ):
        return str(value)
    if isinstance(value, asyncpg.Record):
        return [plain(v) for v in value.values()]
    if isinstance(value, list | tuple):
        return [plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, asyncpg.Range):
        return {
            "lower": plain(value.lower),
            "upper": plain(value.upper),
            "lowerInclusive": value.lower_inc,
            "upperInclusive": value.upper_inc,
            "empty": value.isempty,
        }
    return str(value)  # anything else (geometry, money…): its text


def row_of(record: asyncpg.Record) -> dict[str, Any]:
    return {key: plain(value) for key, value in record.items()}


def json_codec(text: str) -> Any:
    return json.loads(text)


def count_of(status: str | None) -> int | None:
    """The number of rows a command touched, from its status: `INSERT 0 3` → 3, `UPDATE 2` → 2."""
    if not status:
        return None
    last = status.rsplit(" ", 1)[-1]
    return int(last) if last.isdigit() else None


_INTS = {"int2", "int4", "int8", "oid"}
_FLOATS = {"float4", "float8"}
_TEXTS = {"text", "varchar", "bpchar", "name", "citext"}


def param_for(value: Any, type_name: str) -> Any:
    """A message value as asyncpg takes it for a parameter of this PostgreSQL type. asyncpg never converts
    by itself: ISO text becomes a date or time, text of digits a number, a number text for a text column.
    What cannot be converted is passed as it is, for asyncpg to say what is wrong."""
    if value is None:
        return None
    try:
        if type_name == "timestamptz" or type_name == "timestamp":
            if isinstance(value, str):
                parsed = dt.datetime.fromisoformat(value.strip())
                if type_name == "timestamptz" and parsed.tzinfo is None:
                    parsed = parsed.astimezone()  # no zone given: this machine's
                if type_name == "timestamp" and parsed.tzinfo is not None:
                    parsed = parsed.replace(tzinfo=None)
                return parsed
            if isinstance(value, int | float) and not isinstance(value, bool):  # milliseconds since 1970
                parsed = dt.datetime.fromtimestamp(value / 1000, dt.UTC)
                return parsed if type_name == "timestamptz" else parsed.replace(tzinfo=None)
        elif type_name == "date" and isinstance(value, str):
            return dt.date.fromisoformat(value.strip()[:10])
        elif type_name in ("time", "timetz") and isinstance(value, str):
            return dt.time.fromisoformat(value.strip())
        elif type_name == "numeric" and isinstance(value, int | float | str) and not isinstance(value, bool):
            return decimal.Decimal(str(value).strip())
        elif type_name in _INTS and isinstance(value, str):
            return int(value.strip())
        elif type_name in _INTS and isinstance(value, float) and value.is_integer():
            return int(value)
        elif type_name in _FLOATS and isinstance(value, str | int) and not isinstance(value, bool):
            return float(value)
        elif type_name in _TEXTS and isinstance(value, int | float | bool):
            return json.dumps(value)
        elif type_name == "bool" and isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return value.strip().lower() == "true"
    except (ValueError, decimal.InvalidOperation):
        pass
    return value
