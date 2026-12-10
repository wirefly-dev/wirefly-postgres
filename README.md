# Wirefly — PostgreSQL

PostgreSQL nodes for Wirefly: a **PostgreSQL server** node (a pool of connections, shared) and a
**PostgreSQL query** node that runs a SQL statement with values taken from the message (`msg.params` for
`$1`, `$2`…). To record sensor readings, solar production or anything a flow sees, and read it back.

## Install

In Wirefly: **Manage palette** › **Install** › *From git*, give this repository's address,
`https://github.com/wirefly-dev/wirefly-postgres` (a path to a local clone works too), then **Preview**.
Wirefly reads `wirefly-pack.toml` and shows every check it made: the Wirefly version it needs (0.10 or later),
the node file and the Python package it installs (asyncpg). Read the code, then **Install**. The query node
appears in the palette's **Storage** category, the server node in **Servers**.

## Use

1. Drop a **PostgreSQL server** node: host, port, database, user, password (kept in the project's
   `secrets.yaml`, or `${VAR}` for an environment variable), TLS. Its status turns green:
   `connected · PostgreSQL 18.1`.
2. Drop **PostgreSQL query** nodes and wire their **server** port (top) to it.
3. Put the values in `msg.params`, in the order of `$1`, `$2`… (a Function node: `msg["params"] = [...]`),
   never in the query's text:

```sql
INSERT INTO readings (time, sensor, value) VALUES (now(), $1, $2)
```

| | |
| --- | --- |
| In | `msg.params` (a list), `msg.query` when **Query** is empty |
| Out | `payload`: the rows (`[{column: value}]`), or the first row with **Output** `row`; `count`: rows touched or returned |
| Errors | PostgreSQL's message (syntax, constraint, rights…), for a Catch node; the message is not sent on |

Values are converted both ways: `numeric` comes back as a number, dates and times as ISO 8601 text,
`json`/`jsonb` as values; in `msg.params`, ISO text or milliseconds since 1970 for a timestamp, text of
digits for a number, a dict for `jsonb`… are converted to what each `$n` expects.

Give the database user only the rights the flows need: `GRANT INSERT ON readings TO wirefly`.

## Example flows

`examples/postgres.yaml` creates a `readings` table, writes a made-up reading every 10 seconds and reads the
last five back. After installing the pack, copy it into the project's `flows/` folder and restart Wirefly:

```bash
cp examples/postgres.yaml <project>/flows/
```

## Test flows

`examples/tests` is a Wirefly project that checks the nodes for real on a database of your choice: it writes
to a table of its own, `wirefly_tests` (created when missing), reads, and fails on purpose. **All tests**
turns green on the **Tests** page when the 11 checks pass (a few seconds). Give it the database with
environment variables, e.g. a throwaway one:

```bash
docker run -d --name wirefly-tests-pg -e POSTGRES_PASSWORD=wirefly-tests -p 127.0.0.1:5432:5432 postgres:18-alpine
export WIREFLY_TEST_PG_HOST=localhost WIREFLY_TEST_PG_PORT=5432 WIREFLY_TEST_PG_USER=postgres \
       WIREFLY_TEST_PG_PASSWORD=wirefly-tests WIREFLY_TEST_PG_DATABASE=postgres
cp -r examples/tests/{flows,dashboard.yaml,wirefly.yaml} <project>/   # an empty project: they replace its flows
```

## Development

```bash
uv sync                 # Wirefly (../wirefly/backend, editable), asyncpg, pytest
uv run wirefly pack check   # the checks Manage palette runs before installing: https://wirefly.dev/nodes/pack-checks/
uv run ruff check . && uv run ruff format --check .   # lint, as the CI
uv run pytest           # runs a throwaway PostgreSQL 18 in Docker; WIREFLY_NO_DOCKER=1 skips what needs it,
                        # WIREFLY_OFFLINE=1 the install-as-a-pack test (it needs PyPI)
uv run python scripts/build_test_flows.py   # writes examples/tests again after a change of its checks
```

CI (`.github/workflows/ci.yml`) runs ruff, `wirefly pack check --head` and the tests against the newest Wirefly
release on every push and every Monday; Actions › CI › Run workflow tests another Wirefly tag or branch.

The pack is what `wirefly-pack.toml` names: the node file at the root (`postgres_nodes.py`), the package
`wirefly_postgres/` (the shared pool and the conversion of values, no node) and the Python dependency.
`pyproject.toml`, `scripts/` and `tests/` are for development only.
