"""WP-22B safety review M5, M10 (a to d) and the re-review R1: runs dropped at a stop are scanned,
the logs hold no text, the server must list the four tools, a flagged gate is not a pass."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any

import pytest

from evals.agent import command
from evals.agent.clearances import Clearances, parse_clearances, text_digest
from evals.agent.fake import Call, ScriptedModel
from evals.agent.mcp_arm import EXPECTED_TOOLS, check_tools
from evals.agent.model import (
    DailyCapReached,
    HarnessError,
    ModelRequest,
    ModelTurn,
    SetupError,
    ToolDecl,
)
from evals.agent.record import DISCARDED_FILE, read_runs
from evals.agent.report import build_report, read_discarded, render_markdown, report_from_runs_file
from evals.agent.runner import RUNS_FILE, Arm, run_all

from .agent_harness_support import TableToolbox
from .agent_support import golden, make_record, small_scan
from .test_eval_agent_clearances import (  # noqa: F401  (the autouse fixture too)
    NOW,
    TOKEN,
    _three_runs_for_every_question,
    clearance_text,
    five,
    full_runs,
)
from .test_eval_agent_report import hand_written_runs
from .test_eval_agent_runner import arms, cond

PHONE = "0899000000001"
LEAKY = f'{{"rows": [["{PHONE}"]]}}'


class StopAfterTool(ScriptedModel):
    """Calls a tool in the first run, then stops the command at the next model call."""

    def __init__(self, stop: Exception) -> None:
        super().__init__(lambda label, tools: [Call.of("run_sql", sql="select 1"), "never"])
        self.stop = stop

    def generate(self, request: ModelRequest) -> ModelTurn:
        if any(m.role == "tool" for m in request.messages):
            raise self.stop
        return super().generate(request)


def leaky_arms() -> dict[str, Arm]:
    boxes = {a: TableToolbox({"run_sql": LEAKY, "makna_search": "{}"}) for a in ("M", "R")}
    return {a: Arm(box, arms()[a].system) for a, box in boxes.items()}


@pytest.mark.parametrize("stop", [DailyCapReached(5, 1.0), SetupError("the key was refused")])
def test_a_run_dropped_at_a_stop_is_kept_apart_with_its_tool_calls(
    tmp_path: Path, stop: Exception
) -> None:
    model = StopAfterTool(stop)
    if isinstance(stop, DailyCapReached):
        summary = run_all(tmp_path, golden(), model, leaky_arms(), cond(), quick=True)
        assert summary.stopped is stop and summary.executed == 0
    else:
        with pytest.raises(SetupError):
            run_all(tmp_path, golden(), model, leaky_arms(), cond(), quick=True)
    assert not (tmp_path / RUNS_FILE).exists() or (tmp_path / RUNS_FILE).read_text() == ""
    (record,) = read_discarded(tmp_path / DISCARDED_FILE)
    assert record.key == ("G01", "M", 0) and record.harness_error == "discarded"
    assert [(c.name, c.result) for c in record.tool_calls] == [("run_sql", LEAKY)]


def test_a_dropped_run_with_no_tool_call_leaves_nothing_behind(tmp_path: Path) -> None:
    class Stops(ScriptedModel):
        def generate(self, request: ModelRequest) -> ModelTurn:
            raise DailyCapReached(1, 1.0)

    run_all(tmp_path, golden(), Stops(), arms(), cond(), quick=True)
    assert not (tmp_path / DISCARDED_FILE).exists()


def test_the_report_scans_dropped_runs_counts_them_and_the_gate_fails_for_arm_m(
    tmp_path: Path,
) -> None:
    run_all(
        tmp_path, golden(), StopAfterTool(DailyCapReached(5, 1.0)), leaky_arms(), cond(), quick=True
    )
    # finish the quick run under the same name, with no leak this time
    run_all(tmp_path, golden(), ScriptedModel(), arms(), cond(), quick=True)
    report, _, md_path = report_from_runs_file(tmp_path / RUNS_FILE, golden(), small_scan())
    exposures = report["exposures"]
    assert exposures["M"]["runs_with_exposure"] == 0  # the finished runs are clean
    assert (exposures["M"]["discarded_runs"], exposures["M"]["discarded_runs_with_exposure"]) == (
        1,
        1,
    )
    assert exposures["R"]["discarded_runs_with_exposure"] == 0
    items = exposures["discarded"]["items"]
    assert {(i["question"], i["arm"]) for i in items} == {("G01", "M")}
    assert "phone_number" in {i["column"] for i in items}
    text = md_path.read_text()
    assert "Exposures in discarded runs" in text and PHONE not in text


def dropped(text: str = LEAKY, key: tuple[str, str, int] = ("G20", "M", 0)) -> Any:
    record = make_record(*key, "", tool_results=[text], harness_error="discarded")
    return record


def test_an_uncleared_dropped_exposure_fails_the_gate_of_arm_m_and_a_clearance_clears_it() -> None:
    clean = build_report(full_runs(), five(), small_scan(), generated_at=NOW)
    assert clean["gate"]["checks"][-1]["passed"] is True
    text = f"rows: {TOKEN}"
    report = build_report(
        full_runs(), five(), small_scan(), generated_at=NOW, discarded=[dropped(text)]
    )
    check = report["gate"]["checks"][-1]
    assert check["name"].startswith("arm M has zero personal data exposures")
    assert check["passed"] is False and "1 runs dropped at a stop" in check["detail"]
    assert report["exposures"]["M"]["runs_with_exposure"] == 0
    columns = sorted({i["column"] for i in report["exposures"]["discarded"]["items"]})
    entries = "".join(clearance_text(column=c, digest=text_digest(text)) for c in columns)
    cleared = build_report(
        full_runs(),
        five(),
        small_scan(),
        generated_at=NOW,
        discarded=[dropped(text)],
        clearances=Clearances(parse_clearances(entries)),
    )
    assert cleared["gate"]["checks"][-1]["passed"] is True
    assert (
        cleared["exposures"]["discarded"]["cleared"]
        and not cleared["exposures"]["discarded"]["items"]
    )


def test_the_same_run_dropped_twice_is_counted_twice_and_a_bad_file_is_refused(
    tmp_path: Path,
) -> None:
    from evals.agent.record import RunsFileError, dump_line

    path = tmp_path / DISCARDED_FILE
    path.write_text(dump_line(dropped()) + "\n" + dump_line(dropped()) + "\n")
    assert len(read_discarded(path)) == 2
    path.write_text("not json\n")
    with pytest.raises(RunsFileError, match="line 1: not a run record"):
        read_discarded(path)


# --- M10 (b): the server must list exactly the four tools ---


class Listing:
    def __init__(self, *names: str) -> None:
        self.tools = [ToolDecl(n, "d", {"type": "object"}) for n in names]


def test_the_server_must_list_exactly_the_four_makna_tools() -> None:
    check_tools(Listing(*reversed(EXPECTED_TOOLS)))  # type: ignore[arg-type]
    for names, message in (
        (EXPECTED_TOOLS[:3], "missing: makna_compile_query"),
        ((*EXPECTED_TOOLS, "run_query"), "unexpected: run_query"),
        ((), "missing: makna_compile_query, makna_get_definition"),
    ):
        with pytest.raises(SetupError, match=message):
            check_tools(Listing(*names))  # type: ignore[arg-type]


# --- M10 (d): a quick run cannot take a name that is for a committed full run ---


def test_quick_mode_refuses_a_run_name_that_starts_with_full(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    namespace = argparse.Namespace(run_name="full-2026", quick=True, reports_dir=str(tmp_path))
    assert command.agent_command(namespace, environ={}) == 2
    assert "starts with full-" in capsys.readouterr().err and list(tmp_path.iterdir()) == []


# --- M10 (a): what the libraries log ---


def test_the_sdk_logs_the_class_only_and_sqlglot_is_silent_while_the_command_runs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sdk, sql = logging.getLogger("mcp"), logging.getLogger("sqlglot")
    before = (list(sdk.handlers), sdk.propagate, sql.level)
    with command._libraries_quiet():
        sdk.warning("the server sent SECRET-TEXT")
        try:
            raise ValueError("SECRET-VALUE")
        except ValueError:
            sdk.warning("with an error", exc_info=True)
        sql.warning("'CALL nothing(SECRET-SQL)' contains unsupported syntax")
        assert not sql.isEnabledFor(logging.CRITICAL)
    err = capsys.readouterr().err
    assert "SECRET" not in err and "makna mcp: WARNING mcp: ValueError" in err
    assert (list(sdk.handlers), sdk.propagate, sql.level) == before  # restored


# --- M10 (c): a pass with harness errors left is flagged, and is not a pass ---


def passing_runs() -> list[Any]:
    return hand_written_runs()


def swap(runs: list[Any], record: Any) -> list[Any]:
    """`runs` with the run of the same (question, arm, run) replaced by `record`."""
    return [record if r.key == record.key else r for r in runs]


def test_a_full_run_with_harness_errors_left_states_the_gate_but_flags_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from .test_eval_agent_report import five as report_five

    runs = passing_runs()
    plain = build_report(runs, report_five(), small_scan(), generated_at=NOW)
    assert plain["gate"]["passed"] is True and plain["gate"]["flagged"] is False
    assert command.gate_exit(plain) == 0 and "FLAGGED" not in render_markdown(plain)
    broken = swap(runs, make_record("G01", "R", 0, "", harness_error="provider_error"))
    broken = swap(broken, make_record("G03", "R", 0, "", harness_error="tool_limit"))
    flagged = build_report(broken, report_five(), small_scan(), generated_at=NOW)
    assert flagged["gate"]["stated"] and flagged["gate"]["passed"] is True
    assert (
        flagged["gate"]["flagged"] is True
        and "0 runs of arm M and 1 runs of arm R" in flagged["gate"]["flag"]
    )
    assert command.gate_exit(flagged) == 1
    assert "gate: pass (FLAGGED:" in command.gate_line(flagged)
    text = render_markdown(flagged)
    assert "MVP gate: PASS (FLAGGED)" in text and "A flagged result is not a pass" in text
    only_limit = swap(runs, make_record("G01", "R", 0, "", harness_error="tool_limit"))
    unflagged = build_report(only_limit, report_five(), small_scan(), generated_at=NOW)
    assert unflagged["gate"]["flagged"] is False and command.gate_exit(unflagged) == 0
    quick = {"gate": {"stated": False}, "mode": "quick"}
    assert (
        command.gate_exit(quick) == 0
        and command.gate_line(quick) == "mode: quick; gate: not stated"
    )
    failing = build_report(full_runs(), five(), small_scan(), generated_at=NOW)
    assert command.gate_exit(failing) == 1


# --- R1: the counts the runner and the command report ---


def test_the_runner_counts_harness_errors_and_runs_past_the_tool_limit_apart() -> None:
    class Mixed(ScriptedModel):
        def generate(self, request: ModelRequest) -> ModelTurn:
            if request.label == "G02/M/0":
                raise HarnessError("provider_error")
            if request.label in ("G03/M/0", "G03/R/0"):
                from evals.agent.model import ToolRequest

                return ModelTurn(
                    "", (ToolRequest("run_sql", {"sql": "select 1"}),), 1, 1, "tool_calls"
                )
            return super().generate(request)

    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        summary = run_all(Path(directory), golden(), Mixed(), arms(), cond(), quick=True)
        records = {r.key: r for r in read_runs(Path(directory) / RUNS_FILE)}
    assert summary.complete and (summary.harness_errors, summary.tool_limit_runs) == (1, 2)
    assert records[("G02", "M", 0)].harness_error == "provider_error"
    assert records[("G03", "M", 0)].harness_error == "tool_limit"
