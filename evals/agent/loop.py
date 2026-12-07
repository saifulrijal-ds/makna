"""The tool-calling loop of one question (docs/EVALS.md section 5.1).

A plain loop against the provider-neutral interface of `model.py`: the system prompt, the question,
then model call, tool calls executed and fed back, until the model answers without a tool call.

Bounds, each tested:

- at most `MAX_TOOL_CALLS` (12) tool calls per question. After the twelfth the model is called
  once more, the same for both arms, so that it must answer from what it has (a 13th model call):
  the tools are left out of the request, the system prompt ends with `FINAL_NOTICE`, and the
  conversation ends with a user turn of its own, `FINAL_TURN`, after the tool results (owner's
  decision D-40). Tools left out and a notice in the system prompt were not enough: a model still
  answered with a call (15 of 40 runs of the quick run of 2026-12-07 ended with an empty reply);
  `mode: NONE` with the declarations present did no better; the notice as a text part in the same
  user content as the tool results worked in 2 of 3 trials, and as a user turn of its own in 3 of
  3 (docs/EVALS.md section 5.3). A call the model still makes there is never executed: the run
  ends with `harness_error = tool_limit` in its record. That is the agent's failure, not the
  harness's: the scorer scores the run by the reply it gave, as any other (no text, or a tool call
  only, is unparseable and so wrong), and the report counts it apart from harness errors;
- a tool result is cut to `RESULT_LIMIT` characters with a visible mark (`tools.bound_text`), so one
  result cannot blow the token budget; the run record keeps the text the model saw;
- an empty or blocked model reply (no text, no tool call) ends the run with an empty reply: the
  scorer reads it as unparseable. It is not an error and never crashes the run.

The loop catches `HarnessError` (the run ends with its class) and nothing else: a `SetupError` or
`DailyCapReached` stops the command.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from evals.agent.model import (
    TOOL_LIMIT,
    DailyCapReached,
    HarnessError,
    Message,
    Model,
    ModelRequest,
    SetupError,
    ToolRequest,
)
from evals.agent.prompt import FINAL_NOTICE, FINAL_TURN
from evals.agent.record import ToolCall
from evals.agent.tools import RESULT_LIMIT, Toolbox, bound_text

MAX_TOOL_CALLS = 12


@dataclass
class RunOutcome:
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    reply: str = ""
    harness_error: str = ""


def run_question(
    model: Model,
    toolbox: Toolbox,
    system: str,
    question: str,
    *,
    label: str = "",
    max_tool_calls: int = MAX_TOOL_CALLS,
    result_limit: int = RESULT_LIMIT,
) -> RunOutcome:
    """Ask `question` and follow the model until it answers. Never raises `HarnessError`."""
    outcome = RunOutcome()
    messages: list[Message] = [Message(role="user", text=question)]
    declarations = tuple(toolbox.declarations)
    try:
        while True:
            may_call = len(outcome.tool_calls) < max_tool_calls
            request = ModelRequest(
                system=system if may_call else system + FINAL_NOTICE,
                messages=tuple(messages)
                if may_call
                else (*messages, Message(role="user", text=FINAL_TURN)),
                tools=declarations,
                tools_allowed=may_call,
                label=label,
            )
            turn = model.generate(request)
            outcome.input_tokens += turn.input_tokens
            outcome.output_tokens += turn.output_tokens
            if not turn.tool_calls:
                outcome.reply = turn.text
                return outcome
            if len(outcome.tool_calls) + len(turn.tool_calls) > max_tool_calls:
                outcome.reply = turn.text
                outcome.harness_error = TOOL_LIMIT
                return outcome
            messages.append(
                Message(
                    role="assistant",
                    text=turn.text,
                    tool_calls=turn.tool_calls,
                    provider_data=turn.provider_data,
                )
            )
            for call in turn.tool_calls:
                result = _execute(toolbox, call, result_limit)
                outcome.tool_calls.append(
                    ToolCall(name=call.name, arguments=call.arguments, result=result)
                )
                messages.append(
                    Message(role="tool", tool_name=call.name, call_id=call.call_id, text=result)
                )
    except HarnessError as error:
        outcome.harness_error = error.kind
        return outcome
    except (DailyCapReached, SetupError) as stop:
        # the command stops, but what the run did so far already went to the provider: the runner
        # keeps it apart (`discarded.jsonl`) so that the report still scans it
        stop.partial_outcome = outcome  # type: ignore[union-attr]
        raise


def _execute(toolbox: Toolbox, call: ToolRequest, result_limit: int) -> str:
    return bound_text(toolbox.call(call.name, call.arguments), result_limit)
