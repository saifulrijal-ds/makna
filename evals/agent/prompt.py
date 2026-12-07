"""The system prompt of the agent comparison (docs/EVALS.md section 5.1).

The text is `prompt.md`, committed beside this file. It has a common part and one tool section
for each arm; both arms get the common part word for word. `prompt_hash()` is the hash of the
file, recorded in every run (a change of one word is a change of the conditions of a run).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

PROMPT_FILE = Path(__file__).with_name("prompt.md")
TODAY = "2026-07-01"
"""The date every question is asked on (docs/EVALS.md section 1)."""
SECTION = re.compile(r"^=== (common|arm M|arm R) ===$", re.MULTILINE)
HASH_LENGTH = 32

FINAL_NOTICE = (
    "\n\nYou have used all your tool calls for this question. No tools are available now. "
    "Give your final reply, ending with the JSON object, without any tool call."
)
"""Appended to the system prompt of the last model call of a question (`loop.py`)."""
FINAL_TURN = (
    "You have used all your tool calls for this question. No tools are available now. "
    "Reply now in text, ending with the JSON object. Do not call a tool."
)
"""The text of the user turn that follows the last tool results, in the same last model call."""


def prompt_hash(path: Path = PROMPT_FILE) -> str:
    """The hash of the prompt file and of the two texts of the last model call. The last call is
    part of what the model is told, so a change of it is a change of the conditions of a run: a
    run directory made with another final turn cannot be resumed (`conditions.check_manifest`)."""
    parts = (path.read_bytes(), FINAL_NOTICE.encode("utf-8"), FINAL_TURN.encode("utf-8"))
    return hashlib.sha256(b"\0".join(parts)).hexdigest()[:HASH_LENGTH]


def sections(path: Path = PROMPT_FILE) -> dict[str, str]:
    """The three parts of the file by name: `common`, `arm M`, `arm R`."""
    text = path.read_text(encoding="utf-8")
    parts = SECTION.split(text)
    found = dict(zip(parts[1::2], (p.strip() for p in parts[2::2]), strict=True))
    if set(found) != {"common", "arm M", "arm R"}:
        raise ValueError(f"{path.name} must hold the sections common, arm M and arm R")
    return found


def system_prompt(arm: str, *, today: str = TODAY, server_instructions: str = "") -> str:
    """The system prompt of `arm`: the common part with today's date, then the arm's tool
    section. For arm M, the Makna server's own instructions follow (they come from the server, so
    they are part of the tools' hash and not of the prompt's)."""
    parts = sections()
    text = parts["common"].replace("{today}", today) + "\n\n" + parts[f"arm {arm}"]
    if arm == "M" and server_instructions.strip():
        text += "\n\nInstructions from the Makna server:\n" + server_instructions.strip()
    return text
