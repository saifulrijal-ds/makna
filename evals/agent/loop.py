"""The tool-calling loop of one question (docs/EVALS.md section 5.1).

A plain loop against the provider-neutral interface of `model.py`: the system prompt, the question,
then model call, tool calls executed and fed back, until the model answers without a tool call.

Bounds, each tested:

- at most `MAX_TOOL_CALLS` (12) tool calls per question. After the twelfth the model is called
  once more with its tools switched off, so that it can only give its final reply (a 13th model
  call; the system prompt of that call ends with `FINAL_NOTICE`: a model that is shown no tools may
  still ask for one, as the model of the recorded fixtures did). If it asks for more calls than are
  left, the run ends with `harness_error = tool_limit` in its record. That is the agent's failure,
  not the harness's: the scorer scores the run by the reply it gave, as any other (no text, or a
  tool call only, is unparseable and so wrong), and the report counts it apart from harness errors;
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
from evals.agent.record import ToolCall
from evals.agent.tools import RESULT_LIMIT, Toolbox, bound_text

MAX_TOOL_CALLS = 12
FINAL_NOTICE = (
    "\n\nYou have used all your tool calls for this question. No tools are available now. "
    "Give your final reply, ending with the JSON object, without any tool call."
)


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
                messages=tuple(messages),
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
