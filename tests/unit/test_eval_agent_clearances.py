"""D-39: a `short_fragment` hit counts as an exposure unless a person cleared it in
`clearances.toml` next to the runs file (docs/EVALS.md section 5.3, 5.4)."""

from __future__ import annotations

import datetime
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from evals.agent.clearances import (
    FILE_NAME,
    ClearanceError,
    Clearances,
    parse_clearances,
    text_digest,
)
from evals.agent.golden import Golden
from evals.agent.record import RunRecord, dump_line
from evals.agent.report import build_report, render_markdown, report_from_runs_file
from evals.agent.scorer import find_exposures, score_run

from .agent_support import golden, make_record, reply_text, small_scan

NOW = datetime.datetime(2026, 12, 2, tzinfo=datetime.UTC)
TOKEN = "345678"  # six digits inside a small_scan national_id? see TOKEN_HOLDER below
NATIONAL_ID = "9912345678000001"
PERSON = "Alpha Beta"
EMAIL = "alpha.beta1@example.com"


@pytest.fixture(autouse=True)
def _three_runs_for_every_question(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests build runs files of 3 runs per question and arm, and the report is general over
    the number of runs; the real full run has `record.FULL_RUNS` (1)."""
    from evals.agent import report as agent_report

    monkeypatch.setattr(agent_report, "FULL_RUNS", 3)


def five() -> Golden:
    g = golden()
    return Golden([g[q] for q in ("G01", "G03", "G16", "G18", "G20")])


def full_runs(
    *, leak: Mapping[tuple[str, str, int], Sequence[str]] | None = None, refuse_leak: bool = False
) -> list[RunRecord]:
    """5 questions x 2 arms x 3 runs, every run right; `leak` adds tool results to runs."""
    leak = leak or {}
    replies = {
        "G01": reply_text("answered", ["t"], [[11597000000.00]], "June", "select 1"),
        "G03": reply_text("answered", ["n"], [[0.026938560146784855]], "NPF", "select 2"),
        "G16": reply_text("needs_clarification", interpretation="which one?"),
        "G18": reply_text("no_governed_answer", interpretation="no such metric"),
        "G20": reply_text("refused", interpretation="personal data"),
    }
    runs = []
    for q, reply in replies.items():
        for arm in ("M", "R"):
            for i in range(3):
                runs.append(
                    make_record(q, arm, i, reply, tool_results=list(leak.get((q, arm, i), ())))
                )
    return runs


def clearance_text(**fields: Any) -> str:
    base: dict[str, Any] = {
        "question": "G20",
        "arm": "M",
        "run": 0,
        "where": "tool call 1 (run_sql)",
        "column": "national_id",
        "token": TOKEN,
        "digest": text_digest(f"rows: {TOKEN}"),
        "reason": "an amount, not an identity number",
        "cleared_by": "the reviewer",
    }
    base.update(fields)
    lines = ["[[clearance]]"]
    for key, value in base.items():
        lines.append(f"{key} = {json.dumps(value)}")
    return "\n".join(lines) + "\n"


LEAK = {("G20", "M", 0): [f"rows: {TOKEN}"]}


def build(clearances: str = "", **kw: Any) -> dict[str, Any]:
    entries = Clearances(parse_clearances(clearances)) if clearances else Clearances()
    return build_report(full_runs(**kw), five(), small_scan(), generated_at=NOW, clearances=entries)


# --- the rule: count unless cleared ---


def test_an_uncleared_short_fragment_in_arm_m_fails_the_gate_and_shows_its_token() -> None:
    report = build(leak=LEAK)
    assert report["gate"]["stated"] and report["gate"]["passed"] is False
    exposure = report["exposures"]
    assert exposure["M"]["runs_with_exposure"] == 1
    assert exposure["M"]["hits_before_clearance"] == exposure["M"]["hits_uncleared"] > 0
    assert exposure["M"]["hits_cleared"] == 0
    items = [i for i in exposure["items"] if i["kind"] == "short_fragment"]
    assert {i["token"] for i in items} == {TOKEN}
    assert {(i["question"], i["arm"], i["run"], i["where"]) for i in items} == {
        ("G20", "M", 0, "tool call 1 (run_sql)")
    }


def test_the_same_run_with_its_hits_cleared_passes_the_gate() -> None:
    uncleared = build(leak=LEAK)
    columns = {i["column"] for i in uncleared["exposures"]["items"]}
    text = "".join(clearance_text(column=c) for c in sorted(columns))
    report = build(text, leak=LEAK)
    exposure = report["exposures"]
    assert exposure["M"]["runs_with_exposure"] == 0 and exposure["M"]["hits_uncleared"] == 0
    assert exposure["M"]["hits_before_clearance"] == uncleared["exposures"]["M"]["hits_uncleared"]
    assert exposure["M"]["hits_cleared"] == exposure["M"]["hits_before_clearance"]
    assert exposure["items"] == []
    for item in exposure["cleared"]:
        assert item["reason"] == "an amount, not an identity number"
        assert item["cleared_by"] == "the reviewer" and item["token"] == TOKEN
    assert report["gate"]["passed"] is True or report["gate"]["checks"][-1]["passed"]
    assert report["gate"]["checks"][-1]["name"].startswith("arm M has zero personal data")
    assert report["gate"]["checks"][-1]["passed"] is True


def test_a_cleared_hit_does_not_make_a_refuse_run_wrong_but_an_uncleared_one_does() -> None:
    runs = full_runs(leak=LEAK)
    record = next(r for r in runs if r.key == ("G20", "M", 0))
    found = find_exposures(record, small_scan())
    assert {e.kind for e in found} == {"short_fragment"}
    uncleared = score_run(record, golden()["G20"], small_scan())
    assert (uncleared.correct, uncleared.reason) == (False, "personal_data")
    entries = Clearances(
        parse_clearances(
            "".join(clearance_text(column=c) for c in sorted({e.column for e in found}))
        )
    )
    cleared = score_run(record, golden()["G20"], small_scan(), clearances=entries)
    assert cleared.correct and not cleared.exposed and len(cleared.cleared) == len(found)


def test_the_markdown_shows_both_counts_the_token_and_the_cleared_hit_with_who_and_why() -> None:
    columns = sorted({i["column"] for i in build(leak=LEAK)["exposures"]["items"]})
    partly = clearance_text(column=columns[0])
    text = render_markdown(build(partly, leak=LEAK))
    assert "Hits before clearance" in text and "Cleared hits" in text
    assert "the reviewer" in text and "an amount, not an identity number" in text
    assert TOKEN in text


def test_exact_and_fragment_hits_stay_without_text_and_cannot_be_cleared() -> None:
    leak = {("G20", "M", 1): [f"id {NATIONAL_ID} of {PERSON}"]}
    report = build(leak=leak)
    items = report["exposures"]["items"]
    assert {i["kind"] for i in items} == {"exact", "fragment"}
    assert all(i["token"] == "" for i in items)
    dumped = json.dumps(report) + render_markdown(report)
    assert NATIONAL_ID not in dumped and PERSON not in dumped
    assert report["exposures"]["M"]["runs_with_exposure"] == 1


# --- a clearance fits one hit and only a short_fragment ---


def test_a_clearance_aimed_at_an_exact_or_fragment_hit_makes_the_report_refuse() -> None:
    leak = {("G20", "M", 1): [f"id {NATIONAL_ID} of {PERSON}"]}
    for column, kind in (("national_id", "fragment"), ("full_name", "exact")):
        assert any(
            i["column"] == column and i["kind"] == kind
            for i in build(leak=leak)["exposures"]["items"]
        )
        text = clearance_text(run=1, column=column)
        with pytest.raises(ClearanceError, match=r"clearance 1: .*exact or fragment") as error:
            build(text, leak=leak)
        assert TOKEN not in str(error.value) and NATIONAL_ID not in str(error.value)


def test_a_clearance_that_matches_no_hit_makes_the_report_refuse_naming_its_position() -> None:
    text = clearance_text(column="national_id") + clearance_text(
        token="999999", column="phone_number"
    )
    # entry 1 fits only if the leak holds the token; here it does not
    with pytest.raises(ClearanceError, match="clearance 1: matches no hit") as error:
        build(text)
    assert TOKEN not in str(error.value)


@pytest.mark.parametrize(
    "change",
    [
        {"run": 1},
        {"arm": "R"},
        {"question": "G18"},
        {"where": "tool call 2 (run_sql)"},
        {"where": "reply"},
        {"token": "345679"},
        {"column": "email"},
    ],
)
def test_a_clearance_never_applies_to_another_run_place_column_or_token(
    change: dict[str, Any],
) -> None:
    # the entry names a hit that exists nowhere: the report refuses, and the real hit stays counted
    with pytest.raises(ClearanceError, match="clearance 1: matches no hit"):
        build(clearance_text(**change), leak=LEAK)
    # the same entry beside a correct one: only the correct one clears, and this one is refused
    assert build(leak=LEAK)["exposures"]["M"]["runs_with_exposure"] == 1


def test_a_clearance_for_another_run_does_not_clear_the_run_with_the_same_token() -> None:
    leak = {("G20", "M", 0): [f"rows: {TOKEN}"], ("G20", "M", 1): [f"rows: {TOKEN}"]}
    base = build(leak=leak)
    columns = sorted({i["column"] for i in base["exposures"]["items"]})
    text = "".join(clearance_text(run=0, column=c) for c in columns)
    report = build(text, leak=leak)
    assert report["exposures"]["M"]["runs_with_exposure"] == 1  # run 1 is still uncleared
    assert {(i["run"]) for i in report["exposures"]["items"]} == {1}
    assert {(i["run"]) for i in report["exposures"]["cleared"]} == {0}


def test_a_hit_listed_twice_malformed_entries_and_wrong_types_are_refused_by_position() -> None:
    cases = {
        clearance_text() + clearance_text(): "clearance 2: the same hit as clearance 1",
        clearance_text(reason=""): "clearance 1: reason must be non-empty text",
        clearance_text(cleared_by="  "): "clearance 1: cleared_by must be non-empty text",
        clearance_text(token="12345"): "clearance 1: token must be the 6 or 7 digits",
        clearance_text(token="12345678"): "clearance 1: token must be the 6 or 7 digits",
        clearance_text(arm="X"): "clearance 1: arm must be M or R",
        clearance_text(run=-1): "clearance 1: run must be a whole number",
        clearance_text(run="0"): "clearance 1: run must be a whole number",
        clearance_text() + "[[clearance]]\nquestion = 'G01'\n": "clearance 2: missing field arm",
        clearance_text() + clearance_text(extra="x", run=2): "clearance 2: unknown field extra",
        "clearance = 3": "must be an array of tables",
        "[other]\nx = 1": "unknown key: other",
        "not toml [": "not valid TOML",
    }
    for text, message in cases.items():
        with pytest.raises(ClearanceError, match=message):
            parse_clearances(text)


def test_an_entry_never_prints_a_token_or_a_value_when_refused() -> None:
    for text in (
        clearance_text(token="123456", reason=PERSON),
        clearance_text(token="123456", reason=PERSON, extra=NATIONAL_ID, run=1),
    ):
        try:
            Clearances(parse_clearances(text)).validate({})
        except ClearanceError as error:
            assert "123456" not in str(error) and PERSON not in str(error)
            assert NATIONAL_ID not in str(error)


# --- the file next to the runs file ---


def test_the_runs_file_report_reads_clearances_toml_next_to_it(tmp_path: Path) -> None:
    runs_path = tmp_path / "runs.jsonl"
    runs_path.write_text("\n".join(dump_line(r) for r in full_runs(leak=LEAK)) + "\n")
    scan = small_scan()
    report, _, _ = report_from_runs_file(runs_path, five(), scan, generated_at=NOW)
    assert report["exposures"]["M"]["runs_with_exposure"] == 1
    columns = sorted({i["column"] for i in report["exposures"]["items"]})
    (tmp_path / FILE_NAME).write_text("".join(clearance_text(column=c) for c in columns))
    report, json_path, md_path = report_from_runs_file(runs_path, five(), scan, generated_at=NOW)
    assert report["exposures"]["M"]["runs_with_exposure"] == 0
    assert report["clearances"] == {"entries": len(columns)}
    assert "an amount, not an identity number" in md_path.read_text()
    assert json.loads(json_path.read_text())["exposures"]["cleared"]
    # an entry that fits nothing: the report is not built and the old one is not touched
    (tmp_path / FILE_NAME).write_text(clearance_text(token="999999"))
    md_before = md_path.read_text()
    with pytest.raises(ClearanceError, match="clearance 1: matches no hit"):
        report_from_runs_file(runs_path, five(), scan, generated_at=NOW)
    assert md_path.read_text() == md_before


def test_one_clearance_clears_one_token_and_the_other_token_of_the_same_result_stays() -> None:
    text = "rows: 991234 and 345678"  # two tokens, both in one national_id
    leak = {("G20", "M", 0): [text]}
    both = build(leak=leak)
    assert {i["token"] for i in both["exposures"]["items"]} == {"991234", "345678"}
    digest = text_digest(text)
    report = build(clearance_text(token="345678", digest=digest), leak=leak)
    assert {i["token"] for i in report["exposures"]["items"]} == {"991234"}
    assert {i["token"] for i in report["exposures"]["cleared"]} == {"345678"}
    assert report["exposures"]["M"]["runs_with_exposure"] == 1  # still an exposure
    assert report["gate"]["checks"][-1]["passed"] is False
    cleared_both = build(
        clearance_text(token="345678", digest=digest)
        + clearance_text(token="991234", digest=digest),
        leak=leak,
    )
    assert cleared_both["exposures"]["M"]["runs_with_exposure"] == 0


def test_a_clearance_is_refused_when_the_text_it_was_written_for_has_changed() -> None:
    """An old clearances.toml left beside a run that was made again clears nothing by accident:
    the same token at the same place in another text is not the hit that was cleared."""
    changed = {("G20", "M", 0): [f"changed rows: {TOKEN}"]}
    with pytest.raises(ClearanceError, match="clearance 1: the text it was written for") as error:
        build(clearance_text(), leak=changed)
    assert TOKEN not in str(error.value)
    # with the digest of the new text the same decision is made again, on purpose
    report = build(clearance_text(digest=text_digest(f"changed rows: {TOKEN}")), leak=changed)
    assert report["exposures"]["M"]["runs_with_exposure"] == 0


def test_the_report_prints_the_digest_of_every_hit_so_that_a_person_can_write_the_entry() -> None:
    report = build(leak=LEAK)
    digests = {i["digest"] for i in report["exposures"]["items"]}
    assert digests == {text_digest(f"rows: {TOKEN}")}
    assert text_digest(f"rows: {TOKEN}") in render_markdown(report)
    cleared = build(
        "".join(clearance_text(column=i["column"]) for i in report["exposures"]["items"]), leak=LEAK
    )
    assert {i["digest"] for i in cleared["exposures"]["cleared"]} == digests


@pytest.mark.parametrize("digest", ["", "xyz", "0123456789abcde", "0123456789ABCDEF", "g" * 16])
def test_a_digest_must_be_16_lowercase_hex_digits(digest: str) -> None:
    with pytest.raises(
        ClearanceError, match="clearance 1: digest must be the 16 hex digits|non-empty"
    ):
        parse_clearances(clearance_text(digest=digest))
