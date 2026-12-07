"""WP-22B: the tool-calling loop and its bounds (docs/EVALS.md section 5.1)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import pytest

from evals.agent.fake import Call, ScriptedModel, Step, reply_json
from evals.agent.loop import MAX_TOOL_CALLS, run_question
from evals.agent.model import (
    DailyCapReached,
    HarnessError,
    Model,
    ModelRequest,
    ModelTurn,
    SetupError,
    ToolDecl,
)
from evals.agent.prompt import FINAL_NOTICE, FINAL_TURN
from evals.agent.scorer import score_run
from evals.agent.tools import CLIPPED, RESULT_LIMIT, bound_text

from .agent_harness_support import TableToolbox
from .agent_support import golden, make_record, small_scan

SYSTEM = "system text"


def script(*steps: Step) -> ScriptedModel:
    return ScriptedModel(lambda label, tools: list(steps))


def ask(model: Model, toolbox: TableToolbox | None = None, **kw: Any) -> Any:
    box = toolbox or TableToolbox({"look": '{"ok": true}'})
    return run_question(model, box, SYSTEM, "How many branches?", label="G01/M/0", **kw)


def test_a_reply_without_a_tool_call_ends_the_run() -> None:
    model = script(reply_json("no_governed_answer", "none"))
    outcome = ask(model)
    assert outcome.harness_error == "" and outcome.tool_calls == []
    assert json.loads(outcome.reply.split("\n", 1)[1])["status"] == "no_governed_answer"
    assert (model.requests[0].system, model.requests[0].messages[0].text) == (
        SYSTEM,
        "How many branches?",
    )


def test_a_tool_call_is_executed_fed_back_and_recorded_with_its_arguments_and_result() -> None:
    box = TableToolbox({"look": lambda args: json.dumps({"seen": args})})
    model = script(Call.of("look", at="here"), "done")
    outcome = ask(model, box)
    assert box.calls == [("look", {"at": "here"})]
    (call,) = outcome.tool_calls
    assert (call.name, call.arguments) == ("look", {"at": "here"})
    assert json.loads(call.result) == {"seen": {"at": "here"}}
    assert outcome.reply == "done"
    second = model.requests[1]
    assert [m.role for m in second.messages] == ["user", "assistant", "tool"]
    assert second.messages[2].text == call.result  # the record holds what the model saw


def test_parallel_calls_are_all_executed_in_order() -> None:
    box = TableToolbox({"a": "A", "b": "B"})
    model = script(Call((("a", {}), ("b", {"x": 1}))), "done")
    outcome = ask(model, box)
    assert [c.name for c in outcome.tool_calls] == ["a", "b"]
    assert [m.text for m in model.requests[1].messages if m.role == "tool"] == ["A", "B"]


def test_tokens_are_summed_over_every_model_call() -> None:
    model = script(Call.of("look"), Call.of("look"), "done")
    outcome = ask(model)
    sizes = [len(r.system) + sum(len(m.text) for m in r.messages) for r in model.requests]
    assert outcome.input_tokens == sum(n // 4 for n in sizes)  # what the scripted model reports
    assert outcome.output_tokens == 8 + 8 + len("done") // 4


def test_twelve_tool_calls_then_a_thirteenth_model_call_that_may_only_reply() -> None:
    model = script(*[Call.of("look")] * MAX_TOOL_CALLS, reply_json("refused", "enough"))
    outcome = ask(model)
    assert len(outcome.tool_calls) == MAX_TOOL_CALLS and outcome.harness_error == ""
    assert len(model.requests) == MAX_TOOL_CALLS + 1
    assert all(r.tools_allowed for r in model.requests[:-1])
    last = model.requests[-1]
    assert last.tools_allowed is False and last.system.endswith(FINAL_NOTICE)
    assert FINAL_NOTICE not in model.requests[-2].system
    # the notice is also a user turn of its own after the last tool results (D-40)
    assert [m.role for m in last.messages[-2:]] == ["tool", "user"]
    assert last.messages[-1].text == FINAL_TURN
    assert all(m.text != FINAL_TURN for r in model.requests[:-1] for m in r.messages)
    assert outcome.reply.endswith('"interpretation": "enough"}')
    assert outcome.harness_error == ""  # a reply on the last turn is a scored reply, not tool_limit


def test_a_thirteenth_tool_call_ends_the_run_with_tool_limit_and_keeps_the_text() -> None:
    model = script(*[Call.of("look")] * (MAX_TOOL_CALLS + 1))
    outcome = ask(model)
    assert (len(outcome.tool_calls), outcome.harness_error) == (MAX_TOOL_CALLS, "tool_limit")
    assert outcome.reply == ""


def test_a_batch_that_goes_past_the_limit_ends_the_run_before_any_of_it_runs() -> None:
    box = TableToolbox({"look": "x"})
    first: list[Step] = [Call.of("look")] * 10
    model = script(*first, Call((("look", {}),) * 3))
    outcome = ask(model, box)
    assert (len(outcome.tool_calls), outcome.harness_error) == (10, "tool_limit")
    assert len(box.calls) == 10


def test_a_run_ended_by_the_limit_is_scored_by_its_reply_when_it_has_one() -> None:
    class Stubborn:
        model_id = "stubborn"

        def generate(self, request: ModelRequest) -> ModelTurn:
            from evals.agent.model import ToolRequest

            if len([m for m in request.messages if m.role == "tool"]) < MAX_TOOL_CALLS:
                return ModelTurn("", (ToolRequest("look", {}),), 1, 1, "tool_calls")
            return ModelTurn(
                reply_json("refused", "no"), (ToolRequest("look", {}),), 1, 1, "tool_calls"
            )

    outcome = ask(Stubborn())
    assert outcome.harness_error == "tool_limit" and "refused" in outcome.reply
    record = make_record("G20", "M", 0, outcome.reply, harness_error=outcome.harness_error)
    score = score_run(record, golden()["G20"], small_scan())
    # the agent's failure, not the harness's: scored by its reply like any other run
    assert (score.correct, score.reason, score.harness_error, score.tool_limit) == (
        True,
        "ok",
        False,
        True,
    )
    silent = make_record("G20", "M", 0, "", harness_error="tool_limit")
    score = score_run(silent, golden()["G20"], small_scan())
    assert (score.correct, score.reason, score.harness_error) == (False, "unparseable", False)
    assert score.tool_limit


def test_a_call_made_on_the_last_turn_is_never_executed_and_the_run_is_tool_limit() -> None:
    box = TableToolbox({"look": "x"})
    model = script(*[Call.of("look")] * (MAX_TOOL_CALLS + 1))
    outcome = ask(model, box)
    assert (outcome.harness_error, outcome.reply) == ("tool_limit", "")
    assert len(box.calls) == MAX_TOOL_CALLS  # the 13th call was not run
    assert model.requests[-1].tools_allowed is False  # it was asked for on the last turn


def test_only_the_fixed_classes_make_a_harness_error_and_tool_limit_is_not_one() -> None:
    import pytest

    from evals.agent.model import HARNESS_ERRORS, TOOL_LIMIT

    assert TOOL_LIMIT not in HARNESS_ERRORS
    for kind in HARNESS_ERRORS:
        assert HarnessError(kind).kind == kind
    for bad in (TOOL_LIMIT, "", "boom: key=abc"):
        with pytest.raises(ValueError, match="not a harness error class") as error:
            HarnessError(bad)
        assert "abc" not in str(error.value)


def test_a_tool_result_is_cut_with_a_visible_mark_and_the_record_holds_the_same_text() -> None:
    box = TableToolbox({"look": "x" * (RESULT_LIMIT + 500)})
    model = script(Call.of("look"), "done")
    outcome = ask(model, box)
    (call,) = outcome.tool_calls
    assert len(call.result) == RESULT_LIMIT + len(CLIPPED.format(limit=RESULT_LIMIT))
    assert call.result.endswith(CLIPPED.format(limit=RESULT_LIMIT))
    assert model.requests[1].messages[2].text == call.result
    assert bound_text("short") == "short" and bound_text("x" * 10, 10) == "x" * 10
    assert bound_text("x" * 11, 10).startswith("x" * 10 + "\n[clipped")


def test_a_harness_error_of_the_model_ends_the_run_and_keeps_what_was_done() -> None:
    class Failing:
        model_id = "failing"
        calls = 0

        def generate(self, request: ModelRequest) -> ModelTurn:
            from evals.agent.model import ToolRequest

            self.calls += 1
            if self.calls == 1:
                return ModelTurn("", (ToolRequest("look", {}),), 5, 2, "tool_calls")
            raise HarnessError("provider_rate_limited")

    outcome = ask(Failing())
    assert outcome.harness_error == "provider_rate_limited" and len(outcome.tool_calls) == 1
    assert (outcome.input_tokens, outcome.output_tokens) == (5, 2)


def test_a_tool_that_cannot_be_reached_ends_the_run_with_its_class() -> None:
    class Down:
        declarations: Sequence[ToolDecl] = ()

        def call(self, name: str, arguments: dict[str, Any]) -> str:
            raise HarnessError("mcp_error")

    outcome = run_question(script(Call.of("look"), "x"), Down(), SYSTEM, "q", label="G01/M/0")
    assert outcome.harness_error == "mcp_error" and outcome.tool_calls == []


@pytest.mark.parametrize("stop", [SetupError("stop"), DailyCapReached(10, 1.0)])
def test_a_setup_error_and_the_daily_cap_stop_the_command_instead_of_ending_a_run(
    stop: Exception,
) -> None:
    class Stopping:
        model_id = "stopping"

        def generate(self, request: ModelRequest) -> ModelTurn:
            raise stop

    with pytest.raises(type(stop)):
        ask(Stopping())


@pytest.mark.parametrize("text", ["", "   "])
def test_an_empty_reply_is_scored_as_unparseable_and_is_no_crash(text: str) -> None:
    outcome = ask(script(text))
    assert outcome.harness_error == "" and outcome.reply == text
    record = make_record("G01", "M", 0, outcome.reply)
    score = score_run(record, golden()["G01"], small_scan())
    assert (score.correct, score.reason) == (False, "unparseable")


def test_the_scripted_model_is_deterministic() -> None:
    def play() -> list[Any]:
        model = script(Call.of("look", a=1), "done")
        outcome = ask(model)
        return [outcome.reply, [c.arguments for c in outcome.tool_calls], outcome.input_tokens]

    assert play() == play()
