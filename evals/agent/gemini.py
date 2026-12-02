"""The Gemini adapter (docs/EVALS.md section 5.5, D-13).

Calls `generateContent` of the **Google AI Studio** API (`generativelanguage.googleapis.com`,
HTTPS) with `httpx`; no Google SDK. Nothing else is reachable through it: the base URL is a
constant, and the model id is checked to be one path segment.

**The key.** `GEMINI_API_KEY` is read by the command and handed here; it is sent in the
`x-goog-api-key` header and nowhere else, never in the URL (an HTTP error or a log line carries
the URL). Nothing of an exception, a response body or a header reaches a message, a log record or
a run record: a failure ends in a fixed class of `model.HARNESS_ERRORS`, or in a `SetupError`
whose text is written here and holds no value of the response. A response body is parsed and
dropped; it is never stored.

**Errors.** 429 with a retry delay (`RetryInfo.retryDelay` in the error details, else a
`Retry-After` header) waits that long. Another 429, a 5xx, a network error and a timeout back off
exponentially with jitter. Each is tried again up to `retry_limit` times, then ends the run with
`provider_rate_limited`, `provider_error` or `timeout`. A 429 that says the *daily* quota is used
up stops the command like the local cap (`DailyCapReached`). A refused key (401, 403, or the
`API_KEY_*` reasons of a 400) and an unknown model (404) are setup errors: the same for every
run, so the command stops instead of recording hundreds of failed runs. Any other 4xx fails that
run with `provider_error`.

**Replies.** An empty or blocked reply (no candidate, or a safety finish) is a turn with no text,
which the scorer reads as unparseable. The function-call parts of a turn are kept as the provider
sent them (`provider_data`) and sent back in the history, because the newer models need their
`thoughtSignature` back with the call.
"""

from __future__ import annotations

import json
import logging
import random
import re
from dataclasses import dataclass
from typing import Any

import httpx

from evals.agent.limiter import RateLimiter
from evals.agent.model import (
    DailyCapReached,
    FinishReason,
    HarnessError,
    Message,
    ModelRequest,
    ModelTurn,
    SetupError,
    ToolRequest,
)

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
KEY_VARIABLE = "GEMINI_API_KEY"
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
KEY_FORMAT = re.compile(r"[\x21-\x7e]+")
BLOCKED = {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "RECITATION", "IMAGE_SAFETY"}
CHARACTERS_PER_TOKEN = 3
"""An estimate of the size of a request in tokens, on the cautious side."""

log = logging.getLogger("evals.agent.gemini")


def check_key(value: str | None) -> str:
    """The key, or `SetupError` naming the variable (never a value)."""
    if value is None or not value.strip():
        raise SetupError(f"{KEY_VARIABLE} is not set")
    key = value.strip()
    if KEY_FORMAT.fullmatch(key) is None:
        raise SetupError(f"{KEY_VARIABLE} holds a character a key never has")
    return key


class GeminiModel:
    """`Model` for the Gemini API."""

    def __init__(
        self,
        *,
        model_id: str,
        api_key: str,
        limiter: RateLimiter,
        transport: httpx.BaseTransport | None = None,
        rng: random.Random | None = None,
        temperature: float | None = None,
        max_output_tokens: int = 8192,
        thinking_level: str | None = None,
        timeout_seconds: float = 120.0,
    ) -> None:
        if MODEL_ID.fullmatch(model_id) is None:
            raise SetupError("the model id must be letters, digits, dots, dashes and underscores")
        self.model_id = model_id
        self._key = check_key(api_key)
        self._limiter = limiter
        self._rng = rng or random.Random()
        self._temperature = temperature
        self._max_output_tokens = max_output_tokens
        self._thinking_level = thinking_level
        self._url = f"{BASE_URL}/models/{model_id}:generateContent"
        self._client = httpx.Client(
            transport=transport, timeout=timeout_seconds, follow_redirects=False
        )

    def close(self) -> None:
        self._client.close()

    # -- the request -----------------------------------------------------------------------

    def _body(self, request: ModelRequest) -> dict[str, Any]:
        contents: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        for message in request.messages:
            if message.role == "tool":
                response: dict[str, Any] = {
                    "name": message.tool_name,
                    "response": {"result": message.text},
                }
                if message.call_id:
                    response["id"] = message.call_id
                pending.append({"functionResponse": response})
                continue
            if pending:
                contents.append({"role": "user", "parts": pending})
                pending = []
            if message.role == "user":
                contents.append({"role": "user", "parts": [{"text": message.text}]})
            else:
                contents.append({"role": "model", "parts": self._model_parts(message)})
        if pending:
            contents.append({"role": "user", "parts": pending})
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": request.system}]},
            "contents": contents,
            "generationConfig": {"maxOutputTokens": self._max_output_tokens},
        }
        if self._temperature is not None:
            body["generationConfig"]["temperature"] = self._temperature
        if self._thinking_level is not None:
            body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": self._thinking_level}
        if request.tools and request.tools_allowed:
            # With the tools left out the model can only answer in text. (`mode: NONE` with the
            # declarations present was tried and the model still asked for a call.)
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "parametersJsonSchema": tool.parameters,
                        }
                        for tool in request.tools
                    ]
                }
            ]
        return body

    @staticmethod
    def _model_parts(message: Message) -> list[dict[str, Any]]:
        if isinstance(message.provider_data, list):
            return list(message.provider_data)  # exactly what the model sent, signatures included
        parts: list[dict[str, Any]] = []
        if message.text:
            parts.append({"text": message.text})
        for call in message.tool_calls:
            function_call: dict[str, Any] = {"name": call.name, "args": call.arguments}
            if call.call_id:
                function_call["id"] = call.call_id
            parts.append({"functionCall": function_call})
        return parts

    # -- the call --------------------------------------------------------------------------

    def generate(self, request: ModelRequest) -> ModelTurn:
        payload = json.dumps(self._body(request), ensure_ascii=False)
        estimate = len(payload) // CHARACTERS_PER_TOKEN + 1
        retries = 0
        while True:
            ticket = self._limiter.acquire(estimate)
            attempt = self._send(payload)
            if attempt.turn is not None:
                self._limiter.settle(ticket, attempt.turn.input_tokens + attempt.turn.output_tokens)
                return attempt.turn
            self._limiter.settle(ticket, 0)
            limits = self._limiter.limits
            if retries >= limits.retry_limit:
                raise HarnessError(attempt.failure)
            delay = attempt.delay
            if delay is None:
                delay = self._limiter.backoff_seconds(retries, self._rng)
            elif delay > limits.max_wait_seconds:
                raise HarnessError(attempt.failure)
            retries += 1
            log.warning(
                "the provider call failed (%s); retry %d of %d in %.1f s",
                attempt.failure,
                retries,
                limits.retry_limit,
                delay,
            )
            self._limiter.clock.sleep(delay)

    def _send(self, payload: str) -> _Attempt:
        """One HTTP attempt: its turn, or the failure class and the delay the provider asked for
        when it is to be tried again. Raises for what no retry mends."""
        try:
            response = self._client.post(
                self._url,
                content=payload.encode("utf-8"),
                headers={"x-goog-api-key": self._key, "content-type": "application/json"},
            )
        except httpx.TimeoutException:
            return _Attempt(failure="timeout")
        except httpx.HTTPError:
            return _Attempt(failure="provider_error")
        status = response.status_code
        if status == 200:
            try:
                return _Attempt(turn=_parse_turn(response.json()))
            except Exception:  # a body that is not what the API documents, however it fails
                return _Attempt(failure="provider_error")
        try:
            details = _error_details(response)
        except Exception:  # deeply nested or odd JSON: read as no details
            details = _Details()
        if status == 429:
            if details.daily_quota:
                raise DailyCapReached(None, None)
            return _Attempt(
                failure="provider_rate_limited",
                delay=details.retry_delay
                if details.retry_delay is not None
                else _retry_after(response),
            )
        if status >= 500:
            return _Attempt(failure="provider_error")
        if status in (401, 403) or details.key_rejected:
            raise SetupError(
                f"the provider refused the key of {KEY_VARIABLE} (HTTP {status}); check that the "
                "key is valid and may use the Gemini API"
            )
        if status == 404:
            raise SetupError(
                f"the model {self.model_id!r} was not found (HTTP 404); set a model id that the "
                "key can use in evals/agent.toml"
            )
        raise HarnessError("provider_error")


@dataclass(frozen=True)
class _Attempt:
    """The outcome of one HTTP attempt: a turn, or why there is none."""

    turn: ModelTurn | None = None
    failure: str = ""
    delay: float | None = None


# -- reading what the API sends ----------------------------------------------------------------


def _parse_turn(data: dict[str, Any]) -> ModelTurn:
    usage = data.get("usageMetadata") or {}
    input_tokens = int(usage.get("promptTokenCount") or 0)
    output_tokens = int(usage.get("candidatesTokenCount") or 0) + int(
        usage.get("thoughtsTokenCount") or 0
    )
    candidates = data.get("candidates") or []
    if not candidates:  # the prompt was blocked, or nothing came back
        return ModelTurn("", (), input_tokens, output_tokens, "blocked")
    candidate = candidates[0]
    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(
        p["text"] for p in parts if isinstance(p.get("text"), str) and not p.get("thought")
    )
    calls = tuple(
        ToolRequest(
            name=str(p["functionCall"]["name"]),
            arguments=dict(p["functionCall"].get("args") or {}),
            call_id=str(p["functionCall"].get("id") or ""),
        )
        for p in parts
        if isinstance(p.get("functionCall"), dict)
    )
    reason = str(candidate.get("finishReason") or "")
    finish: FinishReason
    if reason in BLOCKED:
        finish = "blocked"
    elif calls:
        finish = "tool_calls"
    elif reason == "MAX_TOKENS":
        finish = "length"
    elif reason in ("STOP", ""):
        finish = "stop"
    else:
        finish = "other"
    if finish == "blocked":
        text, calls = "", ()
    return ModelTurn(
        text, calls, input_tokens, output_tokens, finish, list(parts) if calls else None
    )


class _Details:
    def __init__(self) -> None:
        self.retry_delay: float | None = None
        self.daily_quota = False
        self.key_rejected = False


_DURATION = re.compile(r"(\d+(?:\.\d+)?)s")


def _error_details(response: httpx.Response) -> _Details:
    """What the error body says that the harness acts on. The body is read and dropped."""
    found = _Details()
    try:
        error = response.json().get("error") or {}
        for detail in error.get("details") or []:
            kind = str(detail.get("@type", ""))
            if kind.endswith("RetryInfo"):
                match = _DURATION.fullmatch(str(detail.get("retryDelay", "")))
                if match:
                    found.retry_delay = float(match.group(1))
            elif kind.endswith("QuotaFailure"):
                for violation in detail.get("violations") or []:
                    if "PerDay" in str(violation.get("quotaId", "")):
                        found.daily_quota = True
            elif kind.endswith("ErrorInfo"):
                if str(detail.get("reason", "")).startswith("API_KEY"):
                    found.key_rejected = True
    except Exception:  # an odd body is read as no details, whatever it raises
        pass
    return found


def _retry_after(response: httpx.Response) -> float | None:
    try:
        seconds = float(response.headers.get("retry-after", ""))
    except ValueError:
        return None
    return seconds if seconds >= 0 else None
