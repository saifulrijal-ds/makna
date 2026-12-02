"""WP-22B acceptance 4: the API key never reaches the runs file, the report, a log record or the
output (docs/EVALS.md section 5.5).

A recognisable fake key is planted. The whole harness runs against a Gemini adapter whose mock
transport fails in every way the real API does (429 with and without a delay, 500, 503, a network
error with the key in its text, a timeout, a body that echoes the key, a 401), and then every place
the harness writes is searched for the key: the runs file, `report.json`, `report.md`,
`conditions.json`, `limiter.json`, every log record, standard output and error, and the text of
every exception that escaped.
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from evals.agent import command
from evals.agent.conditions import make_conditions
from evals.agent.model import HARNESS_ERRORS, DailyCapReached, SetupError
from evals.agent.prompt import system_prompt
from evals.agent.record import read_runs
from evals.agent.report import report_from_runs_file
from evals.agent.runner import RUNS_FILE, Arm, run_all

from .agent_harness_support import (
    FAKE_KEY,
    FakeClock,
    block_real_network,
    fixture,
    mocked_gemini,
    small_limits,
)
from .agent_support import golden, small_scan


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    block_real_network(monkeypatch)


def echo(status: int, **extra: Any) -> httpx.Response:
    """An error response that repeats the key, as a careless server might."""
    body = {"error": {"code": status, "message": f"bad request, key {FAKE_KEY} seen", **extra}}
    return httpx.Response(status, json=body, headers={"x-echo": FAKE_KEY})


def handler_with_failures(
    every: int = 3, burst: tuple[int, int] = (40, 43)
) -> Callable[[httpx.Request], httpx.Response]:
    """A handler that fails one request in `every`, in turn in each way, and otherwise plays
    the model: a tool call first, the final reply after the tool result."""
    failures: list[Callable[[], httpx.Response | Exception]] = [
        lambda: echo(429, details=[{"@type": "x.RetryInfo", "retryDelay": "3s"}]),
        lambda: echo(500),
        lambda: httpx.ConnectError(f"cannot connect, key {FAKE_KEY}"),
        lambda: echo(429),
        lambda: httpx.ReadTimeout(f"timed out, key {FAKE_KEY}"),
        lambda: echo(503),
        lambda: httpx.Response(200, content=f"<html>{FAKE_KEY}</html>".encode()),
    ]
    state = {"count": 0, "failed": 0}

    def handle(request: httpx.Request) -> httpx.Response:
        state["count"] += 1
        if burst[0] <= state["count"] < burst[1]:  # a run that uses up its retries
            return echo(500)
        if state["count"] % every == 0:
            made = failures[state["failed"] % len(failures)]()
            state["failed"] += 1
            if isinstance(made, Exception):
                raise made
            return made
        body = request.content.decode()
        reply = "text_stop" if "functionResponse" in body else "recorded_function_call"
        data = fixture(reply)
        return httpx.Response(data["status"], json=data["body"])

    return handle


def arms() -> dict[str, Arm]:
    from .agent_harness_support import TableToolbox

    boxes = {a: TableToolbox({"makna_search": '{"hits": []}', "run_sql": "{}"}) for a in ("M", "R")}
    return {a: Arm(box, system_prompt(a)) for a, box in boxes.items()}


def everything_written(root: Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    )


def test_the_key_is_in_no_file_no_log_record_and_no_output_whatever_goes_wrong(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    logging.getLogger().setLevel(logging.DEBUG)
    clock = FakeClock()
    m = mocked_gemini(
        handler_with_failures(),
        limits=small_limits(retry_limit=2),
        clock=clock,
        state_path=tmp_path / "limiter.json",
    )
    conditions = make_conditions("gemini-3.5-flash", {"M": [], "R": []}, "", {})
    summary = run_all(tmp_path, golden(), m.model, arms(), conditions, quick=True, progress=print)
    assert summary.complete, "the run must go on through every failure"
    records = read_runs(tmp_path / RUNS_FILE)
    errors = {r.harness_error for r in records} - {""}
    assert errors and errors <= set(HARNESS_ERRORS)  # failures happened, and only as fixed classes
    report_from_runs_file(tmp_path / RUNS_FILE, golden(), small_scan())

    written = everything_written(tmp_path)
    assert FAKE_KEY not in written
    assert "report.json" in written or (tmp_path / "report.json").exists()
    assert FAKE_KEY not in caplog.text
    assert not [r for r in caplog.records if FAKE_KEY in r.getMessage() + str(r.args)]
    assert all(FAKE_KEY not in str(r.exc_info) for r in caplog.records)
    out = capsys.readouterr()
    assert FAKE_KEY not in out.out and FAKE_KEY not in out.err
    # the key did go out, in the header only
    assert {r.headers["x-goog-api-key"] for r in m.requests} == {FAKE_KEY}
    assert not [r for r in m.requests if FAKE_KEY in str(r.url) or FAKE_KEY in r.content.decode()]


def test_what_the_harness_stores_for_a_failed_run_is_the_class_alone(tmp_path: Path) -> None:
    clock = FakeClock()
    m = mocked_gemini([echo(500)], limits=small_limits(retry_limit=1), clock=clock)
    conditions = make_conditions("gemini-3.5-flash", {"M": [], "R": []}, "", {})
    summary = run_all(tmp_path, golden(), m.model, arms(), conditions, quick=True)
    assert summary.harness_errors == 40
    for record in read_runs(tmp_path / RUNS_FILE):
        assert record.harness_error == "provider_error" and record.reply == ""
        assert record.tool_calls == []
    assert "bad request" not in everything_written(tmp_path)


@pytest.mark.parametrize("answer", ["key_rejected", None])
def test_a_refused_key_stops_the_command_with_a_message_that_has_no_key(
    tmp_path: Path, answer: str | None
) -> None:
    response = (
        echo(401)
        if answer is None
        else echo(
            400,
            details=[
                {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}
            ],
        )
    )
    m = mocked_gemini([response])
    conditions = make_conditions("gemini-3.5-flash", {"M": [], "R": []}, "", {})
    with pytest.raises(SetupError) as error:
        run_all(tmp_path, golden(), m.model, arms(), conditions, quick=True)
    assert FAKE_KEY not in str(error.value) and FAKE_KEY not in repr(error.value)
    assert not (tmp_path / RUNS_FILE).exists() or FAKE_KEY not in everything_written(tmp_path)


def test_the_daily_cap_message_and_the_state_files_have_no_key(tmp_path: Path) -> None:
    clock = FakeClock()
    m = mocked_gemini(
        handler_with_failures(every=1000),
        limits=small_limits(requests_per_day=9),
        clock=clock,
        state_path=tmp_path / "limiter.json",
    )
    conditions = make_conditions("gemini-3.5-flash", {"M": [], "R": []}, "", {})
    summary = run_all(tmp_path, golden(), m.model, arms(), conditions, quick=True)
    assert isinstance(summary.stopped, DailyCapReached) and summary.executed > 0
    assert FAKE_KEY not in everything_written(tmp_path)


def args(tmp_path: Path, **changes: Any) -> argparse.Namespace:
    values: dict[str, Any] = {
        "run_name": "t",
        "quick": True,
        "model": "gemini",
        "config": None,
        "reports_dir": str(tmp_path),
        "seed": None,
        "scale": 1.0,
        "bootstrap_seed": 20261111,
    }
    values.update(changes)
    return argparse.Namespace(**values)


def test_without_the_key_the_command_exits_2_naming_the_variable_and_nothing_else(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = command.agent_command(
        args(tmp_path),
        environ={"MAKNA_ENGINE_URL": "postgresql://u:pw-secret@h/db", "MAKNA_EVAL_TOKEN": "t"},
    )
    out = capsys.readouterr()
    assert code == 2 and out.out == ""
    assert out.err.strip() == "makna-eval: cannot run: GEMINI_API_KEY is not set"
    assert not (tmp_path / "t").exists()  # nothing was started


def test_a_missing_engine_setting_names_the_variable_and_repeats_no_other_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = {"GEMINI_API_KEY": FAKE_KEY, "MAKNA_URL": "http://localhost:1", "MAKNA_EVAL_TOKEN": "tok"}
    code = command.agent_command(args(tmp_path), environ=env)
    out = capsys.readouterr()
    assert code == 2 and "MAKNA_ENGINE_URL is not set" in out.err
    assert not (tmp_path / "t").exists()
    assert FAKE_KEY not in out.err + out.out and "tok" not in out.err.replace("token", "")


def test_a_bad_run_name_is_refused_before_anything_else(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("../x", "a/b", ".."):
        assert command.agent_command(args(tmp_path, run_name=name), environ={}) == 2
    assert "--run-name must be" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []
