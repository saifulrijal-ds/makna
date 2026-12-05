"""The tools of the two arms that are the same in both: the bounds on what a tool returns, and
`run_sql` (docs/EVALS.md section 5.1, 5.5).

`run_sql` is the one place the agent comparison runs SQL (Makna runs none, D-21). It reads the
sample database as the read-only role of `MAKNA_ENGINE_URL` (never the application database), and
holds to these rules, each one tested:

- every statement runs in a **read-only transaction** (`BEGIN READ ONLY`), which is rolled back
  and whose connection is closed afterwards, so nothing is ever committed;
- **one statement** only, and only a query: it is declared as a server-side cursor, which the
  server refuses to take with a second command and which takes no INSERT, UPDATE, DELETE or DDL;
- a **statement timeout** of `SQL_TIMEOUT_SECONDS` seconds;
- at most `SQL_ROW_LIMIT` (1000) rows, plus one to see that there are more, leave the server (a
  named cursor and `fetchmany`), and the text of a result is bounded to
  `RESULT_LIMIT` characters: rows are left out, and `truncated` says so;
- a statement the database refuses goes back to the model as a short error result (the class of
  the error, its SQLSTATE and the primary message, at most `ERROR_LIMIT` characters), never as an
  exception that ends the run. That text can hold a personal value
  (docs/notes/engine-error-text-can-carry-a-personal-value.md): it is scanned like any other tool
  result, and nothing here logs it;
- the command refuses to start (`check_engine_role`) when the engine role could write.
"""

from __future__ import annotations

import datetime
import json
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Protocol

import psycopg
import psycopg.sql

from evals.agent.model import HarnessError, SetupError, ToolDecl
from evals.sqlrun import runnable_sql

RESULT_LIMIT = 20_000
"""The most characters of one tool result the model sees (and the run record stores)."""
SQL_ROW_LIMIT = 1000
SQL_TIMEOUT_SECONDS = 15
FETCH_BATCH = 25
"""Rows fetched at a time. The result is read until its text is longer than the result bound, so
at most one batch beyond the bound is ever held: 25 rows of at most 20,001 characters each, which
is 2 MB even when every character takes 4 bytes."""
ERROR_LIMIT = 500
CLIPPED = "\n[clipped: the result is longer than {limit} characters]"
SCHEMA = "core"
POWERFUL_ROLES = (
    "pg_read_all_stats",
    "pg_read_server_files",
    "pg_write_server_files",
    "pg_execute_server_program",
    "pg_signal_backend",
)
"""Roles whose members can read other sessions' statements, read or write server files, run
programs, or signal other sessions: the engine role must be none of them (WP-22B safety M9)."""


def bound_text(text: str, limit: int = RESULT_LIMIT) -> str:
    """`text`, or its first `limit` characters and a visible mark that it was cut."""
    if len(text) <= limit:
        return text
    return text[:limit] + CLIPPED.format(limit=limit)


class Toolbox(Protocol):
    """What the loop needs of an arm's tools."""

    @property
    def declarations(self) -> Sequence[ToolDecl]: ...

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """The result text of a tool call. A tool the model got wrong (an unknown name, a missing
        argument, a refused statement) is an `error` result, not an exception. Raises
        `HarnessError` when the tools themselves cannot be reached."""
        ...


RUN_SQL = ToolDecl(
    name="run_sql",
    description=(
        "Run one read-only SQL statement on the company's PostgreSQL database and return its "
        "columns and rows as JSON. The tables are in schema core (for example core.contracts). "
        "One statement per call; the statement times out after "
        f"{SQL_TIMEOUT_SECONDS} seconds; at most {SQL_ROW_LIMIT} rows are returned (`truncated` "
        "says when there were more). A statement that fails returns its error."
    ),
    parameters={
        "type": "object",
        "properties": {"sql": {"type": "string", "description": "One SQL statement."}},
        "required": ["sql"],
    },
)


def _json_default(value: object) -> object:
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else str(value)
    if isinstance(value, datetime.datetime | datetime.date | datetime.time):
        return value.isoformat()
    if isinstance(value, bytes | bytearray | memoryview):
        return "\\x" + bytes(value).hex()
    return str(value)


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=_json_default, separators=(",", ":"))


def error_result(message: str) -> str:
    return _dumps({"error": message[:ERROR_LIMIT]})


class SqlTool:
    """`run_sql` on the sample database of one URL (see the module docstring)."""

    def __init__(
        self,
        url: str,
        *,
        timeout_seconds: int = SQL_TIMEOUT_SECONDS,
        row_limit: int = SQL_ROW_LIMIT,
        result_limit: int = RESULT_LIMIT,
    ) -> None:
        self._url = url
        self._timeout_ms = timeout_seconds * 1000
        self._row_limit = row_limit
        self._result_limit = result_limit

    def _connect(self) -> psycopg.Connection[Any]:
        connection = psycopg.connect(
            self._url,
            autocommit=False,
            connect_timeout=10,
            # a stalled network ends the call instead of hanging it (ignored on a socket)
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
            tcp_user_timeout=60_000,
            options=(
                f"-c statement_timeout={self._timeout_ms} -c lock_timeout=5000 "
                "-c idle_in_transaction_session_timeout=60000"
            ),
        )
        connection.read_only = True
        return connection

    def check_engine_role(self) -> None:
        """Raises `SetupError` unless the role can only read: not a superuser, no write or
        CREATE privilege on anything in the database (any schema), no membership of a role that
        reads server files or other sessions' statements or signals them, and a read-only
        transaction. Also that the sample tables of schema core are there."""
        try:
            connection = self._connect()
        except psycopg.Error as error:
            raise SetupError(
                "cannot connect to the engine database of MAKNA_ENGINE_URL "
                f"({type(error).__name__})"
            ) from None
        try:
            superuser = connection.execute(
                "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
            ).fetchone()
            writable = connection.execute(
                "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg\\_toast%' "
                "AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S') AND ("
                "has_table_privilege(c.oid, 'INSERT') OR has_table_privilege(c.oid, 'UPDATE') "
                "OR has_table_privilege(c.oid, 'DELETE') "
                "OR has_table_privilege(c.oid, 'TRUNCATE'))"
            ).fetchone()
            creatable = connection.execute(
                "SELECT count(*) FROM pg_namespace n "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg\\_toast%' "
                "AND has_schema_privilege(current_user, n.oid, 'CREATE')"
            ).fetchone()
            database_create = connection.execute(
                "SELECT has_database_privilege(current_user, current_database(), 'CREATE')"
            ).fetchone()
            powerful = connection.execute(
                "SELECT r FROM unnest(%s::text[]) AS r "
                "WHERE pg_has_role(current_user, r, 'MEMBER')",
                (list(POWERFUL_ROLES),),
            ).fetchall()
            tables = connection.execute(
                "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND c.relkind = 'r'",
                (SCHEMA,),
            ).fetchone()
            read_only = connection.execute("SHOW transaction_read_only").fetchone()
        except psycopg.Error as error:
            raise SetupError(
                f"cannot check the role of MAKNA_ENGINE_URL ({type(error).__name__})"
            ) from None
        finally:
            connection.close()
        assert superuser is not None and writable is not None and creatable is not None
        assert tables is not None and read_only is not None and database_create is not None
        problem = None
        if superuser[0]:
            problem = "is a superuser"
        elif writable[0]:
            problem = f"can write to {writable[0]} table(s) of the database"
        elif creatable[0] or database_create[0]:
            problem = "can create objects in the database"
        elif powerful:
            names = ", ".join(sorted(row[0] for row in powerful))
            problem = f"is a member of {names}"
        elif read_only[0] != "on":
            problem = "does not run in a read-only transaction"
        elif not tables[0]:
            problem = f"sees no table in schema {SCHEMA} (is the sample data loaded?)"
        if problem is not None:
            raise SetupError(
                f"the engine role of MAKNA_ENGINE_URL {problem}; the agent comparison needs a "
                "read-only role (the lending_reader role of the development stack)"
            )

    def customer_columns(self, columns: Sequence[str]) -> dict[str, list[str]]:
        """The given columns of `core.customers` as text, one list each, in the same row order:
        what the scan is checked against. A missing value is the empty string."""
        query = psycopg.sql.SQL("SELECT {} FROM core.customers").format(
            psycopg.sql.SQL(", ").join(psycopg.sql.Identifier(c) for c in columns)
        )
        try:
            connection = self._connect()
            try:
                rows = connection.execute(query).fetchall()
            finally:
                connection.close()
        except psycopg.Error as error:
            raise SetupError(
                f"cannot read core.customers of MAKNA_ENGINE_URL ({type(error).__name__})"
            ) from None
        return {
            name: ["" if row[i] is None else str(row[i]) for row in rows]
            for i, name in enumerate(columns)
        }

    def run(self, sql: str) -> str:
        """The result text of one statement. Raises `HarnessError('sql_error')` only when the
        database cannot be reached."""
        if not isinstance(sql, str) or not sql.strip():
            return error_result("sql must be one non-empty SQL statement")
        try:
            connection = self._connect()
        except psycopg.Error:
            raise HarnessError("sql_error") from None
        try:
            database = str(connection.execute("SELECT current_database()").fetchone()[0])  # type: ignore[index]
            try:
                statement = runnable_sql(sql, database)
            except Exception:  # sqlglot errors, and a RecursionError from deep nesting
                statement = sql  # PostgreSQL then says what is wrong with it, as it would anyway
            # Two server-side (named) cursors. The first only describes the result: psycopg sends
            # `DECLARE ... CURSOR FOR <statement>` as one prepared statement, which the server
            # refuses to take with a second command, and only a query (SELECT, WITH, VALUES,
            # TABLE) can be declared. The second reads it as one JSON text for each row, cut on
            # the server to `result_limit` characters (`left(row_to_json(...))`), so that at most
            # `row_limit` + 1 rows of at most that size ever leave the server, whatever a value
            # holds. The columns are renamed c0, c1, ... so that duplicate or missing names do
            # not matter.
            probe = connection.cursor(name="agent_describe")
            probe.execute(statement)
            columns = [column.name for column in probe.description or ()]
            probe.close()
            body = statement.rstrip()
            while body.endswith(";"):
                body = body[:-1].rstrip()
            aliases = ", ".join(f"c{i}" for i in range(len(columns)))
            cursor = connection.cursor(name="agent_run_sql")
            cursor.execute(
                f"SELECT left(row_to_json(q)::text, {self._result_limit + 1}) "
                f"FROM (\n{body}\n) AS q({aliases})"
            )
            fetched, too_long = self._fetch(cursor)
        except psycopg.Error as error:
            if error.sqlstate is None:
                raise HarnessError("sql_error") from None
            message = (error.diag.message_primary or "").strip()
            return error_result(f"{type(error).__name__} (SQLSTATE {error.sqlstate}): {message}")
        finally:
            connection.close()  # rolls back; nothing was ever committed
        rows: list[list[Any]] = []
        truncated = len(fetched) > self._row_limit or too_long
        used = 0
        for text in fetched[: self._row_limit]:
            used += len(text)
            if len(text) > self._result_limit or used > self._result_limit:
                truncated = True  # a row that does not fit, or rows past the bound: not shown
                if len(text) > self._result_limit:
                    break
            rows.append(list(json.loads(text).values()))
            if used > self._result_limit:
                break
        return self._render(columns, rows, truncated)

    def _fetch(self, cursor: Any) -> tuple[list[str], bool]:
        """The row texts, read in small batches until there are `row_limit` + 1 of them or their
        text is longer than the result bound (then the rest could not be shown anyway). The
        second value is true when the read stopped for the size."""
        texts: list[str] = []
        size = 0
        while len(texts) <= self._row_limit:
            batch = cursor.fetchmany(min(FETCH_BATCH, self._row_limit + 1 - len(texts)))
            if not batch:
                break
            for (text,) in batch:
                texts.append(text)
                size += len(text)
            if size > self._result_limit:
                return texts, True
        return texts, False

    def _render(self, columns: list[str], rows: list[list[Any]], truncated: bool) -> str:
        shown = len(rows)
        while True:
            body: dict[str, Any] = {
                "columns": columns,
                "rows": rows[:shown],
                "row_count": shown,
                "truncated": truncated,
            }
            if truncated and shown:
                body["note"] = (
                    f"more rows than the {shown} shown; add LIMIT or aggregate to see the rest"
                )
            elif truncated:
                body["note"] = (
                    f"one row is longer than {self._result_limit} characters; select fewer "
                    "columns or shorten them (for example with left())"
                )
            text = _dumps(body)
            if len(text) <= self._result_limit or shown == 0:
                return bound_text(text, self._result_limit)
            shown = shown // 2 if shown > 1 else 0
            truncated = True

    def call(self, arguments: dict[str, Any]) -> str:
        return self.run(arguments.get("sql", ""))
