"""WP-22B: arm M reaches the four Makna tools over MCP (Streamable HTTP, a real server on a free
port), with the declarations of the server's own `list_tools` and the same `run_sql` as arm R."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import anyio
import pytest
from sqlalchemy import Engine, text

from evals.agent.mcp_arm import MaknaToolbox, McpSession, endpoint_from
from evals.agent.model import HarnessError, SetupError
from evals.agent.tools import RUN_SQL, SqlTool

from . import mcp_support as m
from .service_support import Users

TOOLS = ["makna_search", "makna_get_definition", "makna_list_related", "makna_compile_query"]


@pytest.fixture(scope="module")
def tokens(service_world: tuple[Engine, Users]) -> m.Tokens:
    return m.make_tokens(service_world[0])


@pytest.fixture(scope="module")
def server_url(service_world: tuple[Engine, Users]) -> Iterator[str]:
    with m.real_server(m.make_app(service_world[0])) as base:
        yield base


def open_session(url: str, token: str) -> McpSession:
    endpoint, bearer = endpoint_from({"MAKNA_URL": url, "MAKNA_EVAL_TOKEN": token})
    return McpSession(endpoint, bearer)


def test_the_four_tools_and_run_sql_are_the_tools_of_arm_m_and_come_from_the_server(
    server_url: str, tokens: m.Tokens, service_world: tuple[Engine, Users]
) -> None:
    engine, users = service_world
    with open_session(server_url, tokens.by_role["viewer"]) as session:
        box = MaknaToolbox(session, SqlTool("postgresql://unused.invalid/db"))
        assert [d.name for d in box.declarations] == [*TOOLS, "run_sql"]
        assert box.declarations[-1] is RUN_SQL
        assert box.instructions.startswith("Makna holds the approved business definitions")

        async def listed() -> Any:
            async with m.in_process_client(engine, users) as client:
                return await client.list_tools()

        served = anyio.run(listed)
    # the declarations are the server's own, word for word (they cannot drift)
    assert [(d.name, d.description, d.parameters) for d in box.declarations[:4]] == [
        (t.name, t.description, t.input_schema) for t in served.tools
    ]


def test_search_definition_and_compile_work_over_http_as_the_eval_user(
    server_url: str, tokens: m.Tokens
) -> None:
    with open_session(server_url, tokens.by_role["viewer"]) as session:
        found = json.loads(session.call("makna_search", {"query": "kredit macet per wilayah"}))
        assert "metric:npf_ratio" in [hit["id"] for hit in found["hits"]]
        definition = json.loads(session.call("makna_get_definition", {"id": "metric:npf_ratio"}))
        assert definition["status"] == "approved"
        compiled = json.loads(
            session.call(
                "makna_compile_query",
                {"metric": "npf_ratio", "dimensions": ["branch.region_name"], "grain": "quarter"},
            )
        )
        assert compiled["sql"].lstrip().upper().startswith(("WITH", "SELECT"))


def test_a_tool_error_is_a_result_the_model_reads_and_not_an_exception(
    server_url: str, tokens: m.Tokens
) -> None:
    with open_session(server_url, tokens.by_role["viewer"]) as session:
        text_result = session.call("makna_get_definition", {"id": "metric:does_not_exist"})
        assert text_result and "does_not_exist" in text_result  # the server's own actionable text
        refused = session.call("makna_search", {"query": ""})  # the call itself does not fit
        assert refused
        assert "error" in refused.lower() or "query" in refused.lower()
        unknown = MaknaToolbox(session, SqlTool("postgresql://unused.invalid/db")).call(
            "no_such_tool", {}
        )
        assert "no_such_tool" in unknown


def test_the_calls_are_made_by_the_eval_user_and_logged_as_its_token(
    server_url: str, tokens: m.Tokens, service_world: tuple[Engine, Users]
) -> None:
    engine, _ = service_world
    with open_session(server_url, tokens.by_role["viewer"]) as session:
        session.call("makna_search", {"query": "NPF"})
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT user_id, token_id, tool FROM tool_call_log ORDER BY id DESC LIMIT 1")
        ).one()
    assert row.tool == "search" and row.token_id == tokens.ids["viewer"]


def test_a_refused_token_and_an_unreachable_server_are_setup_errors_that_name_no_token(
    server_url: str, tokens: m.Tokens
) -> None:
    bad = "mk_" + "0" * 40
    with pytest.raises(SetupError) as error:
        with open_session(server_url, bad):
            pass
    assert "MAKNA_EVAL_TOKEN" in str(error.value) and bad not in str(error.value)
    with pytest.raises(SetupError, match="cannot use the Makna server"):
        with open_session(f"http://127.0.0.1:{m.free_port()}", tokens.by_role["viewer"]):
            pass


def test_a_server_that_goes_away_ends_the_run_with_the_class_mcp_error(
    service_world: tuple[Engine, Users], tokens: m.Tokens
) -> None:
    engine, _ = service_world
    with m.real_server(m.make_app(engine)) as base:
        session = open_session(base, tokens.by_role["viewer"]).__enter__()
        try:
            assert session.call("makna_search", {"query": "NPF"})
        except BaseException:
            session.close()
            raise
    # the server is down now
    try:
        with pytest.raises(HarnessError) as error:
            session.call("makna_search", {"query": "NPF"})
        assert error.value.kind == "mcp_error"
    finally:
        session.close()


def test_the_documented_commands_make_the_eval_user_and_a_token_that_works_as_a_viewer(
    service_world: tuple[Engine, Users],
    server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The two commands of docs/EVALS.md section 5.5 and `.github/workflows/agent-eval.yml`."""
    import io
    import re

    from makna.cli.main import main

    engine, _ = service_world
    monkeypatch.setenv("MAKNA_DATABASE_URL", engine.url.render_as_string(hide_password=False))
    monkeypatch.setattr("sys.stdin", io.StringIO("a-long-throwaway-password\n"))
    assert (
        main(
            [
                "user",
                "create",
                "--email",
                "agent-eval@eval.example",
                "--name",
                "Agent eval",
                "--role",
                "viewer",
                "--password-stdin",
            ]
        )
        == 0
    )
    assert (
        main(["token", "create", "--user", "agent-eval@eval.example", "--name", "agent-eval"]) == 0
    )
    created = capsys.readouterr().out
    token = re.search(r"^token: (\S+)$", created, re.MULTILINE)  # what the CI step cuts out
    assert token is not None
    with open_session(server_url, token.group(1)) as session:
        assert json.loads(session.call("makna_search", {"query": "NPF"}))["hits"]
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT u.role, t.name FROM api_token t JOIN app_user u ON u.id = t.user_id "
                "WHERE u.email = 'agent-eval@eval.example'"
            )
        ).one()
    assert (row.role, row.name) == ("viewer", "agent-eval")
