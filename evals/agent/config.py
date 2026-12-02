"""`evals/agent.toml`: the model and the rate limits of the agent comparison (docs/EVALS.md
section 5.5). Holds no secret; the key comes from `GEMINI_API_KEY` only."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from evals.agent.limiter import Limits
from evals.agent.model import SetupError

CONFIG_FILE = Path(__file__).resolve().parents[1] / "agent.toml"
PROVIDERS = ("gemini",)


@dataclass(frozen=True)
class ModelConfig:
    provider: str
    id: str
    max_output_tokens: int
    timeout_seconds: float
    temperature: float | None = None
    thinking_level: str | None = None

    def settings(self) -> dict[str, Any]:
        """The generation settings that are part of a run's conditions (not the model id)."""
        return {
            "max_output_tokens": self.max_output_tokens,
            "temperature": self.temperature,
            "thinking_level": self.thinking_level,
        }


@dataclass(frozen=True)
class AgentConfig:
    model: ModelConfig
    limits: Limits


def _table(data: dict[str, Any], name: str, allowed: set[str]) -> dict[str, Any]:
    table = data.get(name, {})
    if not isinstance(table, dict):
        raise SetupError(f"agent.toml: [{name}] must be a table")
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise SetupError(f"agent.toml: [{name}] has an unknown setting: {unknown[0]}")
    return table


def parse_config(text: str) -> AgentConfig:
    """Raises `SetupError` naming the setting."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise SetupError("agent.toml is not valid TOML") from None
    extra = sorted(set(data) - {"model", "limits"})
    if extra:
        raise SetupError(f"agent.toml has an unknown table: {extra[0]}")
    model_keys = {
        "provider",
        "id",
        "max_output_tokens",
        "timeout_seconds",
        "temperature",
        "thinking_level",
    }
    model = _table(data, "model", model_keys)
    limit_keys = {
        "requests_per_minute",
        "tokens_per_minute",
        "requests_per_day",
        "retry_limit",
        "backoff_seconds",
        "max_backoff_seconds",
        "max_wait_seconds",
    }
    limits = _table(data, "limits", limit_keys)
    provider = model.get("provider", "gemini")
    if provider not in PROVIDERS:
        raise SetupError(f"agent.toml: [model] provider must be one of {', '.join(PROVIDERS)}")
    model_id = model.get("id")
    if not isinstance(model_id, str) or not model_id.strip():
        raise SetupError("agent.toml: [model] id is missing")
    if model_id.endswith("-latest"):
        raise SetupError(
            "agent.toml: [model] id must be a pinned model, not a -latest alias (a run's "
            "conditions must not change under it)"
        )
    try:
        config = AgentConfig(
            ModelConfig(
                provider=provider,
                id=model_id.strip(),
                max_output_tokens=int(model.get("max_output_tokens", 8192)),
                timeout_seconds=float(model.get("timeout_seconds", 120)),
                temperature=None if "temperature" not in model else float(model["temperature"]),
                thinking_level=model.get("thinking_level"),
            ),
            Limits(**{k: type(getattr(Limits, k))(v) for k, v in limits.items()}),
        )
    except (TypeError, ValueError):
        raise SetupError(
            "agent.toml: a setting has the wrong type or a value out of range"
        ) from None
    return config


def load_config(path: Path = CONFIG_FILE) -> AgentConfig:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise SetupError(f"cannot read {path.name} ({type(error).__name__})") from None
    return parse_config(text)
