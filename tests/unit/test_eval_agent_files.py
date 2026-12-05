"""WP-22B safety review M3: a link in the run directory is never followed, the runs file is
validated before it is cut, and state files and reports are replaced through a temporary file."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from evals.agent import files
from evals.agent.clearances import load_clearances
from evals.agent.fake import ScriptedModel
from evals.agent.limiter import RateLimiter
from evals.agent.model import SetupError
from evals.agent.record import read_runs
from evals.agent.report import report_from_runs_file
from evals.agent.runner import RUNS_FILE, run_all

from .agent_harness_support import FakeClock, small_limits
from .agent_support import golden, small_scan
from .test_eval_agent_runner import arms, cond

pytestmark = pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symbolic links")


def victim(tmp_path: Path, text: str = "line one\nimportant last line without newline") -> Path:
    path = tmp_path / "victim.txt"
    path.write_text(text)
    return path


def run(directory: Path) -> None:
    run_all(directory, golden(), ScriptedModel(), arms(), cond(), quick=True)


def test_a_link_at_the_runs_file_is_refused_and_its_target_is_not_cut(tmp_path: Path) -> None:
    target = victim(tmp_path)
    directory = tmp_path / "run"
    directory.mkdir()
    (directory / RUNS_FILE).symlink_to(target)
    model = ScriptedModel()
    with pytest.raises(SetupError, match="runs.jsonl in the run directory is a link"):
        run_all(directory, golden(), model, arms(), cond(), quick=True)
    assert target.read_text() == "line one\nimportant last line without newline"
    assert model.requests == []


def test_a_dangling_link_at_the_runs_file_or_the_manifest_is_refused_and_creates_nothing(
    tmp_path: Path,
) -> None:
    for name in (RUNS_FILE, "conditions.json", "limiter.json"):
        directory = tmp_path / name.replace(".", "-")
        directory.mkdir()
        gone = tmp_path / f"created-by-{name}"
        (directory / name).symlink_to(gone)
        with pytest.raises(SetupError, match="is a link"):
            if name == "limiter.json":
                RateLimiter(small_limits(), state_path=directory / name, clock=FakeClock())
            else:
                run(directory)
        assert not gone.exists(), name


def test_a_run_directory_that_is_a_link_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(SetupError, match="is a link"):
        run(link)
    assert list(real.iterdir()) == []


def test_reports_and_clearances_are_not_written_or_read_through_a_link(tmp_path: Path) -> None:
    run(tmp_path / "run")
    directory = tmp_path / "run"
    other = victim(tmp_path, "do not touch")
    (directory / "report.md").symlink_to(other)
    with pytest.raises(SetupError, match="report.md in the run directory is a link"):
        report_from_runs_file(directory / RUNS_FILE, golden(), small_scan())
    assert other.read_text() == "do not touch"
    (directory / "report.md").unlink()
    (directory / "clearances.toml").symlink_to(other)
    with pytest.raises(SetupError, match="clearances.toml"):
        load_clearances(directory / "clearances.toml")
    with pytest.raises(SetupError, match="is a link"):
        read_runs(_link_to(directory / "copy.jsonl", directory / RUNS_FILE))


def _link_to(link: Path, target: Path) -> Path:
    link.symlink_to(target)
    return link


def test_the_runs_file_is_validated_before_it_is_cut_back(tmp_path: Path) -> None:
    run(tmp_path)
    path = tmp_path / RUNS_FILE
    lines = path.read_bytes().splitlines(keepends=True)
    broken = b"".join(lines[:3]) + b'{"not": "a run"}\n' + lines[3][:50]  # bad line, then a cut
    path.write_bytes(broken)
    with pytest.raises(SetupError, match="cannot be resumed"):
        run(tmp_path)
    assert path.read_bytes() == broken  # nothing was cut, nothing written


def test_files_are_replaced_through_a_temporary_file_and_nothing_is_left_behind(
    tmp_path: Path,
) -> None:
    target = tmp_path / "state.json"
    files.write_text_atomic(target, "one")
    files.write_text_atomic(target, "two")
    assert target.read_text() == "two" and sorted(p.name for p in tmp_path.iterdir()) == [
        "state.json"
    ]
    # a failed write leaves the old file and no temporary file
    with pytest.raises(TypeError):
        files.write_atomic(target, "not bytes")  # type: ignore[arg-type]
    assert target.read_text() == "two" and [p.name for p in tmp_path.iterdir()] == ["state.json"]
    run(tmp_path / "run")
    report_from_runs_file(tmp_path / "run" / RUNS_FILE, golden(), small_scan())
    assert not [p for p in (tmp_path / "run").iterdir() if p.name.endswith(".tmp")]


def test_append_follows_no_link_and_creates_a_plain_file(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    files.append_line(path, b"x\n")
    files.append_line(path, b"y\n")
    assert path.read_bytes() == b"x\ny\n"
    path.unlink()
    path.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(SetupError):
        files.append_line(path, b"z\n")
    assert not (tmp_path / "elsewhere").exists()


def test_a_link_anywhere_under_the_reports_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`evals/reports/agent` itself, or the run directory, may be a link to somewhere else."""
    reports = tmp_path / "reports"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    reports.mkdir()
    monkeypatch.setattr(files, "REPORTS_ROOT", reports)
    run_file = reports / "agent" / "full-1" / RUNS_FILE
    (reports / "agent").symlink_to(elsewhere)  # the whole `agent` directory is a link
    with pytest.raises(SetupError, match="is a link"):
        files.check_not_link(run_file)
    with pytest.raises(SetupError, match="is a link"):
        files.write_text_atomic(run_file, "x")
    with pytest.raises(SetupError, match="is a link"):
        files.append_line(run_file, b"x\n")
    assert list(elsewhere.iterdir()) == []
    (reports / "agent").unlink()
    (reports / "agent").mkdir()
    (reports / "agent" / "full-1").symlink_to(elsewhere)  # the run directory is a link
    with pytest.raises(SetupError, match="is a link"):
        files.check_not_link(run_file)
    (reports / "agent" / "full-1").unlink()
    files.write_text_atomic(run_file, "x")  # plain directories: fine
    assert run_file.read_text() == "x"
    reports.rename(tmp_path / "moved")  # `reports` itself a link
    reports.symlink_to(tmp_path / "moved")
    with pytest.raises(SetupError, match="is a link"):
        files.check_not_link(run_file)


def test_the_agent_command_refuses_a_linked_reports_directory_before_anything_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from evals import cli

    reports = tmp_path / "reports"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    reports.mkdir()
    (reports / "agent").symlink_to(elsewhere)
    monkeypatch.setattr(files, "REPORTS_ROOT", reports)
    monkeypatch.setattr("evals.agent.command.REPORTS_DIR", reports / "agent")
    assert cli.main(["agent", "--model", "fake", "--quick", "--run-name", "linked"]) == 2
    assert "is a link" in capsys.readouterr().err
    assert list(elsewhere.iterdir()) == []


def test_the_reports_directory_of_the_option_may_not_be_a_link_either(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from evals import cli

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "reports").symlink_to(elsewhere)
    args = ["agent", "--model", "fake", "--quick", "--run-name", "r"]
    assert cli.main([*args, "--reports-dir", str(tmp_path / "reports")]) == 2
    assert "reports on the way to the run directory is a link" in capsys.readouterr().err
    assert list(elsewhere.iterdir()) == []


def test_a_linked_reports_root_is_refused_whatever_path_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The safety re-review of fix round 3, G1: a path given through a linked checkout does not
    lie under `REPORTS_ROOT` by its text, so `evals/reports` and `evals/reports/agent` are
    checked whatever the path."""
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "agent").mkdir(parents=True)
    reports = tmp_path / "repo" / "reports"
    reports.parent.mkdir()
    monkeypatch.setattr(files, "REPORTS_ROOT", reports)
    run_file = tmp_path / "alias" / "reports" / "agent" / "r" / RUNS_FILE
    reports.symlink_to(elsewhere)
    with pytest.raises(SetupError, match="reports on the way to the run directory is a link"):
        files.write_text_atomic(run_file, "x")
    reports.unlink()
    reports.mkdir()
    (reports / "agent").symlink_to(elsewhere / "agent")
    with pytest.raises(SetupError, match="agent on the way to the run directory is a link"):
        files.check_not_link(run_file)
    assert list((elsewhere / "agent").iterdir()) == []
