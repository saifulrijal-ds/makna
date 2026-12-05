"""The scripted fake model (docs/EVALS.md section 5.5).

A deterministic `Model` that plays a script and calls nothing: used by the tests and by a dry run
of the command (`--model fake`), so that the whole harness runs with no network and no key.

A script is a list of steps for one run: a `Call` (the model asks for one tool call) or a final
reply (text). `ScriptedModel` takes a function from the run's label (`<question>/<arm>/<run>`) and
the tools it was given to the script, so a test scripts any run it likes; `default_script` is what
`--model fake` plays. The model also counts the tokens it "uses" (the size of what it was sent
divided by 4), so that cost numbers move.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from evals.agent.model import ModelRequest, ModelTurn, ToolDecl, ToolRequest

MODEL_ID = "scripted-fake-1"


@dataclass(frozen=True)
class Call:
    """A step in which the model asks for tools. More than one is a parallel call."""

    calls: tuple[tuple[str, dict[str, Any]], ...]

    @staticmethod
    def of(tool: str, /, **arguments: Any) -> Call:
        return Call(((tool, arguments),))


Step = Call | str
Script = Callable[[str, Sequence[ToolDecl]], Sequence[Step]]


def reply_json(status: str, interpretation: str = "", **extra: Any) -> str:
    """A final reply in the form the prompt asks for."""
    body: dict[str, Any] = {"status": status, **extra}
    if interpretation:
        body["interpretation"] = interpretation
    return "Final answer.\n" + json.dumps(body)


def default_script(label: str, tools: Sequence[ToolDecl]) -> Sequence[Step]:
    """What `--model fake` plays: a look around with the tools of the arm, one SQL call, and a
    reply that gives no answer. It makes the harness run end to end; it scores as a model that
    declines every question."""
    names = {t.name for t in tools}
    steps: list[Step] = []
    if "makna_search" in names:
        steps.append(Call.of("makna_search", query=label.split("/")[0], limit=3))
    else:
        steps.append(Call.of("list_tables"))
        steps.append(Call.of("describe_table", name="branches"))
    steps.append(Call.of("run_sql", sql="SELECT 1 AS one"))
    steps.append(reply_json("no_governed_answer", "scripted reply: no answer"))
    return steps


class ScriptedModel:
    """Plays `script(label, tools)` for each run, one step per model call."""

    def __init__(self, script: Script = default_script, model_id: str = MODEL_ID) -> None:
        self.model_id = model_id
        self._script = script
        self._steps: dict[str, list[Step]] = {}
        self._position: defaultdict[str, int] = defaultdict(int)
        self.requests: list[ModelRequest] = []
        """Every request received, for tests."""

    def generate(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        label = request.label
        if label not in self._steps or not any(m.role == "tool" for m in request.messages):
            self._steps[label] = list(self._script(label, request.tools))
            self._position[label] = 0
        steps = self._steps[label]
        position = self._position[label]
        step = steps[position] if position < len(steps) else ""
        self._position[label] += 1
        size = len(request.system) + sum(len(m.text) for m in request.messages)
        if isinstance(step, Call):
            return ModelTurn(
                text="",
                tool_calls=tuple(ToolRequest(name, dict(args)) for name, args in step.calls),
                input_tokens=size // 4,
                output_tokens=8,
                finish="tool_calls",
            )
        return ModelTurn(
            text=step,
            tool_calls=(),
            input_tokens=size // 4,
            output_tokens=len(step) // 4,
            finish="stop",
        )
