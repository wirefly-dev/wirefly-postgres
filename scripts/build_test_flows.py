"""Writes examples/tests: the test flows of the pack, run in a real Wirefly (tests/test_flows.py).

Each check is a small flow: an inject, a Function setting msg.params (and msg.query), the node under test,
a Function gathering what comes out (messages, errors, statuses) and deciding after SETTLE seconds, a Light on
the Tests page, and a link to the Summary tab that counts them. The database is given by environment
variables (WIREFLY_TEST_PG_HOST, _PORT, _USER, _PASSWORD, _DATABASE); the checks use one table of their own,
`wirefly_tests`, created when missing, each run with keys of its own.

    uv run python scripts/build_test_flows.py
"""

from __future__ import annotations

import json
import re
import shutil
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent / "examples" / "tests"
CHANNEL = "postgres-tests-results"
TABLE = "CREATE TABLE IF NOT EXISTS wirefly_tests (k text PRIMARY KEY, v numeric, at timestamptz, doc jsonb)"
SERVER = {
    "name": "test database",
    "host": "${WIREFLY_TEST_PG_HOST:-localhost}",
    "port": "${WIREFLY_TEST_PG_PORT:-5432}",
    "user": "${WIREFLY_TEST_PG_USER:-postgres}",
    "password": "${WIREFLY_TEST_PG_PASSWORD:-wirefly-tests}",
    "database": "${WIREFLY_TEST_PG_DATABASE:-postgres}",
    "tls": "disable",
}


@dataclass
class Check:
    tab: str
    label: str
    verdict: str  # body of verdict(msgs) -> (ok, shown)
    query: str = ""
    params: str | None = None  # Python expression for msg["params"] (`key`: a key of this run), None: none
    msg_query: str | None = None  # msg.query
    output: str = "rows"
    timeout: float = 30
    errors: bool = False  # the node's errors go to the check (not its output)
    after_table: bool = False  # starts once the table exists
    settle: float = 0.5

    @property
    def slug(self) -> str:
        return re.sub(r"[^a-z0-9]+", "-", self.label.lower()).strip("-")


TABS = {
    "server": ("Server", "The PostgreSQL server node, on the database the WIREFLY_TEST_PG_* variables give."),
    "query": ("Query", "Writes and reads the table wirefly_tests (created when missing), with parameters."),
    "postgres-errors": ("Errors", "What fails is an error a Catch node gets, in PostgreSQL's words."),
}

CHECKS = [
    Check(
        "server",
        "Connects",
        "texts = [m['status']['text'] for m in msgs]\n"
        "return any(t.startswith('connected · PostgreSQL ') for t in texts), texts",
        settle=3,
    ),
    Check(
        "query",
        "Insert with parameters",
        "m = msgs[0]\nreturn m['payload'] == [] and m['count'] == 1, (m['payload'], m['count'])",
        "INSERT INTO wirefly_tests (k, v, at, doc) VALUES ($1, $2, $3, $4)",
        "[key, 1.5, '2026-12-10T08:00:00Z', {'a': [1, 2]}]",
        after_table=True,
    ),
    Check(
        "query",
        "Insert, then read it back",
        "p = msgs[0]['payload']\nreturn p == {'v': 2, 'at': '2025-12-10T08:00:00+00:00', 'doc': {'b': True}}, p",
        "WITH i AS (INSERT INTO wirefly_tests (k, v, at, doc) VALUES ($1, $2, $3, $4) RETURNING *) "
        "SELECT v, at, doc FROM i",
        "[key, '2', 1765353600000, {'b': True}]",
        output="row",
        after_table=True,
    ),
    Check(
        "query",
        "Rows",
        "m = msgs[0]\nreturn m['payload'] == [{'n': 1, 's': 'a'}, {'n': 2, 's': 'b'}] and m['count'] == 2, m['payload']",
        "SELECT * FROM (VALUES (1, 'a'), (2, 'b')) AS t(n, s) ORDER BY n",
    ),
    Check(
        "query",
        "No row",
        "m = msgs[0]\nreturn m['payload'] is None and m['count'] == 0, (m['payload'], m['count'])",
        "SELECT 1 AS n WHERE false",
        output="row",
    ),
    Check(
        "query",
        "Types as values",
        "p = msgs[0]['payload']\nreturn p == {'n': 1.25, 'd': '2026-12-10', 'j': [1, 2], 'b': True, 'z': None}, p",
        "SELECT 1.25::numeric AS n, '2026-12-10'::date AS d, '[1,2]'::jsonb AS j, true AS b, NULL AS z",
        output="row",
    ),
    Check(
        "query",
        "Query from the message",
        "p = msgs[0]['payload']\nreturn p == [{'n': 42}], p",
        params="['21']",
        msg_query="SELECT $1::int * 2 AS n",
    ),
    Check(
        "postgres-errors",
        "Syntax",
        "shown = [m.get('error', {}).get('message', 'no error') for m in msgs]\n"
        "return len(msgs) == 1 and 'syntax error' in shown[0], shown",
        "SELEC 1",
        errors=True,
    ),
    Check(
        "postgres-errors",
        "Wrong number of values",
        "shown = [m.get('error', {}).get('message', 'no error') for m in msgs]\n"
        "return len(msgs) == 1 and 'the query takes 1 value' in shown[0], shown",
        "SELECT $1::int",
        params="[]",
        errors=True,
    ),
    Check(
        "postgres-errors",
        "Missing table",
        "shown = [m.get('error', {}).get('message', 'no error') for m in msgs]\n"
        "return len(msgs) == 1 and 'relation \"wirefly_tests_missing\" does not exist' in shown[0], shown",
        "SELECT * FROM wirefly_tests_missing",
        errors=True,
    ),
    Check(
        "postgres-errors",
        "Timeout",
        "shown = [m.get('error', {}).get('message', 'no error') for m in msgs]\n"
        "return len(msgs) == 1 and 'no answer after 0.5 s' in shown[0], shown",
        "SELECT pg_sleep(5)",
        timeout=0.5,
        errors=True,
        settle=1,
    ),
]

CHECK_CODE = """\
import asyncio

LABEL = {label!r}
SETTLE = {settle!r}  # seconds to wait after the first message, for the ones that follow


def verdict(msgs):
{verdict}


MSGS = []  # not in the context, which is kept: the code runs afresh at each start, so a restart runs the check again
RUN = {{}}  # the pending verdict


async def decide(send):
    await asyncio.sleep(SETTLE)
    msgs = MSGS[:]
    try:
        ok, shown = verdict(msgs)
    except Exception as exc:  # a message of the wrong shape fails the check
        ok, shown = False, f"{{type(exc).__name__}}: {{exc}}"
    ok = bool(ok)
    node.status("green" if ok else "red", "as expected" if ok else f"got {{shown!r}}"[:120])
    await send({{"payload": shown, "ok": ok, "topic": LABEL}})


def on_message(msg, send):
    MSGS.append(msg)
    if len(MSGS) == 1:
        RUN["task"] = asyncio.ensure_future(decide(send))
"""

PARAMS_CODE = '''\
{imports}def on_message(msg, send):
    """The values of the query ($1, $2…){keyed}."""
{key}{body}
    return msg
'''
# a key of this run, for the checks that write rows (the table keeps the rows of every run)
KEY_LINE = '    key = f"run-{uuid.uuid4().hex[:12]}"\n'


def params_code(body: list[str]) -> str:
    keyed = any(re.search(r"\bkey\b", line) for line in body)
    return PARAMS_CODE.format(
        imports="import uuid\n\n\n" if keyed else "",
        keyed=", with a key of this run (the table keeps the rows of every run)" if keyed else "",
        key=KEY_LINE if keyed else "",
        body=textwrap.indent("\n".join(body), "    "),
    )


SUMMARY_CODE = '''\
TOTAL = {total}


def on_message(msg, send):
    """Counts the results of the checks (one per Light of the Tests page)."""
    results = context.get("results", {{}})
    results[msg["topic"]] = bool(msg.get("ok"))
    context.set("results", results)
    failed = sorted(k for k, ok in results.items() if not ok)
    passed = sum(results.values())
    ok = passed == TOTAL
    text = f"{{passed}}/{{TOTAL}} passed"
    if failed:
        text += " — failed: " + ", ".join(failed)
    elif len(results) < TOTAL:
        text += f" — {{TOTAL - len(results)}} waiting"
    node.status("green" if ok else ("red" if failed else "blue"), text[:120])
    return {{"payload": text, "ok": ok, "topic": "All tests"}}
'''


def node(id_: str, type_: str, x: int, y: int, config: dict[str, Any] | None = None, wires=None, **extra) -> dict:
    n = {"id": id_, "type": type_, "x": x, "y": y, "config": config or {}, "wires": wires if wires is not None else []}
    n.update(extra)
    return n


def dump(path: Path, data: Any) -> None:
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110))


def build() -> None:
    if ROOT.exists():
        shutil.rmtree(ROOT)
    flows_dir = ROOT / "flows"
    flows_dir.mkdir(parents=True)
    server_id = "server-connects-node"
    layouts = [
        {"id": "postgres-summary-light", "x": 0, "y": 0, "w": 3, "h": 1},
        {"id": "postgres-summary-text", "x": 3, "y": 0, "w": 9, "h": 1},
    ]
    order = ["postgres-summary"]

    for tab, (title, about) in TABS.items():
        (flows_dir / tab).mkdir()
        nodes = [
            node(f"{tab}-about", "comment", 0, -90, {"name": title, "text": about}),
            node(f"{tab}-report", "link-out", 1380, -90, {"name": "to the summary", "channel": CHANNEL}),
        ]
        if tab != "server":
            nodes.append(node(f"{tab}-server", "server-ref", 0, -200, {"server": server_id}))
        table_starts: list[str] = []
        y = 0
        for c in [c for c in CHECKS if c.tab == tab]:
            base = f"{tab}-{c.slug}"
            label = f"{title} · {c.label}"
            check_id, light_id, nut = f"{base}-check", f"{base}-light", f"{base}-node"
            (flows_dir / tab / f"{base}-check.py").write_text(
                CHECK_CODE.format(label=label, settle=float(c.settle), verdict=textwrap.indent(c.verdict, "    "))
            )
            nodes.append(
                node(
                    check_id,
                    "function",
                    920,
                    y,
                    {"name": f"check: {c.label}", "code": {"$file": f"{tab}/{base}-check.py"}},
                    [[light_id, f"{tab}-report"]],
                )
            )
            nodes.append(
                node(
                    light_id, "ui-light", 1150, y, {"name": c.label, "group": "Tests", "label": label, "property": "ok"}
                )
            )
            layouts.append(
                {"id": light_id, "x": 3 * (len(layouts) - 2) % 12, "y": 1 + (len(layouts) - 2) // 4, "w": 3, "h": 1}
            )

            if tab == "server":
                nodes.append(node(server_id, "postgres-server", 460, y, SERVER))
                nodes.append(
                    node(
                        f"{base}-status",
                        "status",
                        690,
                        y,
                        {"scope": "selected nodes", "nodes": [server_id]},
                        [[check_id]],
                    )
                )
                y += 140
                continue

            config = {"name": c.label, "query": c.query, "output": c.output, "timeout": c.timeout}
            nodes.append(
                node(
                    nut,
                    "postgres-query",
                    460,
                    y,
                    config,
                    [[] if c.errors else [check_id]],
                    uses={"server": f"{tab}-server"},
                )
            )
            first = nut
            if c.params is not None or c.msg_query is not None:
                body = []
                if c.params is not None:
                    body.append(f'msg["params"] = {c.params}')
                if c.msg_query is not None:
                    body.append(f'msg["query"] = {json.dumps(c.msg_query)}')
                setter = f"{base}-params"
                (flows_dir / tab / f"{setter}.py").write_text(params_code(body))
                nodes.append(
                    node(
                        setter, "function", 230, y, {"name": "values", "code": {"$file": f"{tab}/{setter}.py"}}, [[nut]]
                    )
                )
                first = setter
            if c.after_table:
                table_starts.append(first)
            else:
                nodes.append(
                    node(f"{base}-in", "inject", 0, y, {"name": c.label, "once": True, "payload": '"go"'}, [[first]])
                )
            if c.errors:
                nodes.append(
                    node(
                        f"{base}-error", "catch", 690, y + 60, {"scope": "selected nodes", "nodes": [nut]}, [[check_id]]
                    )
                )
            y += 140

        if table_starts:  # the table first, then the checks that use it
            nodes.append(
                node(
                    f"{tab}-table-in",
                    "inject",
                    -460,
                    -200,
                    {"name": "start", "once": True, "payload": '"go"'},
                    [[f"{tab}-table"]],
                )
            )
            nodes.append(
                node(
                    f"{tab}-table",
                    "postgres-query",
                    -230,
                    -200,
                    {"name": "the table", "query": TABLE},
                    [table_starts],
                    uses={"server": f"{tab}-server"},
                )
            )
        dump(flows_dir / f"{tab}.yaml", {"id": tab, "label": title, "nodes": nodes})
        order.append(tab)

    total = len(CHECKS)
    (flows_dir / "postgres-summary").mkdir()
    (flows_dir / "postgres-summary" / "postgres-summary-count.py").write_text(SUMMARY_CODE.format(total=total))
    dump(
        flows_dir / "postgres-summary.yaml",
        {
            "id": "postgres-summary",
            "label": "Summary",
            "nodes": [
                node(
                    "postgres-summary-about",
                    "comment",
                    0,
                    -90,
                    {"name": "Summary", "text": f"Every check reports here through the link channel `{CHANNEL}`."},
                ),
                node(
                    "postgres-summary-in",
                    "link-in",
                    0,
                    0,
                    {"name": "results", "channel": CHANNEL},
                    [["postgres-summary-count"]],
                ),
                node(
                    "postgres-summary-count",
                    "function",
                    230,
                    0,
                    {"name": "count the results", "code": {"$file": "postgres-summary/postgres-summary-count.py"}},
                    [["postgres-summary-light", "postgres-summary-text"]],
                ),
                node(
                    "postgres-summary-light",
                    "ui-light",
                    460,
                    0,
                    {"name": "All tests", "group": "Tests", "label": "All tests", "property": "ok"},
                ),
                node(
                    "postgres-summary-text",
                    "ui-text",
                    460,
                    90,
                    {"name": "Results", "group": "Tests", "label": "Results"},
                ),
            ],
        },
    )
    (ROOT / "dashboard.yaml").write_text(
        yaml.safe_dump({"pages": ["Tests"], "layouts": {"Tests": layouts}}, sort_keys=False)
    )
    (ROOT / "wirefly.yaml").write_text(yaml.safe_dump({"name": "postgres-tests", "flows": order}, sort_keys=False))
    print(f"{total} checks in {len(order)} tabs → {ROOT}")


if __name__ == "__main__":
    build()
