"""WP-22B acceptance 2: resumable runs; quick mode; the run name (docs/EVALS.md section 5.5)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evals.agent.conditions import Conditions, make_conditions
from evals.agent.fake import Call, ScriptedModel, reply_json
from evals.agent.model import DailyCapReached, HarnessError, ModelRequest, ModelTurn, SetupError
from evals.agent.prompt import system_prompt
from evals.agent.record import FULL_RUNS, dump_line, read_runs
from evals.agent.report import report_from_runs_file
from evals.agent.runner import RUNS_FILE, Arm, RunSummary, plan, run_all, valid_run_name
from evals.agent.tools import Toolbox

from .agent_harness_support import TableToolbox
from .agent_support import golden, small_scan

QUICK = 40


def arms(**changes: Toolbox) -> dict[str, Arm]:
    boxes: dict[str, Toolbox] = {
        "M": TableToolbox({"makna_search": '{"hits": []}', "run_sql": '{"rows": []}'}),
        "R": TableToolbox({"list_tables": "[]", "describe_table": "{}", "run_sql": '{"rows": []}'}),
    }
    boxes.update(changes)
    return {a: Arm(box, system_prompt(a)) for a, box in boxes.items()}


def cond(**changes: Any) -> Conditions:
    args: dict[str, Any] = {
        "model_id": "scripted-fake-1",
        "declarations": {a: arm.toolbox.declarations for a, arm in arms().items()},
        "server_instructions": "",
        "settings": {},
        "golden": "g1",
    }
    args.update(changes)
    return make_conditions(**args)


class StoppingModel(ScriptedModel):
    """Plays its script until `limit` model calls, then reports the daily cap (as the limiter)."""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit
        self.count = 0

    def generate(self, request: ModelRequest) -> ModelTurn:
        self.count += 1
        if self.count > self.limit:
            raise DailyCapReached(self.limit, 1.0)
        return super().generate(request)


def keys(path: Path) -> list[tuple[str, str, int]]:
    return [r.key for r in read_runs(path)]


def test_quick_mode_wants_g01_to_g20_once_for_each_arm_and_full_mode_one_run() -> None:
    quick = plan(golden(), quick=True)
    assert len(quick) == QUICK and {q for q, _, _ in quick} == {f"G{n:02d}" for n in range(1, 21)}
    assert {i for _, _, i in quick} == {0} and {a for _, a, _ in quick} == {"M", "R"}
    full = plan(golden(), quick=False)
    assert len(full) == len(golden()) * 2 * FULL_RUNS and len(set(full)) == len(full)
    assert {i for _, _, i in full} == set(range(FULL_RUNS)) == {0}  # one run (D-40)


@pytest.mark.parametrize("name", ["t", "quick-1", "Run_2", "a" * 64])
def test_a_run_name_of_letters_digits_dash_and_underscore_is_accepted(name: str) -> None:
    assert valid_run_name(name)


@pytest.mark.parametrize(
    "name", ["", "..", "a/b", "a\\b", "a.b", "../x", "a b", "é", "a" * 65, "x\n"]
)
def test_any_other_run_name_is_refused(name: str) -> None:
    assert not valid_run_name(name)


def test_a_quick_run_writes_forty_runs_the_records_and_a_quick_report(tmp_path: Path) -> None:
    model = ScriptedModel()
    summary = run_all(tmp_path, golden(), model, arms(), cond(), quick=True)
    assert summary.complete and (summary.executed, summary.already_done) == (QUICK, 0)
    records = read_runs(tmp_path / RUNS_FILE)
    assert sorted(r.key for r in records) == sorted(plan(golden(), quick=True))
    first = records[0]
    assert first.key == ("G01", "M", 0) and records[1].key == ("G01", "R", 0)
    assert [c.name for c in first.tool_calls] == ["makna_search", "run_sql"]
    assert first.tool_calls[0].arguments == {"query": "G01", "limit": 3}
    assert first.model_id == "scripted-fake-1" and first.conditions == cond().hash
    assert [c.name for c in records[1].tool_calls] == ["list_tables", "describe_table", "run_sql"]
    assert json.loads(first.reply.split("\n", 1)[1])["status"] == "no_governed_answer"
    report, json_path, md_path = report_from_runs_file(tmp_path / RUNS_FILE, golden(), small_scan())
    assert report["mode"] == "quick" and report["gate"]["stated"] is False
    assert json_path.parent == tmp_path and md_path.read_text().startswith(
        "# Agent comparison (quick)"
    )


def test_each_finished_run_is_on_disk_before_the_next_starts(tmp_path: Path) -> None:
    seen: list[int] = []

    class Watching(ScriptedModel):
        def generate(self, request: ModelRequest) -> ModelTurn:
            path = tmp_path / RUNS_FILE
            if request.messages[0].role == "user" and len(request.messages) == 1:
                seen.append(len(path.read_text().splitlines()) if path.exists() else 0)
            return super().generate(request)

    run_all(tmp_path, golden(), Watching(), arms(), cond(), quick=True)
    assert seen == list(range(QUICK))  # the n-th run starts when n lines are already there


def test_a_run_stopped_by_the_cap_is_resumed_and_only_the_missing_runs_execute(
    tmp_path: Path,
) -> None:
    stopping = StoppingModel(
        limit=23
    )  # arm M takes 3 model calls, arm R 4: 6 runs fit, the 7th is cut
    first = run_all(tmp_path, golden(), stopping, arms(), cond(), quick=True)
    assert isinstance(first.stopped, DailyCapReached) and not first.complete
    assert first.executed == 6 and keys(tmp_path / RUNS_FILE) == plan(golden(), quick=True)[:6]
    before = (tmp_path / RUNS_FILE).read_bytes()
    assert len(before.splitlines()) == first.executed

    resumed = ScriptedModel()
    second = run_all(tmp_path, golden(), resumed, arms(), cond(), quick=True)
    assert second.complete and second.already_done == first.executed
    assert second.executed == QUICK - first.executed
    after = (tmp_path / RUNS_FILE).read_bytes()
    assert after.startswith(before)  # the finished runs were not touched
    assert sorted(keys(tmp_path / RUNS_FILE)) == sorted(plan(golden(), quick=True))  # once each
    labels = {r.label for r in resumed.requests}
    assert not labels & {f"{q}/{a}/{i}" for q, a, i in plan(golden(), quick=True)[: first.executed]}

    third = ScriptedModel()
    run_all(tmp_path, golden(), third, arms(), cond(), quick=True)
    assert third.requests == []  # nothing is left: no model call


def test_a_cut_off_last_line_is_dropped_and_the_run_is_made_again(tmp_path: Path) -> None:
    run_all(tmp_path, golden(), ScriptedModel(), arms(), cond(), quick=True)
    path = tmp_path / RUNS_FILE
    lines = path.read_bytes().splitlines(keepends=True)
    cut = b"".join(lines[:-1]) + lines[-1][: len(lines[-1]) // 2]
    path.write_bytes(cut)
    model = ScriptedModel()
    summary = run_all(tmp_path, golden(), model, arms(), cond(), quick=True)
    assert (summary.already_done, summary.executed) == (QUICK - 1, 1)
    assert {r.label for r in model.requests} == {"G20/R/0"}
    assert path.read_bytes().splitlines() == b"".join(lines).splitlines()  # the same file again
    assert len(keys(path)) == QUICK


def test_a_cut_after_the_closing_brace_but_before_the_line_end_is_redone_too(
    tmp_path: Path,
) -> None:
    run_all(tmp_path, golden(), ScriptedModel(), arms(), cond(), quick=True)
    path = tmp_path / RUNS_FILE
    path.write_bytes(path.read_bytes().rstrip(b"\n"))
    summary = run_all(tmp_path, golden(), ScriptedModel(), arms(), cond(), quick=True)
    assert (summary.already_done, summary.executed) == (QUICK - 1, 1)


def test_a_complete_but_invalid_line_is_an_error_and_not_a_cut(tmp_path: Path) -> None:
    run_all(tmp_path, golden(), ScriptedModel(), arms(), cond(), quick=True)
    path = tmp_path / RUNS_FILE
    path.write_bytes(path.read_bytes() + b'{"not": "a run"}\n')
    model = ScriptedModel()
    with pytest.raises(SetupError, match="cannot be resumed"):
        run_all(tmp_path, golden(), model, arms(), cond(), quick=True)
    assert model.requests == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"model_id": "another-model"}, "model id"),
        ({"prompt": "another-prompt"}, "prompt"),
        ({"golden": "g2"}, "golden set"),
        ({"server_instructions": "other"}, "tools"),
        ({"settings": {"max_output_tokens": 5}}, "generation settings"),
    ],
)
def test_other_conditions_under_the_same_name_are_refused_before_any_model_call(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    run_all(tmp_path, golden(), StoppingModel(8), arms(), cond(), quick=True)
    before = (tmp_path / RUNS_FILE).read_bytes()
    model = ScriptedModel()
    with pytest.raises(SetupError, match=message):
        run_all(tmp_path, golden(), model, arms(), cond(**change), quick=True)
    assert model.requests == [] and (tmp_path / RUNS_FILE).read_bytes() == before


def test_the_runs_file_alone_refuses_another_model_prompt_or_tools_without_the_manifest(
    tmp_path: Path,
) -> None:
    run_all(tmp_path, golden(), StoppingModel(8), arms(), cond(), quick=True)
    (tmp_path / "conditions.json").unlink()
    for change, message in (
        ({"model_id": "x"}, "another model id"),
        ({"prompt": "x"}, "another prompt"),
        ({"golden": "x"}, "other tools or another golden set"),
    ):
        model = ScriptedModel()
        with pytest.raises(SetupError, match=message):
            run_all(tmp_path, golden(), model, arms(), cond(**change), quick=True)
        assert model.requests == []
        (tmp_path / "conditions.json").unlink(missing_ok=True)


def test_a_full_run_restarted_in_quick_mode_is_refused(tmp_path: Path) -> None:
    run_all(tmp_path, golden(), StoppingModel(8), arms(), cond(), quick=False)
    path = tmp_path / RUNS_FILE
    lines = [dump_line(r) for r in read_runs(path)]
    extra = json.loads(lines[0])
    extra.update(question="G21", run=1)
    path.write_text("\n".join([*lines, json.dumps(extra)]) + "\n")
    model = ScriptedModel()
    with pytest.raises(SetupError, match="does not want"):
        run_all(tmp_path, golden(), model, arms(), cond(), quick=True)
    assert model.requests == []


def test_a_quick_run_can_grow_into_a_full_run_under_the_same_name(tmp_path: Path) -> None:
    run_all(tmp_path, golden(), ScriptedModel(), arms(), cond(), quick=True)
    summary = run_all(tmp_path, golden(), ScriptedModel(), arms(), cond(), quick=False)
    assert summary.already_done == QUICK and summary.complete
    assert len(keys(tmp_path / RUNS_FILE)) == len(golden()) * 2 * FULL_RUNS


def test_a_harness_error_is_recorded_as_its_class_and_the_run_goes_on(tmp_path: Path) -> None:
    class Down:
        declarations = TableToolbox({"makna_search": ""}).declarations

        def call(self, name: str, arguments: dict[str, Any]) -> str:
            raise HarnessError("mcp_error")

    summary = run_all(tmp_path, golden(), ScriptedModel(), arms(M=Down()), cond(), quick=True)
    assert summary.complete and summary.harness_errors == 20
    records = read_runs(tmp_path / RUNS_FILE)
    assert {r.harness_error for r in records if r.arm == "M"} == {"mcp_error"}
    assert {r.harness_error for r in records if r.arm == "R"} == {""}


def test_the_default_script_calls_tools_the_arms_have_and_replies_without_a_number() -> None:
    model = ScriptedModel()
    outcome_steps = model._script("G01/M/0", arms()["M"].toolbox.declarations)
    assert isinstance(outcome_steps[0], Call) and isinstance(outcome_steps[-1], str)
    assert reply_json("refused").startswith("Final answer.")


def test_the_summary_says_when_a_run_is_complete() -> None:
    assert RunSummary(wanted=4, already_done=1, executed=3).complete
    assert not RunSummary(wanted=4, already_done=1, executed=2).complete
    assert not RunSummary(
        wanted=4, already_done=0, executed=4, stopped=DailyCapReached(1, 1.0)
    ).complete
