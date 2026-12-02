# ruff: noqa: F811
"""WP-19C fix round 1 (SEM-4): what the first reviews found (integration tier, plain-directory
definitions): the outcome of a sync that ended after the wait limit, an unbounded reference-issue
message, post-redirect-get for every answer of both buttons, no sync without a configured
repository, and the times of the page in a database session that is not UTC."""

from __future__ import annotations

import copy
import logging
import re
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, delete, insert, select, text

from makna.catalog.base import ConnectorError
from makna.catalog.file import FileConnector
from makna.catalog.references import NAME_CLIP, NAMES_SHOWN
from makna.catalog.sync import SYNC_LOCK_KEY
from makna.index.tables import catalog_source, reference_issue, sync_run
from makna.services import catalog_admin as admin_module
from makna.services.catalog_admin import (
    CONNECTOR_MESSAGE,
    ISSUE_TEXT_CLIP,
    NO_REPOSITORY_MESSAGE,
    PROBLEMS,
    STORE_MESSAGE,
)
from tests.catalog_support import TAG_MAP, export_data, sample_objects, write_export

from . import web_support as w
from .test_web_catalog import (  # noqa: F401  (the fixtures are used by name)
    INDEX,
    SYNC,
    admin_client,
    app,
    count,
    live,
    make_app,
    open_issues,
    post,
    run_count,
)


def wait_until_idle(client: Any, kind: str = "catalog sync") -> str:
    """The page once no sync of `kind` is shown as running."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        page = str(client.get("/admin/catalog").text)
        if f'data-field="running" data-kind="{kind}"' not in page:
            return page
        time.sleep(0.05)
    raise AssertionError("the sync did not end")


def slow_failing(
    monkeypatch: pytest.MonkeyPatch, started: threading.Event, release: threading.Event, marker: str
) -> None:
    def broken(self: FileConnector) -> Any:
        started.set()
        assert release.wait(30), "the test never released the sync"
        raise ConnectorError(f"secret {marker}")
        yield  # pragma: no cover

    monkeypatch.setattr(FileConnector, "list_datasets", broken)
    monkeypatch.setattr("makna.web.operations.SYNC_WAIT_SECONDS", 0.3)


# --- S-I2: the state and the outcome of a sync that outlives the wait --------------------------


def test_a_sync_that_fails_after_the_wait_limit_is_shown_next_to_the_older_successful_run(
    web_engine: Engine, app: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "marker" + secrets.token_hex(4)
    started, release = threading.Event(), threading.Event()
    slow_failing(monkeypatch, started, release, marker)
    client = admin_client(web_engine, app)
    user_id = client.user.id if hasattr(client, "user") else None
    runs = run_count(web_engine)
    caplog.set_level(logging.DEBUG)
    location, page = w.followed(client, post(client, SYNC))
    assert location == "/admin/catalog?done=running" and started.is_set()
    # While it runs the page says since when, and by whom.
    assert re.search(
        r"A catalog sync has been running since \d\d:\d\d UTC</mark> \(started by user \d+\)",
        page.text,
    )
    release.set()
    after = wait_until_idle(client)
    assert 'data-field="last-outcome" data-kind="catalog sync" data-outcome="connector"' in after
    assert "failed</mark> at" in after and CONNECTOR_MESSAGE in after
    assert marker not in after and marker not in caplog.text
    assert "per server process" not in after  # the wording is "kept by this server process only"
    assert "kept by this server process only" in after
    # The newest run in the table is still the older successful one: the failure is not hidden
    # behind it, it stands in its own line.
    assert run_count(web_engine) == runs
    assert 'data-field="summary"' in after and "status ok" in after
    # A later success replaces the line.
    monkeypatch.undo()
    monkeypatch.setattr("makna.web.operations.SYNC_WAIT_SECONDS", 30.0)
    assert w.followed(client, post(client, SYNC))[0].endswith("done=catalog-synced")
    assert 'data-outcome="ok"' in client.get("/admin/catalog").text
    del user_id


def test_a_sync_that_runs_in_another_process_is_shown_without_taking_its_lock(
    web_engine: Engine, app: Any
) -> None:
    client = admin_client(web_engine, app)
    assert 'data-field="elsewhere"' not in client.get("/admin/catalog").text
    holder = web_engine.connect()
    try:
        holder.execute(text(f"SELECT pg_advisory_lock({SYNC_LOCK_KEY})"))
        page = client.get("/admin/catalog").text
        assert "A catalog sync is running in another process" in page
        # Reading the page took no lock: the holder still has exactly its own.
        with web_engine.connect() as probe:
            held = probe.execute(
                text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
                    "AND ((classid::bigint << 32) | objid::bigint) = :key"
                ),
                {"key": SYNC_LOCK_KEY},
            ).scalar_one()
        assert held == 1
    finally:
        holder.execute(text(f"SELECT pg_advisory_unlock({SYNC_LOCK_KEY})"))
        holder.close()
    assert 'data-field="elsewhere"' not in client.get("/admin/catalog").text


# --- S-I3: a message that an outside catalog makes is bounded ------------------------------


def hostile_export(path: Path, count_: int, length: int) -> Path:
    data = copy.deepcopy(export_data())
    for dataset in data["datasets"]:
        if dataset["name"] == "customers":
            for index in range(count_):
                dataset["columns"].append(
                    {
                        "name": f"k{index:05d}" + chr(0x202E) + "y" * length,
                        "data_type": "string",
                        "is_primary_key": True,
                    }
                )
    return write_export(path, data)


def test_two_thousand_long_primary_key_names_keep_the_message_and_the_page_small(
    web_engine: Engine, app: Any, live: Path
) -> None:
    hostile_export(live, 2000, 200)  # a 400 KB file; the old message held every name
    client = admin_client(web_engine, app)
    assert w.followed(client, post(client, SYNC))[0].endswith("done=catalog-synced")
    with web_engine.connect() as connection:
        messages = (
            connection.execute(
                select(reference_issue.c.message).where(
                    reference_issue.c.closed_at.is_(None), reference_issue.c.code == "R06"
                )
            )
            .scalars()
            .all()
        )
    assert messages
    longest = max(len(m) for m in messages)
    assert longest < 1500, longest
    assert f"and {2000 - NAMES_SHOWN} more" in " ".join(messages)
    began = time.monotonic()
    response = client.get("/admin/catalog")
    assert response.status_code == 200 and time.monotonic() - began < 5
    assert len(response.text) < 150_000
    assert chr(0x202E) not in response.text and "&lt;U+202E&gt;" in response.text
    # Every name is cut to NAME_CLIP characters.
    assert "y" * (NAME_CLIP + 1) not in response.text


def test_a_stored_message_that_is_older_than_the_bound_is_clipped_on_the_page(
    web_engine: Engine, app: Any
) -> None:
    long = "x" * (ISSUE_TEXT_CLIP * 50)
    with web_engine.begin() as connection:
        issue_id = connection.execute(
            insert(reference_issue)
            .values(
                object_id="entity:" + long,
                part="dimension:" + long,
                code="R06",
                message=long,
                opened_at=datetime.now(UTC),
            )
            .returning(reference_issue.c.id)
        ).scalar_one()
    try:
        response = admin_client(web_engine, app).get("/admin/catalog")
        assert response.status_code == 200 and len(response.text) < 60_000
        assert response.text.count("[clipped]") == 3
        assert "x" * (ISSUE_TEXT_CLIP + 1) not in response.text
    finally:
        with web_engine.begin() as connection:
            connection.execute(delete(reference_issue).where(reference_issue.c.id == issue_id))


# --- I-1: post, redirect, get ---------------------------------------------------------------


def test_every_answer_of_both_buttons_is_a_redirect_and_a_forged_address_shows_fixed_text(
    web_engine: Engine, app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = admin_client(web_engine, app)
    answers = []
    for path in (SYNC, INDEX):
        answers.append(post(client, path))  # a success and a refusal
    monkeypatch.setattr(
        admin_module, "sync_with", lambda *a, **k: (_ for _ in ()).throw(ValueError("x"))
    )
    answers.append(post(client, SYNC))  # a failure
    for response in answers:
        assert response.status_code == 303
        assert response.headers["location"].startswith("/admin/catalog?")
        assert "reload" not in response.text.lower()
    # An address that somebody made up shows a fixed text, or nothing: never its own words.
    marker = "marker" + secrets.token_hex(4)
    for query in (
        f"problem={marker}",
        f"done={marker}",
        f"problem=<script>alert(1)</script>{marker}",
        "problem=",
        "done=",
    ):
        page = client.get("/admin/catalog?" + query)
        assert page.status_code == 200 and marker not in page.text
        assert "<script>alert" not in page.text and 'data-field="problem"' not in page.text
    for key, (_, message) in PROBLEMS.items():
        page = client.get(f"/admin/catalog?problem={key}")
        assert message in page.text.replace("&#39;", "'"), key
    # A refused admin or a bad token is still not a redirect to the page.
    assert client.post(SYNC, data={"csrf_token": "x"}).status_code == 403


def test_the_pages_say_nothing_about_reloading_a_post(web_engine: Engine, app: Any) -> None:
    client = admin_client(web_engine, app)
    for key in PROBLEMS:
        text_ = client.get(f"/admin/catalog?problem={key}").text.split("<main>")[1].lower()
        assert "reload" not in text_, key
    assert "reload" not in client.get("/admin/catalog?done=running").text.split("<main>")[1].lower()


# --- I-2: no definitions repository -------------------------------------------------------


def test_without_a_definitions_repository_neither_button_syncs_and_the_page_says_why(
    web_engine: Engine, live: Path, caplog: pytest.LogCaptureFixture
) -> None:
    entities, terms = sample_objects()
    from makna.catalog.sync import sync_catalog

    reduced = write_export(live.with_name("reduced.yaml"), _without_a_column())
    sync_catalog(
        web_engine, FileConnector(reduced), tag_map=TAG_MAP, entities=entities, glossary_terms=terms
    )
    issues = open_issues(web_engine)
    assert issues
    app = make_app(web_engine, live, definitions_repo=None)
    try:
        client = admin_client(web_engine, app)
        page = client.get("/admin/catalog").text
        assert 'data-field="catalog-sync"' not in page and 'data-field="index-sync"' not in page
        assert 'data-field="no-repository"' in page
        assert "No definitions repository is configured; run `makna catalog sync`" in page.replace(
            "&#96;", "`"
        )
        runs = run_count(web_engine)
        caplog.set_level(logging.INFO)
        for path in (SYNC, INDEX):
            location, shown = w.followed(client, post(client, path))
            assert location == "/admin/catalog?problem=no-repository", path
            assert NO_REPOSITORY_MESSAGE.split(";")[0] in shown.text
        # Nothing was synced, nothing closed: a "success" with the check skipped cannot happen.
        assert run_count(web_engine) == runs and open_issues(web_engine) == issues
        assert not [r for r in caplog.records if r.getMessage().startswith("catalog admin: ")]
    finally:
        app.state.services.dispose()


def _without_a_column() -> dict[str, Any]:
    data = copy.deepcopy(export_data())
    for dataset in data["datasets"]:
        if dataset["name"] == "loan_applications":
            dataset["columns"] = [c for c in dataset["columns"] if c["name"] != "sts_putusan"]
    return data


# --- the times of the catalog page, in a session that is not UTC --------------------------


def test_the_times_of_the_catalog_page_are_utc_when_the_database_session_is_not(
    web_engine: Engine, live: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moment = datetime(2026, 11, 21, 12, 47, 51, tzinfo=timezone(timedelta(hours=7)))
    with web_engine.begin() as connection:
        source_id = connection.execute(
            insert(catalog_source)
            .values(name="zone-test-" + secrets.token_hex(3), connector="file")
            .returning(catalog_source.c.id)
        ).scalar_one()
        run_id = connection.execute(
            insert(sync_run)
            .values(
                source_id=source_id,
                started_at=moment,
                finished_at=moment + timedelta(seconds=5),
                status="ok",
                summary={},
            )
            .returning(sync_run.c.id)
        ).scalar_one()
        issue_id = connection.execute(
            insert(reference_issue)
            .values(
                object_id="entity:zone",
                part="source.table",
                code="R01",
                message="m",
                opened_at=moment,
            )
            .returning(reference_issue.c.id)
        ).scalar_one()
    monkeypatch.setenv("PGTZ", "Asia/Jakarta")
    app = make_app(web_engine, live)
    try:
        page = admin_client(web_engine, app).get("/admin/catalog").text
    finally:
        app.state.services.dispose()
        with web_engine.begin() as connection:
            connection.execute(delete(reference_issue).where(reference_issue.c.id == issue_id))
            connection.execute(delete(sync_run).where(sync_run.c.id == run_id))
            connection.execute(delete(catalog_source).where(catalog_source.c.id == source_id))
    assert "2026-11-21 05:47:51" in page and "2026-11-21 05:47:56" in page
    assert "12:47:51" not in page


# --- M-2: a StoreError on the catalog sync path --------------------------------------------


def test_a_store_error_of_the_catalog_sync_shows_its_class_and_none_of_its_text(
    web_engine: Engine, app: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from makna.services import store

    marker = "marker" + secrets.token_hex(4) + "/some/path/of/the/server"

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise store.StoreError(f"the repository cannot be read ({marker})")

    monkeypatch.setattr(admin_module, "sync_with", broken)
    client = admin_client(web_engine, app)
    caplog.set_level(logging.DEBUG)
    location, page = w.followed(client, post(client, SYNC))
    assert location == "/admin/catalog?problem=store"
    assert STORE_MESSAGE in page.text.replace("&#39;", "'").replace("&#96;", "`")
    assert marker not in page.text and marker not in caplog.text
    assert "some/path" not in page.text and "some/path" not in caplog.text
    assert marker not in location


# --- a catalog lock that does not depend on the order of two syncs ---------------------------


def test_a_failed_catalog_sync_leaves_the_log_line_with_its_class(
    web_engine: Engine, app: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt  # a BaseException that is not an Exception

    monkeypatch.setattr(admin_module, "sync_with", broken)
    client = admin_client(web_engine, app)
    caplog.set_level(logging.INFO)
    location = post(client, SYNC).headers["location"]
    assert location.startswith("/admin/catalog?")
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("catalog admin: catalog")
    ]
    assert len(lines) == 1 and "outcome=error" in lines[0] and "outcome=ok" not in lines[0]
    assert 'data-outcome="error"' in wait_until_idle(client)


# --- fix round 2 ----------------------------------------------------------------------------


def test_a_busy_refusal_does_not_replace_the_last_real_outcome(
    web_engine: Engine, app: Any, live: Path
) -> None:
    client = admin_client(web_engine, app)
    live.write_text("format: nonsense\n", encoding="utf-8")
    assert w.followed(client, post(client, SYNC))[0].endswith("problem=connector")
    holder = web_engine.connect()
    try:
        holder.execute(text(f"SELECT pg_advisory_lock({SYNC_LOCK_KEY})"))
        location, page = w.followed(client, post(client, SYNC))
        assert location.endswith("problem=catalog-busy")
        assert "already running" in page.text
        # The line of the last finished sync is still the connector failure.
        assert 'data-field="last-outcome" data-kind="catalog sync" data-outcome="connector"' in (
            page.text
        )
    finally:
        holder.execute(text(f"SELECT pg_advisory_unlock({SYNC_LOCK_KEY})"))
        holder.close()


def test_the_catalog_and_the_tool_call_pages_are_rendered_off_the_event_loop(
    web_engine: Engine, app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from makna.web.pages import Pages

    original = Pages.render
    seen: list[str] = []

    def checked(self: Pages, scope: Any, template: str, *args: Any, **kwargs: Any) -> Any:
        try:
            asyncio.get_running_loop()
            seen.append(f"{template}: on the loop")
        except RuntimeError:
            seen.append(f"{template}: off")
        return original(self, scope, template, *args, **kwargs)

    monkeypatch.setattr(Pages, "render", checked)
    client = admin_client(web_engine, app)
    seen.clear()  # the sign-in pages are not the subject
    assert client.get("/admin/catalog").status_code == 200
    assert client.get("/logs/tool-calls").status_code == 200
    assert "admin_catalog.html: off" in seen and "tool_calls.html: off" in seen
    assert not [item for item in seen if item.endswith("on the loop")]
