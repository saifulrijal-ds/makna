"""WP-19C (SEM-4, GOV-1): `/admin/catalog` with a definitions repository of its own: the state of
the store (HEAD against the last indexed commit, the intents), the index sync button, the reference
check against the repository's official files, the history of a repository that was rewritten, a
repository that is broken, and the two syncs excluding each other (integration tier).

A seeded world (a migrated database with the catalog synced, a repository, and the index) is built
once for the module; each test gets a copy of both (`CREATE DATABASE ... TEMPLATE`).
"""

from __future__ import annotations

import logging
import re
import secrets
import shutil
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, func, insert, select, text
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import OperationalError

from makna.catalog.file import FileConnector
from makna.index.tables import audit_event, index_state, reference_issue, sync_run
from makna.services import ServiceError, store
from makna.services.catalog_admin import (
    DATABASE_MESSAGE,
    DEFINITIONS_MESSAGE,
    INTENTS_SHOWN,
    OTHER_MESSAGE,
    REWRITTEN_MESSAGE,
    STORE_MESSAGE,
)
from makna.services.errors import LifecycleErrorCode
from makna.web import operations
from tests.catalog_support import EXPORT, export_without_column

from . import lifecycle_support as sup
from . import web_support as w
from .lifecycle_support import World
from .test_lifecycle_safety import break_repository, raw_commit
from .test_web_review import Template, copy_template, drop, open_world

SYNC = "/admin/catalog/sync"
INDEX = "/admin/catalog/index-sync"
NEW = "metric:contract_count_total"


@pytest.fixture(scope="module")
def template(
    test_database_url: URL, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Template]:
    name = f"makna_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(test_database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    repo = tmp_path_factory.mktemp("template") / "definitions"
    url = test_database_url.set(database=name)
    built = sup.build_world(url, repo)
    built.services.dispose()  # a template database must have no connection open
    built.engine.dispose()
    try:
        yield Template(name, repo, url)
    finally:
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


class Ctx:
    def __init__(self, world: World, app: Any, live: Path) -> None:
        self.world = world
        self.app = app
        self.live = live
        self.engine = world.engine
        self.client = w.signed_in(app, w.make_user(world.engine, "admin"))

    def page(self) -> str:
        response = self.client.get("/admin/catalog")
        assert response.status_code == 200
        return str(response.text)

    def post(self, path: str) -> Any:
        return self.client.post(
            path, data={"csrf_token": w.page_csrf(self.client, "/admin/catalog")}
        )

    def answer(self, path: str) -> tuple[str, str]:
        """Press a button: the address it redirects to, and the page that address shows."""
        location, page = w.followed(self.client, self.post(path))
        return location, str(page.text)

    def runs(self) -> int:
        return count(self.engine, sync_run)


def count(engine: Engine, table: Any) -> int:
    with engine.connect() as connection:
        return connection.execute(select(func.count()).select_from(table)).scalar_one()


@pytest.fixture
def ctx(template: Template, test_database_url: URL, tmp_path: Path) -> Iterator[Ctx]:
    copy = copy_template(template, test_database_url, tmp_path)
    world = open_world(copy)
    live = tmp_path / "live.catalog.yaml"
    shutil.copy(EXPORT, live)
    app = w.make_app(copy.url, definitions_repo=str(copy.repo), catalog_file=live)
    try:
        yield Ctx(world, app, live)
    finally:
        app.state.services.dispose()
        world.services.dispose()
        world.engine.dispose()
        drop(test_database_url, copy)


def relation(page: str) -> str:
    found = re.search(r'data-field="relation" data-relation="([a-z_]+)"', page)
    assert found, page
    return found.group(1)


def last_indexed(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return connection.execute(
            select(index_state.c.value).where(index_state.c.key == "last_indexed_commit")
        ).scalar_one_or_none()


# --- the state of the store ---


def test_a_repository_that_is_indexed_is_current_and_the_index_sync_changes_nothing(
    ctx: Ctx, caplog: pytest.LogCaptureFixture
) -> None:
    page = ctx.page()
    head = sup.head(ctx.world)
    assert relation(page) == "current" and head[:12] in page
    assert 'data-field="index-sync"' in page and 'data-field="no-index-sync"' not in page
    assert "repository of their own" in page
    before = sup.state_dump(ctx.engine)
    caplog.set_level(logging.INFO)
    response = ctx.post(INDEX)
    assert response.status_code == 303 and response.headers["location"].endswith(
        "done=index-synced"
    )
    assert "The definitions were synced" in ctx.client.get(response.headers["location"]).text
    assert sup.state_dump(ctx.engine) == before  # idempotent: a second run changes nothing
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("catalog admin")]
    assert len(lines) == 1
    assert re.fullmatch(r"catalog admin: index sync: user=\d+ outcome=ok seconds=\d+\.\d", lines[0])
    assert str(ctx.world.repo.path) not in caplog.text


def test_a_commit_made_outside_shows_the_index_behind_and_the_sync_records_it(ctx: Ctx) -> None:
    head = sup.head(ctx.world)
    raw_commit(
        ctx.world,
        {"lending/metrics/outside_metric.draft.yaml": sup.metric_text(name="outside_metric")},
        "outside",
    )
    new_head = sup.head(ctx.world)
    page = ctx.page()
    assert relation(page) == "behind" and "1 commit before" in page
    assert head[:12] in page and new_head[:12] in page
    assert last_indexed(ctx.engine) == head
    audit = count(ctx.engine, audit_event)
    assert ctx.answer(INDEX)[0].endswith("done=index-synced")
    assert last_indexed(ctx.engine) == new_head
    assert count(ctx.engine, audit_event) == audit + 1  # the outside change is recorded
    assert relation(ctx.page()) == "current"


def test_the_intents_are_listed_with_their_state_and_bounded(ctx: Ctx) -> None:
    marker = "<script>alert(1)</script>" + chr(0x202E)
    base = {
        "action": "approve",
        "object_id": "metric:par30_ratio",
        "actor_label": "someone" + marker,
        "files": {},
    }
    with ctx.engine.begin() as connection:
        pending = connection.execute(
            insert(audit_event).values(**base).returning(audit_event.c.id)
        ).scalar_one()
        given_up = connection.execute(
            insert(audit_event)
            .values(**base, failed_at=datetime.now(UTC))
            .returning(audit_event.c.id)
        ).scalar_one()
    page = ctx.page()
    table = page[page.index('data-field="intents"') :]
    table = table[: table.index("</table>")]
    assert f'<tr data-id="{pending}">' in table
    assert f'<tr data-id="{given_up}" data-failed="yes">' in table
    assert "pending" in table and "given up" in table
    assert "<script>alert" not in page and "&lt;U+202E&gt;" in page and chr(0x202E) not in page
    assert 'data-field="intents-total">2 in all' in page
    # An open intent that no commit matches is given up by the next sync (the note on audit rows).
    assert ctx.answer(INDEX)[0].endswith("done=index-synced")
    again = ctx.page()
    assert f'<tr data-id="{pending}" data-failed="yes">' in again
    # Many rows: the newest are listed and the total is counted.
    with ctx.engine.begin() as connection:
        connection.execute(
            insert(audit_event),
            [{**base, "failed_at": datetime.now(UTC)} for _ in range(INTENTS_SHOWN + 4)],
        )
    page = ctx.page()
    table = page[
        page.index('data-field="intents"') : page.index(
            "</table>", page.index('data-field="intents"')
        )
    ]
    assert len(re.findall(r"<tr data-id=", table)) == INTENTS_SHOWN
    assert f"{INTENTS_SHOWN + 6} in all; the newest {INTENTS_SHOWN} are listed" in page


# --- a rewritten history, a broken repository ---


def test_a_rewritten_history_is_named_and_neither_button_accepts_it(ctx: Ctx) -> None:
    curator = ctx.world.caller("curator")
    ctx.world.life.create_proposal(curator, NEW, sup.metric_text(), "a proposal")
    indexed = last_indexed(ctx.engine)
    sup.git(ctx.world.repo, "reset", "-q", "--hard", "HEAD~1")
    reset_head = sup.head(ctx.world)
    assert indexed and indexed != reset_head
    page = ctx.page()
    assert relation(page) == "rewritten"
    assert REWRITTEN_MESSAGE in page.replace("&#39;", "'")
    assert "--accept-rewritten-history" in page and indexed[:12] in page
    before = sup.state_dump(ctx.engine)
    runs = ctx.runs()
    for path in (INDEX, SYNC):
        location, page = ctx.answer(path)
        assert location == "/admin/catalog?problem=rewritten", path
        assert REWRITTEN_MESSAGE in page.replace("&#39;", "'")
    assert sup.state_dump(ctx.engine) == before  # nothing was rolled back
    assert ctx.runs() == runs
    assert last_indexed(ctx.engine) == indexed and sup.head(ctx.world) == reset_head


@pytest.mark.parametrize("how", ["bare", "rmgit", "symlink", "gitfile"])
def test_a_broken_repository_is_unusable_and_never_read_as_plain_files(
    ctx: Ctx, tmp_path: Path, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    break_repository(ctx.world, how, scratch)
    caplog.set_level(logging.DEBUG)
    before = sup.state_dump(ctx.engine)
    runs = ctx.runs()
    page = ctx.page()
    assert "cannot be used" in page and "never read as plain files" in page
    assert 'data-field="index-sync"' not in page and 'data-field="relation"' not in page
    for path in (INDEX, SYNC):
        location, answer = ctx.answer(path)
        assert location == "/admin/catalog?problem=definitions", (how, path)
        assert DEFINITIONS_MESSAGE in answer
    assert sup.state_dump(ctx.engine) == before and ctx.runs() == runs
    for text_ in (page, caplog.text):
        assert str(ctx.world.repo.path) not in text_ and str(scratch) not in text_


# --- what the button's reference check reads ---


def test_the_catalog_sync_checks_the_official_files_of_the_repository(
    ctx: Ctx, tmp_path: Path
) -> None:
    export_without_column(ctx.live, "customers", "city")
    assert ctx.answer(SYNC)[0].endswith("done=catalog-synced")
    with ctx.engine.connect() as connection:
        issues = connection.execute(
            select(
                reference_issue.c.object_id, reference_issue.c.part, reference_issue.c.code
            ).where(reference_issue.c.closed_at.is_(None))
        ).all()
    assert issues and {code for _, _, code in issues} == {"R02"}
    page = ctx.page()
    # The objects are approved in the index, so the page links to them.
    assert 'href="/entities/customer"' in page
    shutil.copy(EXPORT, ctx.live)
    assert ctx.answer(SYNC)[0].endswith("done=catalog-synced")
    assert "0 open." in ctx.page()


def test_an_issue_links_to_its_object_only_when_the_object_has_a_page(ctx: Ctx) -> None:
    with ctx.engine.begin() as connection:
        connection.execute(
            insert(reference_issue),
            [
                {
                    "object_id": object_id,
                    "part": "source.table",
                    "code": "R01",
                    "message": "m",
                    "opened_at": datetime.now(UTC),
                }
                for object_id in ("entity:customer", "entity:ghost", "metric:../x", "column:a.b")
            ],
        )
    page = ctx.page()
    assert 'href="/entities/customer"' in page
    assert "ghost</td>" in page and "/entities/ghost" not in page
    assert "/metrics/" not in page.split("<h2>Open reference issues</h2>")[1]


# --- one at a time, across both buttons ---


def test_a_catalog_sync_that_runs_keeps_the_index_sync_out_and_the_other_way_round(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = threading.Event(), threading.Event()
    original = FileConnector.list_datasets

    def slow(self: FileConnector) -> Any:
        started.set()
        assert release.wait(30), "the test never released the sync"
        yield from original(self)

    monkeypatch.setattr(FileConnector, "list_datasets", slow)
    monkeypatch.setattr(operations, "SYNC_WAIT_SECONDS", 0.3)
    runs = ctx.runs()
    location, page = ctx.answer(SYNC)
    assert started.is_set() and location == "/admin/catalog?done=running"
    assert "still running" in page
    for path in (INDEX, SYNC):
        location, page = ctx.answer(path)
        assert location == "/admin/catalog?problem=running" and "already running" in page, path
    release.set()
    deadline = time.monotonic() + 30
    while ctx.runs() == runs and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ctx.runs() == runs + 1
    monkeypatch.setattr(operations, "SYNC_WAIT_SECONDS", 30.0)
    monkeypatch.setattr(FileConnector, "list_datasets", original)
    # Now the other way round: a slow index sync keeps the catalog sync out.
    started.clear()
    release.clear()
    real = store.sync

    def slow_sync(*args: Any, **kwargs: Any) -> Any:
        started.set()
        assert release.wait(30), "the test never released the index sync"
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "sync", slow_sync)
    monkeypatch.setattr(operations, "SYNC_WAIT_SECONDS", 0.3)
    assert ctx.answer(INDEX)[0] == "/admin/catalog?done=running" and started.is_set()
    assert ctx.answer(SYNC)[0] == "/admin/catalog?problem=running" and ctx.runs() == runs + 1
    release.set()
    monkeypatch.setattr(operations, "SYNC_WAIT_SECONDS", 30.0)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        location = ctx.answer(SYNC)[0]
        if not location.endswith("problem=running"):
            break
        time.sleep(0.05)
    assert location.endswith("done=catalog-synced")


# --- failures of the index sync are shown by class ---


@pytest.mark.parametrize(
    ("error", "message", "key"),
    [
        (
            lambda m: store.StoreError(f"the repository cannot be read ({m})"),
            STORE_MESSAGE,
            "store",
        ),
        (lambda m: ValueError(m), OTHER_MESSAGE, "other"),
        (
            lambda m: OperationalError(f"SELECT {m}", {"p": m}, Exception(m)),
            DATABASE_MESSAGE,
            "database",
        ),
        (
            lambda m: ServiceError(LifecycleErrorCode.CONFLICT, store.LOCK_BUSY),
            store.LOCK_BUSY,
            "index-busy",
        ),
        (
            lambda m: store.StoreError(store.HISTORY_REWRITTEN, fatal=True),
            REWRITTEN_MESSAGE,
            "rewritten",
        ),
    ],
)
def test_a_failing_index_sync_shows_its_class_and_none_of_its_text(
    ctx: Ctx,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Any,
    message: str,
    key: str,
) -> None:
    marker = "marker" + secrets.token_hex(4) + "/" + str(ctx.world.repo.path)

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise error(marker)

    monkeypatch.setattr(store, "sync", broken)
    caplog.set_level(logging.DEBUG)
    location, page = ctx.answer(INDEX)
    assert location == f"/admin/catalog?problem={key}"
    assert message in page.replace("&#39;", "'")
    assert marker not in page and marker not in caplog.text
    assert marker.split("/")[0] not in page
    lines = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("catalog admin: index")
    ]
    assert len(lines) == 1 and "outcome=ok" not in lines[0]


def test_an_index_sync_that_fails_after_the_wait_limit_is_shown_with_its_fixed_message(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "marker" + secrets.token_hex(4)
    started, release = threading.Event(), threading.Event()

    def broken(*args: Any, **kwargs: Any) -> Any:
        started.set()
        assert release.wait(30), "the test never released the index sync"
        raise store.StoreError(f"cannot read {marker}")

    monkeypatch.setattr(store, "sync", broken)
    monkeypatch.setattr(operations, "SYNC_WAIT_SECONDS", 0.3)
    caplog.set_level(logging.DEBUG)
    location, page = ctx.answer(INDEX)
    assert location == "/admin/catalog?done=running" and started.is_set()
    assert re.search(r"An index sync has been running since \d\d:\d\d UTC", page)
    release.set()
    deadline = time.monotonic() + 30
    after = page
    while time.monotonic() < deadline:
        after = ctx.page()
        if 'data-field="running" data-kind="index sync"' not in after:
            break
        time.sleep(0.05)
    assert 'data-field="last-outcome" data-kind="index sync" data-outcome="store"' in after
    assert STORE_MESSAGE in after.replace("&#39;", "'").replace("&#96;", "`")
    assert marker not in after and marker not in caplog.text
