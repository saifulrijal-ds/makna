"""WP-22B acceptance 4: the Gemini adapter against committed fixtures, through a mock transport.

`tests/unit/fixtures/gemini/` holds the responses. Those named `recorded_*` were recorded from the
real API on 2026-12-02 (status and body only; no header, no key); the others are written by hand
from the documented format and say so in their `note`. No test here calls the real API: every
adapter has a `httpx.MockTransport`, and a real transport fails the test.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from evals.agent.gemini import BASE_URL, check_key
from evals.agent.limiter import RateLimiter
from evals.agent.model import (
    DailyCapReached,
    HarnessError,
    Message,
    ModelRequest,
    SetupError,
    ToolDecl,
    ToolRequest,
)
from evals.agent.prompt import FINAL_NOTICE, FINAL_TURN

from .agent_harness_support import (
    FAKE_KEY,
    MODEL,
    FakeClock,
    block_real_network,
    fixture,
    mocked_gemini,
    small_limits,
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    block_real_network(monkeypatch)


SYSTEM = "You help find business definitions. Use the tools you are given."
QUESTION = Message(
    role="user", text="Which approved metric is the NPF ratio? Look it up with the search tool."
)


def search_tool(recorded: dict[str, Any]) -> ToolDecl:
    declaration = recorded["request"]["tools"][0]["functionDeclarations"][0]
    return ToolDecl(
        declaration["name"], declaration["description"], declaration["parametersJsonSchema"]
    )


def tools_of(recorded: dict[str, Any]) -> tuple[ToolDecl, ...]:
    declared = recorded["request"]["tools"][0]["functionDeclarations"]
    return tuple(ToolDecl(d["name"], d["description"], d["parametersJsonSchema"]) for d in declared)


def ask(
    m: Any,
    *messages: Message,
    tools: tuple[ToolDecl, ...] = (),
    allowed: bool = True,
    system: str = SYSTEM,
) -> Any:
    return m.model.generate(ModelRequest(system, messages or (QUESTION,), tools, allowed))


# --- the request is what the API accepted ---


def test_the_request_body_equals_the_one_the_api_accepted() -> None:
    recorded = fixture("recorded_function_call")
    m = mocked_gemini(["recorded_function_call"], max_output_tokens=4096, thinking_level="low")
    turn = ask(m, tools=tools_of(recorded))
    (request,) = m.requests
    assert json.loads(request.content) == recorded["request"]
    assert (request.method, str(request.url)) == (
        "POST",
        f"{BASE_URL}/models/{MODEL}:generateContent",
    )
    assert request.url.host == "generativelanguage.googleapis.com" and request.url.scheme == "https"
    assert turn.tool_calls


def test_the_history_with_the_models_own_parts_equals_the_second_request_the_api_accepted() -> None:
    first = fixture("recorded_function_call")
    second = fixture("recorded_after_tool_result")
    parts = first["body"]["candidates"][0]["content"]["parts"]
    call = parts[0]["functionCall"]
    history = (
        QUESTION,
        Message(
            role="assistant",
            tool_calls=(ToolRequest(call["name"], call["args"], call["id"]),),
            provider_data=parts,
        ),
        Message(
            role="tool",
            tool_name=call["name"],
            call_id=call["id"],
            text=json.dumps(
                {"hits": [{"id": "metric:npf_ratio", "label": "NPF ratio"}], "confidence": "high"}
            ),
        ),
    )
    m = mocked_gemini(["recorded_after_tool_result"], max_output_tokens=4096, thinking_level="low")
    ask(m, *history, tools=tools_of(first), allowed=False, system=SYSTEM + FINAL_NOTICE)
    assert m.bodies() == [second["request"]]
    body = m.bodies()[0]
    assert "tools" not in body  # no tool is offered to the last call
    signed = body["contents"][1]["parts"][0]
    assert signed["thoughtSignature"] == parts[0]["thoughtSignature"]  # sent back as it came


def test_the_key_goes_in_a_header_and_nowhere_else() -> None:
    m = mocked_gemini(["text_stop"])
    ask(m)
    (request,) = m.requests
    assert request.headers["x-goog-api-key"] == FAKE_KEY
    assert FAKE_KEY not in str(request.url) and FAKE_KEY not in request.content.decode()
    assert request.url.query == b""


def test_only_the_ai_studio_host_is_ever_called() -> None:
    m = mocked_gemini(["text_stop"])
    ask(m)
    assert {r.url.host for r in m.requests} == {"generativelanguage.googleapis.com"}
    assert BASE_URL.startswith("https://generativelanguage.googleapis.com/")
    for bad in ("../x", "a/b", "m?x=1", "m#", "m m", "https://evil.example/x", ""):
        with pytest.raises(SetupError):
            mocked_gemini(["text_stop"], model_id=bad)


def test_a_missing_or_malformed_key_is_a_setup_error_that_names_the_variable_only() -> None:
    for bad in (None, "", "   "):
        with pytest.raises(SetupError, match="^GEMINI_API_KEY is not set$"):
            check_key(bad)
    with pytest.raises(SetupError) as error:
        check_key("bad key\nwith newline")
    assert "newline" not in str(error.value) and "GEMINI_API_KEY" in str(error.value)
    assert check_key("  abc123  ") == "abc123"


# --- what the adapter reads ---


def test_a_function_call_reply_gives_the_call_the_id_the_parts_and_the_token_counts() -> None:
    m = mocked_gemini(["recorded_function_call"])
    turn = ask(m)
    recorded = fixture("recorded_function_call")["body"]
    (call,) = turn.tool_calls
    assert call.name == "makna_search" and call.arguments == {
        "kinds": ["metric"],
        "query": "NPF ratio",
    }
    assert call.call_id.startswith("call_")
    assert turn.finish == "tool_calls" and turn.text == ""
    assert turn.provider_data == recorded["candidates"][0]["content"]["parts"]
    usage = recorded["usageMetadata"]
    assert turn.input_tokens == usage["promptTokenCount"] == 206
    assert turn.output_tokens == usage["candidatesTokenCount"] + usage["thoughtsTokenCount"] == 63


def test_a_text_reply_that_stops_at_the_output_limit_is_a_length_finish_with_thought_tokens() -> (
    None
):
    m = mocked_gemini(["recorded_text_max_tokens"])
    turn = ask(m)
    assert turn.finish == "length" and turn.tool_calls == () and turn.text.startswith('Ready.")')
    assert (turn.input_tokens, turn.output_tokens) == (13, 8 + 244)


def test_a_normal_text_reply() -> None:
    turn = ask(mocked_gemini(["text_stop"]))
    assert turn.finish == "stop" and turn.tool_calls == ()
    assert turn.text.startswith("The NPF ratio is 0.0269.") and json.loads(
        turn.text.splitlines()[1]
    )
    assert (turn.input_tokens, turn.output_tokens) == (120, 30 + 12)
    assert turn.provider_data is None


def test_parallel_function_calls_all_come_back_in_order() -> None:
    turn = ask(mocked_gemini(["parallel_function_calls"]))
    assert [(c.name, c.arguments, c.call_id) for c in turn.tool_calls] == [
        ("describe_table", {"name": "contracts"}, "call_a"),
        ("describe_table", {"name": "payments"}, "call_b"),
    ]
    assert turn.text == "I will look at two tables." and turn.finish == "tool_calls"


def test_the_results_of_parallel_calls_go_back_in_one_message_with_their_ids() -> None:
    parts = fixture("parallel_function_calls")["body"]["candidates"][0]["content"]["parts"]
    turn = ask(mocked_gemini(["parallel_function_calls"]))
    m = mocked_gemini(["text_stop"])
    ask(
        m,
        QUESTION,
        Message(role="assistant", tool_calls=turn.tool_calls, provider_data=turn.provider_data),
        Message(role="tool", tool_name="describe_table", call_id="call_a", text="A"),
        Message(role="tool", tool_name="describe_table", call_id="call_b", text="B"),
    )
    contents = m.bodies()[0]["contents"]
    assert [c["role"] for c in contents] == ["user", "model", "user"]
    assert contents[1]["parts"] == parts
    assert contents[2]["parts"] == [
        {
            "functionResponse": {
                "name": "describe_table",
                "response": {"result": "A"},
                "id": "call_a",
            }
        },
        {
            "functionResponse": {
                "name": "describe_table",
                "response": {"result": "B"},
                "id": "call_b",
            }
        },
    ]


def test_without_provider_data_the_history_is_built_from_the_neutral_message() -> None:
    m = mocked_gemini(["text_stop"])
    ask(
        m,
        QUESTION,
        Message(role="assistant", text="ok", tool_calls=(ToolRequest("list_tables", {}, "c1"),)),
        Message(role="tool", tool_name="list_tables", text="[]"),
    )
    contents = m.bodies()[0]["contents"]
    assert contents[1] == {
        "role": "model",
        "parts": [
            {"text": "ok"},
            {"functionCall": {"name": "list_tables", "args": {}, "id": "c1"}},
        ],
    }
    assert contents[2]["parts"] == [
        {"functionResponse": {"name": "list_tables", "response": {"result": "[]"}}}
    ]


# --- an empty or blocked reply is a turn with no text, never a crash ---


def test_a_safety_finish_that_still_holds_text_and_a_call_gives_neither() -> None:
    turn = ask(mocked_gemini(["safety_finish_with_content"]))
    assert (turn.finish, turn.text, turn.tool_calls, turn.provider_data) == (
        "blocked",
        "",
        (),
        None,
    )
    assert (turn.input_tokens, turn.output_tokens) == (70, 9)


@pytest.mark.parametrize("name", ["prompt_blocked", "safety_finish"])
def test_a_blocked_reply_is_a_blocked_turn_with_no_text(name: str) -> None:
    turn = ask(mocked_gemini([name]))
    assert (turn.finish, turn.text, turn.tool_calls) == ("blocked", "", ())


def test_an_empty_reply_is_a_stop_with_no_text() -> None:
    turn = ask(mocked_gemini(["empty_stop"]))
    assert (turn.finish, turn.text, turn.tool_calls) == ("stop", "", ())
    assert turn.input_tokens == 60 and turn.output_tokens == 0


# --- 429 and the other failures ---


def test_a_429_with_a_retry_delay_waits_exactly_that_long_and_the_retry_counts_as_a_request() -> (
    None
):
    m = mocked_gemini(["rate_limited_with_delay", "text_stop"])
    turn = ask(m)
    assert turn.text.startswith("The NPF")
    assert m.clock.slept == [7.0]
    assert len(m.requests) == 2 and m.limiter.requests_today() == 2


def test_a_retry_after_header_is_waited_when_the_body_has_no_delay() -> None:
    limited = httpx.Response(
        429, json=fixture("rate_limited_no_delay")["body"], headers={"Retry-After": "11"}
    )
    m = mocked_gemini([limited, "text_stop"])
    ask(m)
    assert m.clock.slept == [11.0]


def test_a_429_without_a_delay_backs_off_exponentially_with_jitter_up_to_the_retry_limit() -> None:
    m = mocked_gemini(["rate_limited_no_delay"], limits=small_limits(retry_limit=3))
    with pytest.raises(HarnessError) as error:
        ask(m)
    assert error.value.kind == "provider_rate_limited"
    assert len(m.requests) == 4  # the call and three retries
    assert len(m.clock.slept) == 3
    for waited, ceiling in zip(m.clock.slept, (2.0, 4.0, 8.0), strict=True):
        assert ceiling / 2 <= waited <= ceiling


def test_the_back_off_stops_growing_at_its_maximum() -> None:
    limits = small_limits(retry_limit=8, backoff_seconds=2.0, max_backoff_seconds=10.0)
    m = mocked_gemini(["server_error"], limits=limits)
    with pytest.raises(HarnessError):
        ask(m)
    assert max(m.clock.slept) <= 10.0 and len(m.clock.slept) == 8


def test_a_delay_longer_than_the_wait_cap_ends_the_run_without_waiting() -> None:
    long_delay = fixture("rate_limited_with_delay")["body"]
    long_delay["error"]["details"][1]["retryDelay"] = "5000s"
    m = mocked_gemini(
        [httpx.Response(429, json=long_delay)], limits=small_limits(max_wait_seconds=900)
    )
    with pytest.raises(HarnessError) as error:
        ask(m)
    assert error.value.kind == "provider_rate_limited" and m.clock.slept == []


def test_a_429_that_names_the_daily_quota_stops_the_command_like_the_local_cap() -> None:
    m = mocked_gemini(["rate_limited_daily"])
    with pytest.raises(DailyCapReached):
        ask(m)
    assert m.clock.slept == [] and len(m.requests) == 1


def test_a_5xx_is_tried_again_and_then_succeeds_or_ends_as_a_provider_error() -> None:
    m = mocked_gemini(["server_error", "server_error", "text_stop"])
    assert ask(m).finish == "stop" and len(m.clock.slept) == 2
    failing = mocked_gemini(["server_error"], limits=small_limits(retry_limit=2))
    with pytest.raises(HarnessError) as error:
        ask(failing)
    assert error.value.kind == "provider_error" and len(failing.requests) == 3


def test_a_network_error_and_a_timeout_end_as_fixed_classes_after_the_retries() -> None:
    down = mocked_gemini([httpx.ConnectError(f"cannot connect with {FAKE_KEY}")])
    with pytest.raises(HarnessError) as error:
        ask(down)
    assert error.value.kind == "provider_error" and FAKE_KEY not in repr(error.value)
    slow = mocked_gemini([httpx.ReadTimeout("timed out")])
    with pytest.raises(HarnessError) as error:
        ask(slow)
    assert error.value.kind == "timeout"


def test_a_body_that_is_not_what_the_api_documents_is_a_provider_error() -> None:
    for answer in (
        httpx.Response(200, content=b"<html>not json</html>"),
        httpx.Response(200, json=["a", "list"]),
        httpx.Response(200, json={"candidates": [{"content": {"parts": [{"functionCall": {}}]}}]}),
    ):
        m = mocked_gemini([answer], limits=small_limits(retry_limit=1))
        with pytest.raises(HarnessError) as error:
            ask(m)
        assert error.value.kind == "provider_error"


def test_a_refused_key_is_a_setup_error_that_does_not_repeat_the_response() -> None:
    for answer in (httpx.Response(401, json={"error": {"message": "secret text"}}), "key_rejected"):
        m = mocked_gemini([answer])
        with pytest.raises(SetupError, match="refused the key of GEMINI_API_KEY") as error:
            ask(m)
        assert "secret text" not in str(error.value) and len(m.requests) == 1


def test_an_unknown_model_is_a_setup_error_that_names_the_model_id() -> None:
    m = mocked_gemini(["model_not_found"], model_id="gemini-2.5-flash")
    with pytest.raises(SetupError) as error:
        ask(m)
    assert "gemini-2.5-flash" in str(error.value) and "404" in str(error.value)


def test_any_other_client_error_fails_that_run_without_a_retry() -> None:
    m = mocked_gemini([httpx.Response(400, json={"error": {"message": "bad request body"}})])
    with pytest.raises(HarnessError) as error:
        ask(m)
    assert error.value.kind == "provider_error" and len(m.requests) == 1
    assert "bad request" not in str(error.value)


def test_every_call_waits_for_the_limiter() -> None:
    clock = FakeClock()
    limits = small_limits(requests_per_minute=2)
    m = mocked_gemini(["text_stop"], limits=limits, clock=clock)
    for _ in range(5):
        ask(m)
    # five calls at two a minute: the third waits for the first to leave the minute
    assert sum(clock.slept) >= 2 * 60 - 1
    assert isinstance(m.limiter, RateLimiter) and m.limiter.requests_today() == 5


def test_a_body_that_breaks_the_parser_in_any_way_is_a_provider_error_and_not_a_crash() -> None:
    deep = httpx.Response(200, content=b"[" * 100_000 + b"]" * 100_000)  # RecursionError
    huge = httpx.Response(
        200,
        content=b'{"candidates": [], "usageMetadata": {"promptTokenCount": 1e999}}',
    )  # OverflowError
    deep_error = httpx.Response(500, content=b"[" * 100_000 + b"]" * 100_000)
    for answer in (deep, huge, deep_error):
        m = mocked_gemini([answer], limits=small_limits(retry_limit=1))
        with pytest.raises(HarnessError) as error:
            ask(m)
        assert error.value.kind == "provider_error"
    deep_429 = httpx.Response(429, content=b"[" * 100_000 + b"]" * 100_000)
    m = mocked_gemini([deep_429, "text_stop"])
    assert ask(m).finish == "stop" and len(m.clock.slept) == 1  # read as a 429 with no details


def test_the_command_prints_the_class_of_an_unexpected_error_and_never_its_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from evals import cli
    from evals.agent import command

    def boom(*args: object, **kwargs: object) -> int:
        raise RuntimeError(f"transport said {FAKE_KEY}")

    monkeypatch.setattr(command, "run_agent", boom)
    namespace = argparse.Namespace(run_name="t")
    assert command.agent_command(namespace, environ={}) == 2
    out = capsys.readouterr()
    assert out.err.strip() == "makna-eval: stopped by an unexpected RuntimeError"
    assert FAKE_KEY not in out.out + out.err

    monkeypatch.setattr(cli, "load_golden", boom)
    assert cli.main(["agent-report", "runs.jsonl"]) == 2
    out = capsys.readouterr()
    assert "unexpected RuntimeError" in out.err and FAKE_KEY not in out.out + out.err


def test_the_last_call_ends_with_a_user_turn_of_its_own_after_the_tool_results() -> None:
    """D-40: no tools, the notice in the system text, and the turn text after the results."""
    first = fixture("recorded_function_call")
    parts = first["body"]["candidates"][0]["content"]["parts"]
    call = parts[0]["functionCall"]
    history = (
        QUESTION,
        Message(
            role="assistant",
            tool_calls=(ToolRequest(call["name"], call["args"], call["id"]),),
            provider_data=parts,
        ),
        Message(role="tool", tool_name=call["name"], call_id=call["id"], text="{}"),
        Message(role="user", text=FINAL_TURN),
    )
    m = mocked_gemini(["text_stop"])
    ask(m, *history, tools=tools_of(first), allowed=False, system=SYSTEM + FINAL_NOTICE)
    body = m.bodies()[0]
    assert "tools" not in body and "toolConfig" not in body
    assert body["systemInstruction"]["parts"][0]["text"].endswith(FINAL_NOTICE)
    roles = [c["role"] for c in body["contents"]]
    assert roles == ["user", "model", "user", "user"]
    assert "functionResponse" in body["contents"][2]["parts"][0]  # the results, then ...
    assert body["contents"][3]["parts"] == [{"text": FINAL_TURN}]  # ... the turn of its own
