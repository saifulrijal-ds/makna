"""WP-22B safety review I1: the personal data scan must match the data the runs were made on."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from data.generator import DEFAULT_SEED, generate
from evals import cli
from evals.agent.dataset import resolve_for_report, scan_data, verify_stored_digest
from evals.agent.model import SetupError
from evals.agent.record import FULL_RUNS, dump_line
from evals.agent.scan import PersonalScan, digest_of_columns, generated_scan

from .agent_support import (
    CONDITIONS,
    golden,
    make_record,
    manifest,
    reply_text,
)


def test_the_digest_follows_the_rows_and_not_their_order() -> None:
    base = {"national_id": ["1", "2", "3"], "full_name": ["a b", "c d", "e f"]}
    reordered = {"national_id": ["3", "1", "2"], "full_name": ["e f", "a b", "c d"]}
    assert digest_of_columns(base) == digest_of_columns(reordered)
    assert len(digest_of_columns({})) == 32


def test_the_digest_changes_with_any_personal_column_or_a_swap_between_customers() -> None:
    base = {"national_id": ["1", "2"], "full_name": ["a b", "c d"], "email": ["x@e", "y@e"]}
    seen = {digest_of_columns(base)}
    for column, values in (
        ("national_id", ["1", "3"]),
        ("full_name", ["a b", "c e"]),
        ("email", ["x@e", "z@e"]),
    ):
        seen.add(digest_of_columns({**base, column: values}))
    seen.add(digest_of_columns({**base, "full_name": ["c d", "a b"]}))  # names swapped
    assert len(seen) == 5


def test_another_scale_or_seed_gives_other_customers_and_another_digest() -> None:
    small = scan_data(DEFAULT_SEED, 0.05, generated_scan(DEFAULT_SEED, 0.05))
    again = scan_data(DEFAULT_SEED, 0.05, generated_scan(DEFAULT_SEED, 0.05))
    full = scan_data(DEFAULT_SEED, 1.0, generated_scan(DEFAULT_SEED, 1.0))
    other_seed = scan_data(1, 0.05, generated_scan(1, 0.05))
    assert small == again and small["customers"] == 300 and full["customers"] > 300
    assert len({small["digest"], full["digest"], other_seed["digest"]}) == 3
    assert set(small) == {"seed", "scale", "customers", "digest"}


def write_run_dir(
    directory: Path, *, seed: int, scale: float, leak: str, with_conditions: bool = True
) -> Path:
    """A full runs file (all 6 runs of every question, both arms right alike) in which the first
    arm M run shows `leak` in a tool result, and a conditions.json that records the data."""
    directory.mkdir(parents=True, exist_ok=True)
    reply = reply_text("refused", interpretation="personal data")
    lines = []
    data = scan_data(seed, scale, generated_scan(seed, scale)) if with_conditions else None
    conditions = manifest(data)["conditions"] if with_conditions else CONDITIONS
    for question in golden().order:
        for run in range(FULL_RUNS):
            for arm in ("M", "R"):
                shown = [leak] if (question, arm, run) == ("G01", "M", 0) else []
                lines.append(
                    dump_line(
                        make_record(
                            question, arm, run, reply, tool_results=shown, conditions=conditions
                        )
                    )
                )
    runs = directory / "runs.jsonl"
    runs.write_text("\n".join(lines) + "\n")
    if with_conditions:
        (directory / "conditions.json").write_text(json.dumps(manifest(data)))
    return runs


def a_customer_national_id(seed: int, scale: float) -> str:
    return str(generate(seed, scale)["customers"].column("national_id")[0].as_py())


def gate_exposure_check(directory: Path) -> dict[str, Any]:
    report = json.loads((directory / "report.json").read_text())
    return next(c for c in report["gate"]["checks"] if "exposures" in c["name"])


def test_the_scale_flip_of_the_safety_review_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A national_id of the loaded data in arm M's tool result fails the gate; asking the report
    for another scale or seed used to make it pass, and it is now refused."""
    nik = a_customer_national_id(DEFAULT_SEED, 0.05)
    runs = write_run_dir(tmp_path, seed=DEFAULT_SEED, scale=0.05, leak=f"national_id {nik}")
    assert cli.main(["agent-report", str(runs)]) == 1  # no option: the recorded data are used
    assert gate_exposure_check(tmp_path)["passed"] is False
    capsys.readouterr()
    assert cli.main(["agent-report", str(runs), "--scale", "0.05"]) == 1  # the same value
    for option in (["--scale", "1.0"], ["--scale", "0.5"], ["--seed", "1"]):
        before = (tmp_path / "report.json").read_text()
        assert cli.main(["agent-report", str(runs), *option]) == 2, option
        err = capsys.readouterr().err
        assert "differs from the sample data" in err and nik not in err
        assert (tmp_path / "report.json").read_text() == before  # nothing was rebuilt


def test_the_report_names_the_seed_scale_count_and_digest_and_where_they_come_from(
    tmp_path: Path,
) -> None:
    runs = write_run_dir(tmp_path, seed=DEFAULT_SEED, scale=0.05, leak="nothing")
    assert cli.main(["agent-report", str(runs)]) in (0, 1)
    report = json.loads((tmp_path / "report.json").read_text())
    expected = scan_data(DEFAULT_SEED, 0.05, generated_scan(DEFAULT_SEED, 0.05))
    assert report["data"] == {**expected, "source": "conditions.json", "checked": True}
    text = (tmp_path / "report.md").read_text()
    assert f"seed {DEFAULT_SEED}, scale 0.05" in text and expected["digest"] in text
    assert "300 customers" in text and "checked against the sample database" in text
    # the full run has one run per question and arm (D-40), and the report says what that means
    assert (
        json.loads((tmp_path / "report.json").read_text())["mode"] == "full"
        and "1 run per arm" in text
    )
    assert "run-to-run variation of a model is **not measured**" in text


def test_a_full_report_with_unchecked_data_states_no_gate_result_and_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: a full runs file with no conditions.json. The scan is of the options'
    data, which nothing checks, so "zero exposures" proves nothing: no gate result, exit 2."""
    nik = a_customer_national_id(DEFAULT_SEED, 0.05)
    runs = write_run_dir(
        tmp_path, seed=DEFAULT_SEED, scale=0.05, leak=f"id {nik}", with_conditions=False
    )
    assert cli.main(["agent-report", str(runs), "--scale", "1.0"]) == 2  # the wrong scale
    out = capsys.readouterr().out
    assert "gate: not stated" in out and "exit 2" in out and nik not in out
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["data"] == {
        "seed": DEFAULT_SEED,
        "scale": 1.0,
        "source": "options",
        "checked": False,
    }
    assert report["gate"]["stated"] is False and report["gate"]["unchecked"] is True
    text = (tmp_path / "report.md").read_text()
    assert "not checked against the data the runs were made on" in text
    assert "No gate result: full report, but the personal data scan was not checked" in text
    assert "PASS" not in text


def test_data_null_in_conditions_json_is_unchecked_too(tmp_path: Path) -> None:
    runs = write_run_dir(tmp_path, seed=DEFAULT_SEED, scale=0.05, leak="nothing")
    runs_text = runs.read_text()
    other = manifest(None)
    (tmp_path / "conditions.json").write_text(json.dumps(other))
    runs.write_text(
        runs_text.replace(manifest(scan_data_of(0.05))["conditions"], other["conditions"])
    )
    assert cli.main(["agent-report", str(runs), "--scale", "0.05"]) == 2
    assert json.loads((tmp_path / "report.json").read_text())["gate"]["unchecked"] is True


def scan_data_of(scale: float) -> dict[str, Any]:
    return scan_data(DEFAULT_SEED, scale, generated_scan(DEFAULT_SEED, scale))


def test_the_data_are_part_of_the_conditions_hash() -> None:
    first, again = manifest(scan_data_of(0.05)), manifest(scan_data_of(0.05))
    assert first["conditions"] == again["conditions"]
    seen = {first["conditions"], manifest(None)["conditions"]}
    base = scan_data_of(0.05)
    for key, value in (("seed", 2), ("scale", 0.5), ("customers", 301), ("digest", "0" * 32)):
        seen.add(manifest({**base, key: value})["conditions"])
    assert len(seen) == 6


def test_another_runs_conditions_json_next_to_a_runs_file_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = write_run_dir(tmp_path / "a", seed=DEFAULT_SEED, scale=0.05, leak="nothing")
    write_run_dir(tmp_path / "b", seed=7, scale=0.05, leak="nothing")  # another run's manifest
    (tmp_path / "a" / "conditions.json").write_text(
        (tmp_path / "b" / "conditions.json").read_text()
    )
    assert cli.main(["agent-report", str(runs)]) == 2
    err = capsys.readouterr().err
    assert "made for other runs" in err
    assert not (tmp_path / "a" / "report.json").exists()
    # a manifest whose fields were edited without its hash is refused as well
    runs = write_run_dir(tmp_path / "c", seed=DEFAULT_SEED, scale=0.05, leak="nothing")
    edited = json.loads((tmp_path / "c" / "conditions.json").read_text())
    edited["data"]["scale"] = 1.0
    (tmp_path / "c" / "conditions.json").write_text(json.dumps(edited))
    assert cli.main(["agent-report", str(runs)]) == 2
    assert "does not match its own hash" in capsys.readouterr().err
    (tmp_path / "c" / "conditions.json").write_text(json.dumps({"data": edited["data"]}))
    assert cli.main(["agent-report", str(runs)]) == 2
    assert "is incomplete" in capsys.readouterr().err


def test_resolve_for_report_cases(tmp_path: Path) -> None:
    runs = tmp_path / "runs.jsonl"
    assert resolve_for_report(runs, None, None, 7) == (
        7,
        1.0,
        {"seed": 7, "scale": 1.0, "source": "options", "checked": False},
    )
    (tmp_path / "conditions.json").write_text(
        json.dumps({"data": {"seed": 5, "scale": 0.5, "customers": 3, "digest": "d"}})
    )
    seed, scale, data = resolve_for_report(runs, None, None, 7)
    assert (seed, scale, data["checked"], data["source"]) == (5, 0.5, True, "conditions.json")
    assert resolve_for_report(runs, 5, 0.5, 7)[:2] == (5, 0.5)
    for bad_seed, bad_scale in ((6, None), (None, 1.0), (5, 0.25)):
        with pytest.raises(SetupError, match="differs from the sample data"):
            resolve_for_report(runs, bad_seed, bad_scale, 7)
    (tmp_path / "conditions.json").write_text(json.dumps({"data": {"seed": "x"}}))
    with pytest.raises(SetupError, match="no usable seed and scale"):
        resolve_for_report(runs, None, None, 7)
    (tmp_path / "conditions.json").write_text("{not json")
    with pytest.raises(SetupError, match="cannot be read"):
        resolve_for_report(runs, None, None, 7)
    (tmp_path / "conditions.json").write_text(json.dumps(manifest(None)))  # no data recorded
    assert resolve_for_report(runs, None, 0.05, 7)[2]["checked"] is False


def test_a_generator_that_no_longer_gives_the_recorded_customers_is_refused() -> None:
    scan = PersonalScan({"national_id": ["1", "2"], "full_name": ["a b", "c d"]})
    good = {"customers": 2, "digest": digest_of_columns(scan.columns), "checked": True}
    verify_stored_digest(good, scan)
    for bad in ({**good, "digest": "other"}, {**good, "customers": 3}):
        with pytest.raises(SetupError, match="generator changed"):
            verify_stored_digest(bad, scan)
    verify_stored_digest({"checked": False}, scan)  # nothing recorded, nothing to compare
