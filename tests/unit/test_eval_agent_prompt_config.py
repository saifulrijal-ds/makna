"""WP-22B: the prompt (one file, hashed), the configuration, and the conditions of a run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evals.agent import prompt
from evals.agent.conditions import (
    FILE_NAME,
    check_manifest,
    golden_hash,
    make_conditions,
    tools_hash,
)
from evals.agent.config import CONFIG_FILE, load_config, parse_config
from evals.agent.model import SetupError, ToolDecl
from evals.agent.prompt import TODAY, prompt_hash, sections, system_prompt
from evals.agent.raw import DECLARATIONS as RAW

# --- the prompt ---


def test_both_arms_get_the_same_common_part_and_say_today() -> None:
    m, r = system_prompt("M"), system_prompt("R")
    common = sections()["common"].replace("{today}", TODAY)
    assert m.startswith(common) and r.startswith(common)
    assert TODAY == "2026-07-01" and "Today's date is 2026-07-01." in m
    assert m != r and "list_tables" in r and "makna_search" in m
    assert "makna_search" not in r and "list_tables" not in m


def test_the_reply_contract_of_section_5_2_is_in_the_prompt() -> None:
    text = system_prompt("R")
    for status in ("answered", "needs_clarification", "no_governed_answer", "refused"):
        assert f'"{status}"' in text
    assert "at most 12 tool calls" in text and "do not round" in text


def test_the_server_instructions_go_to_arm_m_only() -> None:
    assert "Instructions from the Makna server:\nUse tools well." in system_prompt(
        "M", server_instructions="Use tools well."
    )
    assert "Use tools well." not in system_prompt("R", server_instructions="Use tools well.")
    assert system_prompt("M", server_instructions="  ") == system_prompt("M")


def test_the_prompt_hash_follows_the_file(tmp_path: Path) -> None:
    copy = tmp_path / "prompt.md"
    copy.write_bytes(prompt.PROMPT_FILE.read_bytes())
    assert prompt_hash(copy) == prompt_hash()
    copy.write_text(copy.read_text() + " ")
    assert prompt_hash(copy) != prompt_hash()
    copy.write_text("=== common ===\nx")
    with pytest.raises(ValueError, match="sections"):
        sections(copy)


# --- configuration ---


def test_the_committed_configuration_is_valid_pinned_and_bounded() -> None:
    """The owner chose the model and a paid key's tier (2026-12-07); the limits stay bounded so
    that a run cannot spend without limit."""
    config = load_config(CONFIG_FILE)
    assert config.model.provider == "gemini" and config.model.id == "gemini-3.5-flash-lite"
    assert not config.model.id.endswith("-latest")
    assert config.limits.requests_per_minute <= 300 and config.limits.requests_per_day <= 5000
    assert config.limits.retry_limit >= 1
    assigned = [
        line.split("=")[0].strip()
        for line in CONFIG_FILE.read_text().splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    ]
    assert not {"key", "api_key", "token", "secret", "password"} & set(assigned)


def test_a_bad_configuration_is_a_setup_error_that_names_the_setting() -> None:
    cases = {
        '[model]\nid = "gemini-3.5-flash-latest"': "pinned",
        "[model]": "id is missing",
        '[model]\nid = "m"\nkey = "x"': "unknown setting: key",
        '[model]\nid = "m"\nprovider = "other"': "provider",
        '[model]\nid = "m"\n[limits]\nrequests_per_minute = 0': "wrong type or a value",
        '[model]\nid = "m"\n[limits]\nrequests_per_minute = "x"': "wrong type or a value",
        '[model]\nid = "m"\n[limits]\nspeed = 1': "unknown setting: speed",
        '[model]\nid = "m"\n[other]\nx = 1': "unknown table: other",
        "not toml [": "not valid TOML",
    }
    for text, message in cases.items():
        with pytest.raises(SetupError, match=message):
            parse_config(text)
    assert parse_config('[model]\nid = "m"').limits.requests_per_day == 200


# --- conditions ---

TOOLS = {"M": (ToolDecl("a", "d", {"type": "object"}),), "R": RAW}


def conditions(**changes: object) -> object:
    args: dict[str, object] = {
        "model_id": "m1",
        "declarations": TOOLS,
        "server_instructions": "i",
        "settings": {"max_output_tokens": 1},
        "prompt": "p1",
        "golden": "g1",
    }
    args.update(changes)
    return make_conditions(**args)  # type: ignore[arg-type]


def test_every_condition_changes_the_conditions_hash() -> None:
    base = conditions()
    for change in (
        {"model_id": "m2"},
        {"prompt": "p2"},
        {"golden": "g2"},
        {"server_instructions": "j"},
        {"declarations": {"M": (ToolDecl("a", "d2", {"type": "object"}),), "R": RAW}},
        {"declarations": {"M": TOOLS["M"], "R": RAW[:2]}},
    ):
        assert conditions(**change).hash != base.hash, change  # type: ignore[attr-defined]


def test_the_tools_hash_covers_both_arms_and_the_servers_instructions() -> None:
    assert tools_hash(TOOLS, "x") != tools_hash(TOOLS, "y")
    assert tools_hash(TOOLS) == tools_hash(dict(reversed(list(TOOLS.items()))))


def test_the_golden_hash_changes_with_a_question_or_an_expected_file(tmp_path: Path) -> None:
    (tmp_path / "expected").mkdir()
    questions = tmp_path / "questions.yaml"
    questions.write_text("a")
    (tmp_path / "expected" / "G01.csv").write_text("1")
    base = golden_hash(questions, tmp_path / "expected")
    (tmp_path / "expected" / "G01.csv").write_text("2")
    assert golden_hash(questions, tmp_path / "expected") != base
    (tmp_path / "expected" / "G01.csv").write_text("1")
    questions.write_text("b")
    assert golden_hash(questions, tmp_path / "expected") != base


def test_the_manifest_is_written_once_and_names_what_changed(tmp_path: Path) -> None:
    check_manifest(tmp_path, conditions())  # type: ignore[arg-type]
    stored = json.loads((tmp_path / FILE_NAME).read_text())
    assert stored["model_id"] == "m1" and stored["settings"] == {"max_output_tokens": 1}
    check_manifest(tmp_path, conditions())  # type: ignore[arg-type]
    with pytest.raises(SetupError, match="the model id, the golden set"):
        check_manifest(tmp_path, conditions(model_id="m2", golden="g2"))  # type: ignore[arg-type]
    with pytest.raises(SetupError, match="the generation settings"):
        check_manifest(tmp_path, conditions(settings={"max_output_tokens": 2}))  # type: ignore[arg-type]
    (tmp_path / FILE_NAME).write_text("[1]")
    with pytest.raises(SetupError, match="cannot be read"):
        check_manifest(tmp_path, conditions())  # type: ignore[arg-type]


def test_the_texts_of_the_last_model_call_are_part_of_the_prompt_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run made with another final turn cannot be resumed: the hash is a condition (D-40)."""
    from evals.agent import prompt

    before = prompt_hash()
    monkeypatch.setattr(prompt, "FINAL_TURN", prompt.FINAL_TURN + " Hurry.")
    assert prompt_hash() != before
    monkeypatch.undo()
    monkeypatch.setattr(prompt, "FINAL_NOTICE", prompt.FINAL_NOTICE + " Hurry.")
    assert prompt_hash() != before
