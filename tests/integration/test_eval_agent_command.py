"""WP-22B acceptance 1 and 2 at the level of the command: `python -m evals agent` against a real
Makna server (arm M over MCP), a read-only copy of the sample database (`run_sql`), and the
scripted fake model, with no network; and the same command with the Gemini adapter on a mock
transport for the rate limit, the daily cap, and the key.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from sqlalchemy import Engine, text
from sqlalchemy.engine import URL

from evals import cli
from evals.agent import command
from evals.agent.record import read_runs
from evals.agent.runner import RUNS_FILE

from . import mcp_support as m
from .eval_agent_support import SCALE, EngineWorld, engine_world
from .service_support import Users

# the helpers of the unit tier: the mock transport and the fixtures of the Gemini adapter
from tests.unit.agent_harness_support import FAKE_KEY, block_real_network, fixture  # isort: skip


@pytest.fixture(scope="module")
def tokens(service_world: tuple[Engine, Users]) -> m.Tokens:
    return m.make_tokens(service_world[0])


@pytest.fixture(scope="module")
def server_url(service_world: tuple[Engine, Users]) -> Iterator[str]:
    with m.real_server(m.make_app(service_world[0])) as base:
        yield base


@pytest.fixture(scope="module")
def world(test_database_url: URL) -> Iterator[EngineWorld]:
    with engine_world(test_database_url) as made:
        yield made


@pytest.fixture
def env(
    monkeypatch: pytest.MonkeyPatch, server_url: str, tokens: m.Tokens, world: EngineWorld
) -> dict[str, str]:
    """The settings of a real run, in the process environment (the command reads nothing else)."""
    settings = {
        "MAKNA_URL": server_url,
        "MAKNA_EVAL_TOKEN": tokens.by_role["viewer"],
        "MAKNA_ENGINE_URL": world.reader_url,
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    return settings


def quick_args(reports: Path, *extra: str, name: str = "t") -> list[str]:
    return [
        "agent",
        "--quick",
        "--run-name",
        name,
        "--reports-dir",
        str(reports),
        "--scale",
        str(SCALE),
        *extra,
    ]


# --- acceptance 1: the fake model, no network, both arms over G01 to G20 ---


def test_a_quick_run_with_the_scripted_model_runs_both_arms_and_writes_the_runs_file_and_report(
    tmp_path: Path,
    env: dict[str, str],
    capsys: pytest.CaptureFixture[str],
    service_world: tuple[Engine, Users],
    tokens: m.Tokens,
) -> None:
    engine, _ = service_world
    with engine.connect() as connection:
        calls_before = connection.execute(text("SELECT count(*) FROM tool_call_log")).scalar_one()
    assert cli.main(quick_args(tmp_path, "--model", "fake")) == 0
    out = capsys.readouterr().out
    assert "mode: quick; gate: not stated" in out and "harness errors: 0" in out

    run_dir = tmp_path / "t"
    records = read_runs(run_dir / RUNS_FILE)
    assert len(records) == 40
    assert {(r.question, r.arm, r.run) for r in records} == {
        (f"G{n:02d}", arm, 0) for n in range(1, 21) for arm in ("M", "R")
    }
    assert {r.harness_error for r in records} == {""}
    by_arm = {a: [r for r in records if r.arm == a] for a in ("M", "R")}
    # arm M: the real Makna server answered the search over MCP, and run_sql ran on the sample data
    first_m = by_arm["M"][0]
    assert [c.name for c in first_m.tool_calls] == ["makna_search", "run_sql"]
    assert "hits" in json.loads(first_m.tool_calls[0].result)
    assert json.loads(first_m.tool_calls[1].result)["rows"] == [[1]]
    # arm R: the catalog's descriptions and the same run_sql
    first_r = by_arm["R"][0]
    assert [c.name for c in first_r.tool_calls] == ["list_tables", "describe_table", "run_sql"]
    assert "LOS extract" in first_r.tool_calls[0].result
    assert json.loads(first_r.tool_calls[1].result)["table"] == "core.branches"
    # the report of WP-22, next to the runs file, labelled quick with no gate
    report = json.loads((run_dir / "report.json").read_text())
    assert report["mode"] == "quick" and report["gate"]["stated"] is False
    assert (run_dir / "report.md").read_text().startswith("# Agent comparison (quick)")
    assert json.loads((run_dir / "conditions.json").read_text())["model_id"] == "scripted-fake-1"
    # the calls reached the server as the eval token: they are in the tool-call log
    with engine.connect() as connection:
        calls = connection.execute(
            text("SELECT count(*) FROM tool_call_log WHERE token_id = :t"),
            {"t": tokens.ids["viewer"]},
        ).scalar_one()
    assert calls >= 20 and calls >= calls_before


def test_a_run_cut_off_in_the_middle_is_resumed_by_the_same_command(
    tmp_path: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    args = quick_args(tmp_path, "--model", "fake", name="r")
    assert cli.main(args) == 0
    path = tmp_path / "r" / RUNS_FILE
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:12]) + lines[12][:100])  # 12 runs and a cut-off line
    capsys.readouterr()
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "28 runs made now, 12 were finished before" in out
    assert path.read_bytes().splitlines() == b"".join(lines).splitlines()
    keys = [r.key for r in read_runs(path)]
    assert len(keys) == len(set(keys)) == 40


def test_a_clearance_that_fits_no_hit_makes_the_command_exit_2_and_names_no_value(
    tmp_path: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    args = quick_args(tmp_path, "--model", "fake", name="c")
    assert cli.main(args) == 0
    (tmp_path / "c" / "clearances.toml").write_text(
        '[[clearance]]\nquestion = "G01"\narm = "M"\nrun = 0\nwhere = "reply"\n'
        'column = "national_id"\ntoken = "123456"\ndigest = "0123456789abcdef"\n'
        'reason = "r"\ncleared_by = "p"\n'
    )
    capsys.readouterr()
    # every run is there, so the command only builds the report, which refuses the entry
    assert cli.main(args) == 2
    err = capsys.readouterr().err
    assert "clearance 1: matches no hit" in err and "123456" not in err


# --- the real adapter on a mock transport: limits, the daily cap, the key, the conditions ---


def config_file(tmp_path: Path, *, model: str = "gemini-3.5-flash", per_day: int = 100_000) -> Path:
    path = tmp_path / f"agent-{model}-{per_day}.toml"
    path.write_text(
        f'[model]\nid = "{model}"\n[limits]\nrequests_per_minute = 100000\n'
        f"tokens_per_minute = 1000000000\nrequests_per_day = {per_day}\nretry_limit = 2\n"
        "backoff_seconds = 0.01\nmax_backoff_seconds = 0.01\n"
    )
    return path


class Provider:
    """A mock of the API: a function call the first time, a final reply after the tool result,
    and a 429 with a delay of 0 seconds now and then. It counts what it is asked."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if len(self.requests) % 7 == 0:
            body = fixture("rate_limited_with_delay")["body"]
            body["error"]["details"][1]["retryDelay"] = "0s"
            body["error"]["message"] = f"quota, key {FAKE_KEY}"
            return httpx.Response(429, json=body)
        name = (
            "text_stop"
            if "functionResponse" in request.content.decode()
            else ("recorded_function_call")
        )
        data = fixture(name)
        return httpx.Response(data["status"], json=data["body"])


def gemini_args(tmp_path: Path, config: Path, name: str = "g") -> list[str]:
    return quick_args(tmp_path, "--config", str(config), "--model", "gemini", name=name)


def run_gemini(args: list[str], provider: Provider) -> int:
    namespace = cli.build_parser().parse_args(args)
    return command.agent_command(namespace, transport=httpx.MockTransport(provider))


def test_the_gemini_adapter_runs_the_quick_run_and_the_key_is_nowhere(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    block_real_network(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    caplog.set_level(logging.DEBUG)
    provider = Provider()
    assert run_gemini(gemini_args(tmp_path, config_file(tmp_path)), provider) == 0
    out = capsys.readouterr()
    assert "model gemini-3.5-flash" in out.out
    assert {r.headers["x-goog-api-key"] for r in provider.requests} == {FAKE_KEY}
    assert len(provider.requests) >= 80  # two or more model calls for each of the 40 runs
    written = "\n".join(
        p.read_text(errors="replace") for p in sorted((tmp_path / "g").rglob("*")) if p.is_file()
    )
    for place in (written, out.out, out.err, caplog.text):
        assert FAKE_KEY not in place
    records = read_runs(tmp_path / "g" / RUNS_FILE)
    assert {r.model_id for r in records} == {"gemini-3.5-flash"} and len(records) == 40
    state = json.loads((tmp_path / "g" / "limiter.json").read_text())
    assert len(state["requests"]) == len(provider.requests)  # every request counted, retries too


def test_reaching_the_daily_cap_stops_cleanly_and_the_command_resumes_across_restarts(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    block_real_network(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    capped = config_file(tmp_path, per_day=25)
    provider = Provider()
    assert run_gemini(gemini_args(tmp_path, capped, "d"), provider) == command.EXIT_CAP
    err = capsys.readouterr().err
    assert "the daily request cap of 25 requests is used up" in err
    assert "Resume after" in err and "uv run python -m evals agent --run-name d --quick" in err
    assert FAKE_KEY not in err
    path = tmp_path / "d" / RUNS_FILE
    done = len(read_runs(path))
    assert 0 < done < 40 and len(provider.requests) == 25
    before = path.read_bytes()
    # a restart the same day: the counter is on disk, so the cap still holds and nothing is asked
    again = Provider()
    assert run_gemini(gemini_args(tmp_path, capped, "d"), again) == command.EXIT_CAP
    assert again.requests == [] and path.read_bytes() == before
    capsys.readouterr()
    # with a higher cap (or tomorrow) the same run name resumes, each key once
    rest = Provider()
    resumed = config_file(tmp_path, per_day=100_000)
    assert run_gemini(gemini_args(tmp_path, resumed, "d"), rest) == 0
    assert path.read_bytes().startswith(before)
    keys = [r.key for r in read_runs(path)]
    assert len(keys) == len(set(keys)) == 40
    assert f"{40 - done} runs made now, {done} were finished before" in capsys.readouterr().out


def test_another_model_id_under_the_same_run_name_is_refused_before_any_model_call(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    block_real_network(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    first = Provider()
    assert run_gemini(gemini_args(tmp_path, config_file(tmp_path, per_day=25), "c"), first) == 3
    capsys.readouterr()
    other = Provider()
    code = run_gemini(
        gemini_args(tmp_path, config_file(tmp_path, model="gemini-3.6-flash"), "c"), other
    )
    err = capsys.readouterr().err
    assert code == 2 and "the model id" in err and "use a new --run-name" in err
    assert other.requests == []


def test_an_unknown_model_is_a_setup_error_naming_the_model_id_and_no_run_is_recorded(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    block_real_network(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)

    def gone(request: httpx.Request) -> httpx.Response:
        data = fixture("model_not_found")
        return httpx.Response(data["status"], json=data["body"])

    namespace = cli.build_parser().parse_args(
        gemini_args(tmp_path, config_file(tmp_path, model="gemini-2.5-flash"), "n")
    )
    assert command.agent_command(namespace, transport=httpx.MockTransport(gone)) == 2
    err = capsys.readouterr().err
    assert "gemini-2.5-flash" in err and FAKE_KEY not in err
    assert not (tmp_path / "n" / RUNS_FILE).exists()


# --- refusals before anything runs ---


def test_an_engine_role_that_can_write_is_refused_before_the_first_model_call(
    tmp_path: Path,
    env: dict[str, str],
    world: EngineWorld,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MAKNA_ENGINE_URL", world.admin_url)
    assert cli.main(quick_args(tmp_path, "--model", "fake")) == 2
    err = capsys.readouterr().err
    assert "MAKNA_ENGINE_URL is a superuser" in err and world.admin_url not in err
    assert not (tmp_path / "t").exists()


@pytest.mark.parametrize(
    ("variable", "message"),
    [
        ("MAKNA_ENGINE_URL", "MAKNA_ENGINE_URL is not set"),
        ("MAKNA_URL", "MAKNA_URL not set"),
        ("MAKNA_EVAL_TOKEN", "MAKNA_EVAL_TOKEN not set"),
    ],
)
def test_a_missing_setting_exits_2_and_names_the_variable(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    variable: str,
    message: str,
) -> None:
    monkeypatch.delenv(variable)
    assert cli.main(quick_args(tmp_path, "--model", "fake")) == 2
    err = capsys.readouterr().err
    assert message in err and not any(v in err for v in env.values())


def test_a_server_that_refuses_the_token_is_a_setup_error_that_does_not_print_the_token(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MAKNA_EVAL_TOKEN", "mkn_" + "x" * 43)
    assert cli.main(quick_args(tmp_path, "--model", "fake")) == 2
    err = capsys.readouterr().err
    assert "cannot use the Makna server" in err and "x" * 43 not in err
    assert not (tmp_path / "t" / RUNS_FILE).exists()


# --- the scan must match the loaded data (WP-22B safety review I1) ---


def test_a_scan_for_other_customers_is_refused_before_anything_runs_and_names_the_options(
    tmp_path: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    # the scratch database holds the customers of scale 0.05; the default scale is 1.0
    assert (
        cli.main(
            ["agent", "--quick", "--run-name", "w", "--reports-dir", str(tmp_path)]
            + ["--model", "fake"]
        )
        == 2
    )
    err = capsys.readouterr().err
    assert "--seed and --scale" in err and "personal columns" in err
    assert not (tmp_path / "w").exists()  # no run, no manifest, nothing was started
    assert cli.main(quick_args(tmp_path, "--model", "fake", "--seed", "1", name="w")) == 2
    assert not (tmp_path / "w").exists()


@pytest.mark.parametrize(
    "column",
    ["full_name", "national_id", "phone_number", "email", "birth_date"],
)
def test_a_change_of_any_one_personal_column_of_the_database_is_refused(
    tmp_path: Path,
    env: dict[str, str],
    world: EngineWorld,
    capsys: pytest.CaptureFixture[str],
    column: str,
) -> None:
    """The data check covers all five personal columns, not the identity number only: the
    scan of other names, e-mail addresses, phone numbers or birth dates finds nothing."""
    import psycopg

    assert cli.main(quick_args(tmp_path, "--model", "fake", name="before")) == 0  # as loaded
    changed = "birth_date + 1" if column == "birth_date" else f"{column} || 'x'"
    with psycopg.connect(world.admin_url, autocommit=True) as connection:
        key = connection.execute("SELECT min(customer_id) FROM core.customers").fetchone()
        assert key is not None
        original = connection.execute(
            f"SELECT {column} FROM core.customers WHERE customer_id = %s",  # noqa: S608
            key,
        ).fetchone()
        assert original is not None
        connection.execute(
            f"UPDATE core.customers SET {column} = {changed} WHERE customer_id = %s",  # noqa: S608
            key,
        )
    try:
        capsys.readouterr()
        assert cli.main(quick_args(tmp_path, "--model", "fake", name="after")) == 2
        err = capsys.readouterr().err
        assert "--seed and --scale" in err and "personal columns" in err
        assert not (tmp_path / "after").exists()  # nothing was started
    finally:
        with psycopg.connect(world.admin_url, autocommit=True) as connection:
            connection.execute(
                f"UPDATE core.customers SET {column} = %s WHERE customer_id = %s",  # noqa: S608
                (original[0], key[0]),
            )


def test_the_run_records_the_data_the_scan_was_built_from_and_the_report_says_so(
    tmp_path: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(quick_args(tmp_path, "--model", "fake", name="d")) == 0
    run_dir = tmp_path / "d"
    data = json.loads((run_dir / "conditions.json").read_text())["data"]
    assert (data["seed"], data["scale"], data["customers"]) == (20261111, SCALE, 300)
    assert len(data["digest"]) == 32
    report = json.loads((run_dir / "report.json").read_text())
    assert report["data"] == {**data, "source": "conditions.json", "checked": True}
    assert data["digest"] in (run_dir / "report.md").read_text()
    # the same runs under another scale: the report refuses, and so does a restart of the command
    capsys.readouterr()
    assert cli.main(["agent-report", str(run_dir / "runs.jsonl"), "--scale", "1.0"]) == 2
    assert "differs from the sample data" in capsys.readouterr().err
    assert cli.main(quick_args(tmp_path, "--model", "fake", "--scale", "1.0", name="d")) == 2


def test_a_transport_that_raises_with_the_key_in_its_text_ends_the_command_with_the_class_only(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    block_real_network(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    caplog.set_level(logging.DEBUG)

    def broken(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"cannot send with key {FAKE_KEY}")

    namespace = cli.build_parser().parse_args(gemini_args(tmp_path, config_file(tmp_path), "k"))
    assert command.agent_command(namespace, transport=httpx.MockTransport(broken)) == 2
    out = capsys.readouterr()
    assert "unexpected RuntimeError" in out.err
    written = "\n".join(
        p.read_text(errors="replace") for p in (tmp_path / "k").rglob("*") if p.is_file()
    )
    for place in (out.out, out.err, caplog.text, written):
        assert FAKE_KEY not in place


def test_the_command_prints_the_counts_of_harness_errors_and_of_runs_past_the_tool_limit(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from evals.agent.fake import ScriptedModel
    from evals.agent.model import HarnessError, ModelRequest, ModelTurn, ToolRequest

    class Mixed(ScriptedModel):
        def generate(self, request: ModelRequest) -> ModelTurn:
            if request.label == "G02/M/0":
                raise HarnessError("provider_error")
            if request.label in ("G03/M/0", "G03/R/0", "G04/R/0"):
                return ModelTurn(
                    "", (ToolRequest("run_sql", {"sql": "SELECT 1"}),), 1, 1, "tool_calls"
                )
            return super().generate(request)

    monkeypatch.setattr(command, "ScriptedModel", Mixed)
    assert cli.main(quick_args(tmp_path, "--model", "fake", name="m")) == 0
    out = capsys.readouterr().out
    assert "harness errors: 1; runs past the tool limit: 3" in out
    assert "(provider_error: 1)" in out and "tool_limit" not in out.split("harness error (")[1]
    assert "0 hits cleared by clearances.toml" in out
    report = json.loads((tmp_path / "m" / "report.json").read_text())
    assert report["harness_errors"] == {"M": 1, "R": 0}
    assert report["tool_limit_runs"] == {"M": 1, "R": 2}
