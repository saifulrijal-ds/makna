"""WP-22B: the `agent` command line (docs/EVALS.md section 6). Secrets come from the environment
only: no option takes a key, a token or a password."""

from __future__ import annotations

import argparse

import pytest

from evals import cli


def agent_parser() -> argparse.ArgumentParser:
    commands = next(
        a for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction)
    )
    parser = commands.choices["agent"]
    assert isinstance(parser, argparse.ArgumentParser)
    return parser


def test_the_agent_command_is_registered_and_is_not_part_of_all() -> None:
    assert "agent" in cli.COMMANDS and cli.COMMANDS["agent"] is not cli.COMMANDS["all"]
    args = cli.build_parser().parse_args(["agent", "--run-name", "t"])
    assert (args.quick, args.model, args.run_name, args.scale) == (False, "gemini", "t", 1.0)
    quick = cli.build_parser().parse_args(
        ["agent", "--quick", "--run-name", "t", "--model", "fake"]
    )
    assert quick.quick is True and quick.model == "fake"


def test_a_run_name_is_required_and_the_model_is_one_of_two() -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["agent", "--quick"])
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["agent", "--run-name", "t", "--model", "other"])


def test_no_option_takes_a_key_a_token_or_a_password() -> None:
    options = {o for action in agent_parser()._actions for o in action.option_strings}
    assert {"--run-name", "--quick", "--model", "--config", "--reports-dir"} <= options
    assert not [
        o for o in options if any(w in o for w in ("key", "token", "password", "secret", "url"))
    ]
    for flag in ("--api-key", "--key", "--token", "--gemini-api-key"):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(["agent", "--run-name", "t", flag, "x"])


def test_the_report_command_takes_the_clearances_file() -> None:
    args = cli.build_parser().parse_args(["agent-report", "runs.jsonl", "--clearances", "c.toml"])
    assert args.clearances == "c.toml"
    assert cli.build_parser().parse_args(["agent-report", "runs.jsonl"]).clearances is None


def test_the_command_module_docstring_names_the_settings_and_the_exit_codes() -> None:
    assert cli.__doc__ is not None
    for word in ("agent", "GEMINI_API_KEY", "MAKNA_EVAL_TOKEN", "MAKNA_ENGINE_URL", "daily"):
        assert word in cli.__doc__


def test_git_keeps_quick_dry_and_test_runs_out_and_lets_a_full_run_in() -> None:
    import shutil
    import subprocess
    from pathlib import Path

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    root = Path(__file__).resolve().parents[2]

    def ignored(path: str) -> bool:
        done = subprocess.run(
            ["git", "check-ignore", "-q", path], cwd=root, capture_output=True, check=False
        )
        return done.returncode == 0

    assert ignored("evals/reports/2026-12-02/report.md")  # the other evals
    for path in (
        "evals/reports/agent/quick-1/runs.jsonl",
        "evals/reports/agent/dry/report.md",
        "evals/reports/agent/t/runs.jsonl",
        "evals/reports/agent/note.txt",
    ):
        assert ignored(path), path
    for path in (
        "evals/reports/agent/full-2026-12-10/runs.jsonl",
        "evals/reports/agent/full-2026-12-10/report.md",
        "evals/reports/agent/full-2026-12-10/report.json",
        "evals/reports/agent/full-2026-12-10/conditions.json",
        "evals/reports/agent/full-2026-12-10/clearances.toml",
    ):
        assert not ignored(path), path
    assert ignored("evals/reports/agent/full-2026-12-10/limiter.json")  # the day counter
