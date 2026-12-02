"""WP-22B: `run_sql`, the one place the agent comparison runs SQL (evals/agent/tools.py).

Nothing may be written, only one statement runs, a statement times out, rows and text are bounded,
a database error is a result and not an exception, and the command refuses a role that can write.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from psycopg import sql
from sqlalchemy.engine import URL

from evals.agent.model import HarnessError, SetupError
from evals.agent.tools import (
    CLIPPED,
    ERROR_LIMIT,
    SQL_ROW_LIMIT,
    SQL_TIMEOUT_SECONDS,
    SqlTool,
)

from .eval_agent_support import EngineWorld, engine_world, row_counts


@pytest.fixture(scope="module")
def world(test_database_url: URL) -> Iterator[EngineWorld]:
    with engine_world(test_database_url) as made:
        yield made


@pytest.fixture
def tool(world: EngineWorld) -> SqlTool:
    return SqlTool(world.reader_url)


def result(text: str) -> dict[str, Any]:
    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    return parsed


def test_a_select_returns_columns_rows_and_a_count(tool: SqlTool) -> None:
    body = result(tool.run("SELECT branch_id, branch_name FROM core.branches ORDER BY 1 LIMIT 3"))
    assert body["columns"] == ["branch_id", "branch_name"]
    assert [r[0] for r in body["rows"]] == [1, 2, 3]
    assert (body["row_count"], body["truncated"]) == (3, False)


def test_values_are_json_text_numbers_dates_and_nulls(tool: SqlTool) -> None:
    body = result(
        tool.run(
            "SELECT 1.50::numeric AS n, DATE '2026-06-30' AS d, NULL AS x, true AS b, 'é' AS t"
        )
    )
    assert body["rows"] == [[1.5, "2026-06-30", None, True, "é"]]


def test_the_sql_of_the_compiler_with_the_database_name_in_front_runs_on_a_copy(
    tool: SqlTool, world: EngineWorld
) -> None:
    assert world.database != "lending"
    body = result(tool.run("SELECT count(*) AS n FROM lending.core.branches"))
    assert body["rows"] == [[40]]


def test_an_insert_a_create_and_a_drop_are_refused_and_nothing_is_written(
    tool: SqlTool, world: EngineWorld
) -> None:
    before = row_counts(world.admin_url)
    for statement in (
        "INSERT INTO core.branches (branch_id) VALUES (99999)",
        "UPDATE core.branches SET branch_name = 'x'",
        "DELETE FROM core.branches",
        "TRUNCATE core.branches",
        "CREATE TABLE core.evil (x int)",
        "CREATE TEMP TABLE evil (x int)",
        "DROP TABLE core.branches",
        "ALTER TABLE core.branches ADD COLUMN x int",
        "CREATE SCHEMA evil",
    ):
        body = result(tool.run(statement))
        assert "error" in body and "rows" not in body, statement
    assert row_counts(world.admin_url) == before
    with psycopg.connect(world.admin_url) as connection:
        tables = connection.execute(
            "SELECT count(*) FROM pg_tables WHERE tablename = 'evil'"
        ).fetchone()
    assert tables == (0,)


def test_the_refusal_of_a_write_comes_from_the_read_only_transaction_even_for_a_role_that_may_write(
    world: EngineWorld,
) -> None:
    """The role's privileges are not the only protection: a role that may write still cannot."""
    with psycopg.connect(world.admin_url, autocommit=True) as connection:
        connection.execute(
            sql.SQL("GRANT INSERT, UPDATE, DELETE ON core.branches TO {}").format(
                sql.Identifier(world.role)
            )
        )
    try:
        before = row_counts(world.admin_url)
        tool = SqlTool(world.reader_url)
        assert "error" in result(tool.run("DELETE FROM core.branches"))
        # a data-modifying query inside a SELECT is refused too
        body = result(tool.run("WITH d AS (DELETE FROM core.branches RETURNING *) SELECT * FROM d"))
        assert "error" in body and "rows" not in body
        assert row_counts(world.admin_url) == before
    finally:
        with psycopg.connect(world.admin_url, autocommit=True) as connection:
            connection.execute(
                sql.SQL("REVOKE INSERT, UPDATE, DELETE ON core.branches FROM {}").format(
                    sql.Identifier(world.role)
                )
            )


def test_two_statements_are_refused_and_neither_runs(tool: SqlTool, world: EngineWorld) -> None:
    before = row_counts(world.admin_url)
    for statement in (
        "SELECT 1; SELECT 2",
        "SELECT 1; DELETE FROM core.branches",
        "COMMIT; DELETE FROM core.branches",
        "SELECT 1; COMMIT; DELETE FROM core.branches; SELECT 2",
    ):
        body = result(tool.run(statement))
        assert "error" in body and "rows" not in body, statement
    assert row_counts(world.admin_url) == before


def test_commands_that_try_to_leave_the_read_only_transaction_do_nothing(
    tool: SqlTool, world: EngineWorld
) -> None:
    before = row_counts(world.admin_url)
    for statement in (
        "COMMIT",
        "ROLLBACK",
        "BEGIN",
        "SET TRANSACTION READ WRITE",
        "SET default_transaction_read_only = off",
        "SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE",
        "RESET ALL",
    ):
        tool.run(statement)
    # a fresh call is read-only again, whatever the earlier ones did
    assert "error" in result(tool.run("DELETE FROM core.branches"))
    assert row_counts(world.admin_url) == before


def test_a_long_running_statement_times_out_and_the_error_is_a_result(world: EngineWorld) -> None:
    quick = SqlTool(world.reader_url, timeout_seconds=1)
    started = time.monotonic()
    body = result(quick.run("SELECT pg_sleep(30)"))
    assert time.monotonic() - started < 10
    assert "QueryCanceled" in body["error"] and "timeout" in body["error"]
    assert SQL_TIMEOUT_SECONDS == 15  # the default the prompt and the tool text name


def test_at_most_1000_rows_are_returned_and_the_result_says_it_was_cut(tool: SqlTool) -> None:
    body = result(tool.run("SELECT g FROM generate_series(1, 5000) AS g"))
    assert body["row_count"] == SQL_ROW_LIMIT == len(body["rows"]) and body["truncated"] is True
    assert "more rows" in body["note"]
    exact = result(tool.run("SELECT g FROM generate_series(1, 1000) AS g"))
    assert exact["truncated"] is False and exact["row_count"] == 1000


def test_a_table_bigger_than_the_limit_returns_1000_rows_and_says_truncated(
    tool: SqlTool, world: EngineWorld
) -> None:
    assert row_counts(world.admin_url)["installment_schedules"] > SQL_ROW_LIMIT
    body = result(tool.run("SELECT 1 AS one FROM core.installment_schedules"))
    assert (body["row_count"], body["truncated"]) == (1000, True) and len(body["rows"]) == 1000


def test_only_a_query_is_taken_because_the_rows_are_read_through_a_server_side_cursor(
    tool: SqlTool,
) -> None:
    for statement in ("SHOW server_version", "SET work_mem = '1MB'", "VACUUM core.branches"):
        body = result(tool.run(statement))
        assert body["error"].startswith("SyntaxError"), statement
    for query in (
        "VALUES (1), (2)",
        "TABLE core.branches",
        "WITH t AS (SELECT 1 AS a) SELECT a FROM t",
    ):
        assert "rows" in result(tool.run(query)), query


def test_the_text_of_a_result_is_bounded_and_says_how_many_rows_were_left_out(
    world: EngineWorld,
) -> None:
    small = SqlTool(world.reader_url, result_limit=2000)
    text = small.run("SELECT repeat('x', 100) AS t FROM generate_series(1, 500)")
    assert len(text) <= 2000
    body = result(text)
    assert body["truncated"] is True and 0 < body["row_count"] < 500
    assert len(body["rows"]) == body["row_count"]
    huge = result(small.run("SELECT repeat('x', 100000) AS t"))
    assert huge["rows"] == [] and huge["truncated"] is True
    assert "one row is longer than 2000 characters" in huge["note"]
    wide = small.run("SELECT " + ", ".join(f"1 AS a_long_column_name_{i}" for i in range(150)))
    assert CLIPPED.format(limit=2000) in wide and len(wide) <= 2000 + len(
        CLIPPED.format(limit=2000)
    )


def test_a_database_error_is_a_short_result_with_the_class_the_state_and_the_message(
    tool: SqlTool,
) -> None:
    body = result(tool.run("SELECT * FROM core.no_such_table"))
    assert body["error"].startswith("UndefinedTable (SQLSTATE 42P01): ")
    assert "no_such_table" in body["error"] and len(body["error"]) <= ERROR_LIMIT
    # the engine's own message is longer than the bound (a failed cast quotes its value)
    statement = "SELECT CAST('" + "x" * 1200 + "' AS integer)"
    with psycopg.connect(tool._url) as connection:
        with pytest.raises(psycopg.Error) as raised:
            connection.execute(statement)
    assert len(raised.value.diag.message_primary or "") > ERROR_LIMIT
    long = result(tool.run(statement))
    assert long["error"].startswith("InvalidTextRepresentation (SQLSTATE 22P02): ")
    assert len(long["error"]) == ERROR_LIMIT
    syntax = result(tool.run("SELEC 1"))
    assert syntax["error"].startswith("SyntaxError (SQLSTATE 42601)")


@pytest.mark.parametrize("statement", ["", "   ", None, 5])
def test_a_missing_or_empty_statement_is_an_error_result(tool: SqlTool, statement: Any) -> None:
    assert "error" in result(tool.call({"sql": statement}))
    assert "error" in result(tool.call({}))


def test_a_database_that_cannot_be_reached_ends_the_run_as_a_fixed_class(
    world: EngineWorld,
) -> None:
    gone = SqlTool(world.reader_url.replace(world.database, "makna_test_no_such_database"))
    with pytest.raises(HarnessError) as error:
        gone.run("SELECT 1")
    assert error.value.kind == "sql_error" and world.reader_url not in repr(error.value)


# --- the command refuses a role that can write ---


def test_the_read_only_role_passes_the_check(world: EngineWorld) -> None:
    SqlTool(world.reader_url).check_engine_role()


def test_a_superuser_is_refused_naming_the_variable_and_no_url(world: EngineWorld) -> None:
    with pytest.raises(SetupError, match="MAKNA_ENGINE_URL is a superuser") as error:
        SqlTool(world.admin_url).check_engine_role()
    assert world.admin_url not in str(error.value)


def test_a_role_with_a_write_privilege_or_the_right_to_create_is_refused(
    world: EngineWorld,
) -> None:
    role = sql.Identifier(world.role)
    with psycopg.connect(world.admin_url, autocommit=True) as connection:
        connection.execute(sql.SQL("GRANT INSERT ON core.products TO {}").format(role))
        try:
            with pytest.raises(SetupError, match="can write to 1 table"):
                SqlTool(world.reader_url).check_engine_role()
        finally:
            connection.execute(sql.SQL("REVOKE INSERT ON core.products FROM {}").format(role))
        connection.execute(sql.SQL("GRANT CREATE ON SCHEMA core TO {}").format(role))
        try:
            with pytest.raises(SetupError, match="can create objects"):
                SqlTool(world.reader_url).check_engine_role()
        finally:
            connection.execute(sql.SQL("REVOKE CREATE ON SCHEMA core FROM {}").format(role))
    SqlTool(world.reader_url).check_engine_role()


def test_a_database_without_the_sample_tables_or_one_that_cannot_be_reached_is_refused(
    world: EngineWorld, test_database_url: URL
) -> None:
    empty_url = world.reader_url.replace(world.database, "postgres")
    with pytest.raises(SetupError):
        SqlTool(empty_url).check_engine_role()
    gone = world.reader_url.replace(world.database, "makna_test_no_such_database")
    with pytest.raises(SetupError, match="cannot connect to the engine database"):
        SqlTool(gone).check_engine_role()
