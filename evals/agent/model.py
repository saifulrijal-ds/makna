"""The provider-neutral model interface (docs/EVALS.md section 5.1, 5.5).

The loop (`loop.py`) and the scorer see only these types. A provider adapter (`gemini.py`) and the
scripted fake model (`fake.py`) implement `Model`; nothing here knows a provider's wire format.

**Fixed error classes.** Whatever goes wrong while a run is made ends in one of the classes of
`HARNESS_ERRORS`, a short fixed word. The runs file, the report and every log line carry the
class and nothing else: never an exception's text, a response body, a URL or a header, because
those can hold the API key or a personal value.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

HARNESS_ERRORS = (
    "provider_rate_limited",  # 429 after the retry limit
    "provider_error",  # 5xx, a network error, or an answer that is not what the API documents
    "timeout",  # the provider did not answer in time, after the retry limit
    "mcp_error",  # the Makna server could not be reached or answered with a protocol error
    "sql_error",  # the engine connection failed (not a statement the model got wrong)
)
"""The values of `harness_error` that a harness failure gives (empty when a run ended normally)."""
TOOL_LIMIT = "tool_limit"
"""Also written in `harness_error` of a run record, but it is the agent's failure and not the
harness's: the model asked for more than 12 tool calls. The scorer scores such a run by its reply,
and the report counts it apart from the harness errors (docs/EVALS.md section 5.3)."""


class HarnessError(Exception):
    """A run cannot go on. `kind` is one of `HARNESS_ERRORS`; the message is that word."""

    def __init__(self, kind: str) -> None:
        if kind not in HARNESS_ERRORS:
            raise ValueError("not a harness error class")
        super().__init__(kind)
        self.kind = kind


class SetupError(Exception):
    """The command cannot go on at all (a refused key, an unknown model id). The message is
    written for the operator and holds no secret; the command exits 2."""


class DailyCapReached(Exception):
    """The daily request cap is used up. The finished runs are kept. `resume_after` is the time
    (seconds since the epoch) at which the oldest counted request leaves the last 24 hours, or
    None when the provider itself said its daily quota is used up (and when it resets is its
    own)."""

    def __init__(self, cap: int | None, resume_after: float | None) -> None:
        super().__init__("daily request cap reached")
        self.cap = cap
        self.resume_after = resume_after


@dataclass(frozen=True)
class ToolDecl:
    """A tool as the model is told about it: name, description and a JSON Schema of the input."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolRequest:
    """One tool call the model asked for."""

    name: str
    arguments: dict[str, Any]
    call_id: str = ""
    """The provider's id of the call, if it gives one; the result is sent back with it."""
    provider_data: Any = field(default=None, compare=False, repr=False)
    """Opaque to everything but the adapter that made it."""


@dataclass(frozen=True)
class Message:
    """One entry of the conversation.

    `user`: the question. `assistant`: what the model said (`text`, `tool_calls`; `provider_data`
    is what its adapter needs back in the history). `tool`: the result of one tool call, in the
    order of the calls.
    """

    role: Literal["user", "assistant", "tool"]
    text: str = ""
    tool_calls: tuple[ToolRequest, ...] = ()
    tool_name: str = ""
    call_id: str = ""
    provider_data: Any = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class ModelRequest:
    system: str
    messages: Sequence[Message]
    tools: Sequence[ToolDecl]
    tools_allowed: bool = True
    """False for the last model call of a question: the model may only give its final reply."""
    label: str = ""
    """`<question>/<arm>/<run>`, for scripted models and progress lines. A provider ignores it."""


FinishReason = Literal["stop", "tool_calls", "length", "blocked", "other"]


@dataclass(frozen=True)
class ModelTurn:
    text: str
    tool_calls: tuple[ToolRequest, ...]
    input_tokens: int
    output_tokens: int
    finish: FinishReason
    provider_data: Any = field(default=None, compare=False, repr=False)


class Model(Protocol):
    model_id: str

    def generate(self, request: ModelRequest) -> ModelTurn:
        """One model call. Raises `HarnessError` (the run ends with that class), `SetupError` or
        `DailyCapReached` (the command stops)."""
        ...
