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

## Nodes

Drop one **PostgreSQL server** node, then wire the **server** port (top) of the query nodes to it.

### PostgreSQL server

![PostgreSQL server: connected](docs/nodes/postgres-server.png)

A database, and a pool of connections the query nodes wired to it share.

- **Host**, **Port** (`5432`), **Database** (empty: the user's name), **User**.
- **Password**: kept out of the flow files, in the project's `secrets.yaml`. `${VAR}` reads it from an Env
  node instead.
- **TLS**: `prefer` (encrypted when the server offers it), `disable`, `require` (always encrypted,
  certificate not checked) or `verify` (certificate and host name checked).
- **Connections**: at most this many queries at once (`5`).

Its status is green once connected, `connected · PostgreSQL 18.1`, and red with the reason while it waits to
reconnect (every 5 seconds). Give the user only the rights the flows need: `GRANT INSERT ON readings TO
wirefly`.

### PostgreSQL query

![PostgreSQL query: a reading saved every minute](docs/nodes/postgres-query.png)

Runs one SQL statement per message, with values taken from the message. Put them in `msg.params`, in the
order of `$1`, `$2`… (a Function node: `msg["params"] = [...]`), never in the query's text:

```sql
INSERT INTO readings (time, sensor, value) VALUES (now(), $1, $2)
```

With **Query** empty, `msg.query` is the query. The message goes on once the query is done:

- `payload`: the rows (`[{column: value}]`, `[]` for a command that returns none), or only the first row
  (or `null`) with **Output** `row`;
- `count`: the rows touched (`INSERT`, `UPDATE`, `DELETE`) or returned.

**Timeout** cancels a query after so many seconds (`30`; `0`: no limit). The status shows the result of the
last one (`INSERT 0 1`). A failed query (syntax, constraint, rights…) is an error with PostgreSQL's message,
for a Catch node; the message is not sent on.

Values are converted both ways: `numeric` comes back as a number, dates and times as ISO 8601 text,
`json`/`jsonb` as values; in `msg.params`, ISO text or milliseconds since 1970 for a timestamp, text of
digits for a number, a dict for `jsonb`… are converted to what each `$n` expects.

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
