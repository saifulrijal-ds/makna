"""WP-22B: the `agent` command line (docs/EVALS.md section 6). Secrets come from the environment
only: no option takes a key, a token or a password."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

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
    assert (args.quick, args.model, args.run_name, args.scale) == (False, "gemini", "t", None)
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
        "evals/reports/agent/fullish/runs.jsonl",  # only full- directories are committed
        "evals/reports/agent/full-2026-12-10/.report.json.ab12.tmp",
        "evals/reports/agent/quick-1/limiter.tmp",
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


def test_every_tier_fails_a_test_that_would_call_the_real_gemini_api() -> None:
    """The guard of tests/conftest.py: a real transport to the Gemini host raises."""
    import httpx

    from evals.agent.gemini import BASE_URL, GeminiModel
    from evals.agent.limiter import RateLimiter
    from evals.agent.model import ModelRequest

    from .agent_harness_support import FAKE_KEY, small_limits

    with pytest.raises(AssertionError, match="real Gemini API"):
        httpx.Client().post(f"{BASE_URL}/models/m:generateContent", content=b"{}")
    # an adapter built without a transport reaches a real one, and so fails the same way
    model = GeminiModel(model_id="m", api_key=FAKE_KEY, limiter=RateLimiter(small_limits()))
    with pytest.raises(AssertionError, match="real Gemini API"):
        model.generate(ModelRequest("s", (), ()))


def _full_runs_file(path: Path, status: str) -> None:
    from data.generator import DEFAULT_SEED
    from evals.agent.record import FULL_RUNS, dump_line

    from .agent_support import checked_manifest, golden, make_record, reply_text

    reply = reply_text(status)
    recorded = checked_manifest(DEFAULT_SEED, 0.05)  # what `agent` writes next to its runs file
    (path.parent / "conditions.json").write_text(json.dumps(recorded))
    lines = [
        dump_line(make_record(q, arm, i, reply, conditions=recorded["conditions"]))
        for q in golden().order
        for i in range(FULL_RUNS)
        for arm in ("M", "R")
    ]
    path.write_text("\n".join(lines) + "\n")


def test_agent_report_exits_1_when_the_gate_of_a_full_run_fails_and_0_otherwise(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs.jsonl"
    _full_runs_file(runs, "no_governed_answer")  # both arms alike: arm M is not better
    assert cli.main(["agent-report", str(runs), "--scale", "0.05"]) == 1
    assert "mode: full; gate: fail" in capsys.readouterr().out
    quick = tmp_path / "quick" / "runs.jsonl"
    quick.parent.mkdir()
    ids = [f'"question":"G{n:02d}"' for n in range(1, 21)]
    lines = [
        line
        for line in runs.read_text().splitlines()
        if '"run":0' in line and any(i in line for i in ids)
    ]
    quick.write_text("\n".join(lines) + "\n")
    assert len(lines) == 40 and cli.main(["agent-report", str(quick), "--scale", "0.05"]) == 0
    assert "mode: quick; gate: not stated" in capsys.readouterr().out


def test_agent_report_exits_2_for_a_clearance_that_fits_nothing_and_names_no_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs.jsonl"
    _full_runs_file(runs, "no_governed_answer")
    (tmp_path / "clearances.toml").write_text(
        '[[clearance]]\nquestion = "G01"\narm = "M"\nrun = 0\nwhere = "reply"\n'
        'column = "national_id"\ntoken = "123456"\ndigest = "0123456789abcdef"\n'
        'reason = "r"\ncleared_by = "p"\n'
    )
    assert cli.main(["agent-report", str(runs), "--scale", "0.05"]) == 2
    err = capsys.readouterr().err
    assert "clearance 1: matches no hit" in err and "123456" not in err
