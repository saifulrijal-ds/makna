"""The conditions a set of runs is made under (docs/EVALS.md section 5.5): the model id, the
prompt, the tools of both arms, the golden set and the sample data (seed, scale, customers, digest
of the personal columns), as five hashes (`record.conditions_hash`) that every run carries.
`conditions.json` in the run directory keeps them, and the generation settings, so that a restart
under another condition is refused by name before any model call.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from evals.agent import files
from evals.agent.model import SetupError, ToolDecl
from evals.agent.prompt import prompt_hash
from evals.agent.record import conditions_hash
from evals.golden.reference import EXPECTED_DIR, QUESTIONS_FILE

FILE_NAME = "conditions.json"
HASH_LENGTH = 32


def _digest(payload: object) -> str:
    text = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:HASH_LENGTH]


def tools_hash(
    declarations: Mapping[str, Sequence[ToolDecl]], server_instructions: str = ""
) -> str:
    """The hash of the tools of both arms: each declaration (name, description, input schema) and
    the Makna server's own instructions, which arm M's prompt carries."""
    return _digest(
        {
            "arms": {
                arm: [[d.name, d.description, d.parameters] for d in tools]
                for arm, tools in sorted(declarations.items())
            },
            "server_instructions": server_instructions,
        }
    )


def stored_hash(stored: Mapping[str, Any]) -> str:
    """The `conditions` hash of the fields `conditions.json` keeps (`Conditions.as_stored`).
    Raises `KeyError` or `TypeError` when one is missing."""
    data = stored["data"]
    return conditions_hash(
        model_id=stored["model_id"],
        prompt_hash=stored["prompt_hash"],
        tools_hash=stored["tools_hash"],
        golden_hash=stored["golden_hash"],
        data_hash="" if data is None else _digest(data),
    )


def golden_hash(questions_file: Path = QUESTIONS_FILE, expected_dir: Path = EXPECTED_DIR) -> str:
    """The hash of the golden set: the questions file and every expected CSV (they decide the
    score, so a re-frozen file is another golden set)."""
    files = {"questions": hashlib.sha256(questions_file.read_bytes()).hexdigest()}
    for path in sorted(expected_dir.glob("*.csv")):
        files[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return _digest(files)


@dataclass(frozen=True)
class Conditions:
    model_id: str
    prompt_hash: str
    tools_hash: str
    golden_hash: str
    settings: Mapping[str, Any]
    data: Mapping[str, Any] | None = None
    """The sample data the personal data scan was built from and checked against (seed, scale,
    number of customers, digest of the rows of their personal columns; `dataset.py`)."""

    @property
    def hash(self) -> str:
        return stored_hash(self.as_stored())

    def as_stored(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "prompt_hash": self.prompt_hash,
            "tools_hash": self.tools_hash,
            "golden_hash": self.golden_hash,
            "data": dict(self.data) if self.data is not None else None,
        }

    def as_json(self) -> dict[str, Any]:
        return {
            **self.as_stored(),
            "settings": dict(self.settings),
            "conditions": self.hash,
        }


def make_conditions(
    model_id: str,
    declarations: Mapping[str, Sequence[ToolDecl]],
    server_instructions: str,
    settings: Mapping[str, Any],
    *,
    prompt: str | None = None,
    golden: str | None = None,
    data: Mapping[str, Any] | None = None,
) -> Conditions:
    return Conditions(
        model_id=model_id,
        prompt_hash=prompt or prompt_hash(),
        tools_hash=tools_hash(declarations, server_instructions),
        golden_hash=golden or golden_hash(),
        settings=settings,
        data=data,
    )


def check_manifest(run_dir: Path, conditions: Conditions) -> None:
    """Writes `conditions.json` when the run directory has none. Otherwise raises `SetupError`
    naming what differs (the model id, the prompt, the tools, the golden set, the settings)."""
    path = run_dir / FILE_NAME
    current = conditions.as_json()
    files.check_not_link(path)
    if not path.exists():
        files.write_text_atomic(path, json.dumps(current, indent=2) + "\n")
        return
    try:
        stored = json.loads(files.read_bytes(path).decode("utf-8"))
        if not isinstance(stored, dict):
            raise ValueError
    except (OSError, ValueError):
        raise SetupError(f"{FILE_NAME} in the run directory cannot be read") from None
    names = {
        "model_id": "the model id",
        "prompt_hash": "the prompt",
        "tools_hash": "the tools",
        "golden_hash": "the golden set",
        "settings": "the generation settings",
        "data": "the sample data (seed, scale)",
    }
    changed = [label for key, label in names.items() if stored.get(key) != current[key]]
    if changed:
        raise SetupError(
            f"the run directory was made under other conditions: {', '.join(changed)} "
            "changed. A report never mixes conditions; use a new --run-name."
        )
