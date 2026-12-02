"""WP-19C (GOV-2, SEM-4), unit tier: the permission of every new service function (checked before
any database is touched), the list of tools of the log page, the one-at-a-time runner, the summary
reader, the navigation, the settings, and the text helpers of the two pages. No database."""

from __future__ import annotations

import re
import threading
from concurrent.futures import Future
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from makna.config import CatalogSettings, ConfigError, load_settings
from makna.services import Caller, ServiceError, ServiceErrorCode
from makna.services import call_reader as reader
from makna.services.calllog import STATUSES, TOOLS, CallState
from makna.services.catalog_admin import ALREADY_RUNNING, CatalogAdmin, _OneAtATime, summary_view
from makna.services.errors import LifecycleErrorCode
from makna.services.lifecycle import Lifecycle
from makna.web.common import visible_lines
from makna.web.pages import navigation

ROOT = Path(__file__).resolve().parents[2]
ENGINE = create_engine("postgresql+psycopg://nobody@localhost:1/none")
"""An engine that is never used: every call below must be refused before it would connect."""


def caller_of(column: str) -> Caller:
    if column == "token":
        return Caller(user_id=1, role="admin", channel="mcp", token_id=7)
    return Caller(user_id=1, role=column, channel="web")


def admin_service() -> CatalogAdmin:
    life = Lifecycle(ENGINE, None, derive=None, repo_path=None, settings=None)  # type: ignore[arg-type]
    return CatalogAdmin(ENGINE, life, definitions_repo=None)


# --- who may call what: in the service, not only in the page -----------------------------------


@pytest.mark.parametrize("column", ["viewer", "curator", "token"])
def test_the_tool_call_log_is_refused_to_a_viewer_a_curator_and_a_token(column: str) -> None:
    with pytest.raises(ServiceError) as raised:
        reader.read_tool_calls(ENGINE, caller_of(column))
    assert raised.value.code == ServiceErrorCode.PERMISSION_DENIED
    # The permission comes before the arguments are read: a bad filter does not change the answer.
    with pytest.raises(ServiceError) as again:
        reader.read_tool_calls(ENGINE, caller_of(column), tool="x", size=-1)
    assert again.value.code == ServiceErrorCode.PERMISSION_DENIED


@pytest.mark.parametrize("column", ["viewer", "curator", "approver", "token"])
def test_the_catalog_page_and_its_two_syncs_are_for_an_admin_only(column: str) -> None:
    service = admin_service()
    for call in (service.overview, service.start_catalog_sync, service.start_index_sync):
        with pytest.raises(ServiceError) as raised:
            call(caller_of(column))
        assert raised.value.code == ServiceErrorCode.PERMISSION_DENIED, (column, call.__name__)


@pytest.mark.parametrize(
    "arguments",
    [
        {"tool": "drop_table"},
        {"tool": ""},
        {"status": "fine"},
        {"before": 0},
        {"before": -3},
        {"before": 2**63},
        {"before": True},
        {"before": "5"},
        {"size": 0},
        {"size": -1},
        {"size": reader.MAX_CALL_PAGE + 1},
        {"size": 10**9},
        {"size": True},
    ],
)
def test_the_filters_of_the_log_are_checked_and_never_echoed(arguments: dict[str, object]) -> None:
    with pytest.raises(ServiceError) as raised:
        reader.read_tool_calls(ENGINE, caller_of("approver"), **arguments)  # type: ignore[arg-type]
    assert raised.value.code == ServiceErrorCode.INVALID_INPUT
    for value in arguments.values():
        if isinstance(value, str) and value:
            assert value not in raised.value.message


def test_the_tools_of_the_filter_are_the_tools_the_service_logs() -> None:
    """The one list is `calllog.TOOLS`; `CallState` refuses a tool that is not in it, and every
    tool name that `service.py` logs is in it (nothing is logged that the page cannot filter)."""
    source = (ROOT / "src" / "makna" / "services" / "service.py").read_text(encoding="utf-8")
    logged = set(re.findall(r'_logged\(caller, "([a-z_]+)"\)', source))
    assert logged and logged <= set(TOOLS)
    assert set(TOOLS) - logged == set()  # and no tool of the list is missing from the service
    for tool in TOOLS:
        assert CallState(caller_of("viewer"), tool).tool == tool
    with pytest.raises(ValueError, match="unknown tool"):
        CallState(caller_of("viewer"), "delete_everything")
    assert STATUSES == ("ok", "refused", "error")


# --- one sync at a time --------------------------------------------------------------------


def test_a_second_start_is_refused_while_one_runs_and_the_lock_is_free_before_the_result() -> None:
    runner = _OneAtATime()
    release = threading.Event()
    started = threading.Event()

    def slow() -> str:
        started.set()
        release.wait(5)
        return "done"

    first = runner.start("catalog sync", slow)
    assert started.wait(5)
    with pytest.raises(ServiceError) as raised:
        runner.start("index sync", lambda: "second")
    assert raised.value.code == LifecycleErrorCode.CONFLICT
    assert raised.value.message == ALREADY_RUNNING
    assert not first.done()
    release.set()
    assert first.result(5) == "done"
    # The lock was released before the result was set, so the next start works at once.
    assert runner.start("index sync", lambda: "again").result(5) == "again"


def test_a_failed_piece_of_work_resolves_its_future_and_frees_the_lock() -> None:
    runner = _OneAtATime()

    def broken() -> str:
        raise RuntimeError("boom")

    future: Future[str] = runner.start("catalog sync", broken)
    with pytest.raises(RuntimeError):
        future.result(5)
    assert runner.start("catalog sync", lambda: "ok").result(5) == "ok"
    # The future cannot be cancelled once it runs.
    release = threading.Event()
    held = runner.start("catalog sync", lambda: release.wait(5))
    assert held.cancel() is False
    release.set()
    held.result(5)


# --- the summary of a run ------------------------------------------------------------------


def test_a_summary_is_read_as_zeros_when_it_has_another_shape() -> None:
    full = summary_view(
        {
            "datasets": {"added": 1, "changed": 2, "removed": 3, "unchanged": 4},
            "columns": {"added": 5, "changed": 6, "removed": 7},
            "glossary_terms": {"added": 8, "changed": 9, "removed": 10},
            "reference_issues": {"opened": 11, "closed": 12, "reworded": 13},
            "total_changes": 14,
        }
    )
    assert (full.datasets_added, full.datasets_unchanged, full.columns_removed) == (1, 4, 7)
    assert (full.terms_changed, full.issues_opened, full.issues_reworded) == (9, 11, 13)
    assert full.total_changes == 14
    odd_ones: list[object] = [None, "x", [], {"datasets": 3, "columns": {"added": "many"}}]
    for odd in odd_ones:
        assert summary_view(odd).total_changes == 0
    assert summary_view({"columns": {"added": True}}).columns_added == 0


# --- the navigation, the settings, the text -------------------------------------------------


@pytest.mark.parametrize(
    ("column", "tool_calls", "catalog"),
    [
        ("viewer", False, False),
        ("curator", False, False),
        ("approver", True, False),
        ("admin", True, True),
        ("token", False, False),
    ],
)
def test_the_navigation_offers_the_two_pages_only_to_those_who_may_open_them(
    column: str, tool_calls: bool, catalog: bool
) -> None:
    paths = {path for _, path in navigation(caller_of(column))}
    assert ("/logs/tool-calls" in paths) is tool_calls
    assert ("/admin/catalog" in paths) is catalog


def test_the_catalog_settings_say_what_the_button_reads(tmp_path: Path) -> None:
    defaults = CatalogSettings()
    assert defaults.source == "file" and defaults.file == Path("data/catalog/lending.catalog.yaml")
    shipped = load_settings(
        {"MAKNA_DATABASE_URL": "postgresql://u@h/d", "MAKNA_SECRET_KEY": "k" * 40},
        config_path=ROOT / "config" / "makna.toml",
    )
    assert shipped.catalog.source == "file"
    assert shipped.catalog.file == defaults.file
    config = tmp_path / "makna.toml"
    config.write_text('[catalog]\nsource = "datahub"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(
            {"MAKNA_DATABASE_URL": "postgresql://u@h/d", "MAKNA_SECRET_KEY": "k" * 40},
            config_path=config,
        )


def test_json_blocks_keep_their_line_breaks_and_mark_what_does_not_show() -> None:
    bidi = chr(0x202E)
    text = '{\n  "a": "x' + bidi + 'y",\n  "b": "p' + chr(0x2028) + 'q"\n}'
    shown = visible_lines(text)
    assert shown.count("\n") == 3
    assert "<U+202E>" in shown and "<U+2028>" in shown
    assert bidi not in shown and chr(0x2028) not in shown


def test_the_two_new_templates_use_no_unsafe_marks() -> None:
    for name in ("tool_calls.html", "admin_catalog.html"):
        text = (ROOT / "src" / "makna" / "web" / "templates" / name).read_text(encoding="utf-8")
        assert "|safe" not in text.replace(" ", "") and "Markup" not in text
        assert "<script" not in text and "onclick" not in text


def test_the_lock_is_free_inside_a_callback_of_the_future_that_reports_the_result() -> None:
    """Deterministic: the work waits until the callback is registered, so the callback runs in
    the worker thread right after the result is set. The lock must already be free there (a
    mutation that releases it after the result fails every time)."""
    runner = _OneAtATime()
    registered = threading.Event()
    seen: dict[str, object] = {}
    finished = threading.Event()

    def work() -> str:
        assert registered.wait(5)
        return "first"

    def callback(done: Future[str]) -> None:
        seen["thread"] = threading.current_thread()
        seen["locked"] = runner._lock.locked()
        try:
            seen["next"] = runner.start("index sync", lambda: "second")
        except ServiceError as error:
            seen["error"] = error
        finished.set()

    first = runner.start("catalog sync", work)
    first.add_done_callback(callback)
    registered.set()
    assert finished.wait(5)
    assert seen["thread"] is not threading.main_thread()  # it ran in the worker
    assert seen["locked"] is False and "error" not in seen
    assert isinstance(seen["next"], Future) and seen["next"].result(5) == "second"


def test_the_reference_names_of_a_catalog_are_bounded_where_the_message_is_made() -> None:
    from makna.catalog.references import NAME_CLIP, NAMES_SHOWN, _names

    names = [f"column_{i}_" + "z" * 500 for i in range(2000)]
    text = _names(names)
    assert text.count("...") == NAMES_SHOWN and text.endswith(f"and {2000 - NAMES_SHOWN} more")
    assert len(text) < NAMES_SHOWN * (NAME_CLIP + 10) + 40
    assert _names(["a", "b"]) == "a, b"
    assert _names([]) == ""


def test_a_deep_or_large_json_value_is_cut_before_an_indented_dump_is_built() -> None:
    nested: object = "leaf"
    for _ in range(2000):
        nested = [nested]
    text, clipped = reader._block(nested)
    assert len(text) <= reader.JSON_CLIP + 10 and isinstance(clipped, bool)
    big, was_cut = reader._block({"a": "q" * 10_000})
    assert was_cut and len(big) == reader.JSON_CLIP
    small, cut = reader._block({"a": [1, 2]})
    assert not cut and small.startswith("{\n  ")
