"""WP-19C acceptance 2 (SEM-4): `/admin/catalog` with the catalog sync button, on the real
application (integration tier), definitions read as a plain directory (the sample definitions).

Who may open the page and press the buttons, CSRF, a GET that changes nothing, the last run and the
open issues, the bounds, escaping, the configured source, the failures shown by class with no
exception text, the time limit and one sync at a time, and what the button logs. Repository mode
(the index sync, the store status) is in `test_web_catalog_repo.py`.
"""

from __future__ import annotations

import logging
import re
import secrets
import shutil
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, delete, func, insert, select, text
from sqlalchemy.exc import OperationalError

from makna.app import create_app
from makna.catalog.file import FileConnector
from makna.catalog.sync import SYNC_LOCK_KEY, sync_catalog
from makna.config import CatalogSettings
from makna.index.tables import (
    audit_event,
    catalog_dataset,
    catalog_source,
    index_state,
    reference_issue,
    sync_run,
)
from makna.services import catalog_admin as admin_module
from makna.services.catalog_admin import (
    CATALOG_BUSY,
    CONFIG_MESSAGE,
    CONNECTOR_MESSAGE,
    DATABASE_MESSAGE,
    DEFINITIONS_MESSAGE,
    ISSUES_SHOWN,
    OTHER_MESSAGE,
    PLAIN_MESSAGE,
    RUNS_SHOWN,
)
from makna.web import operations
from tests.catalog_support import (
    DEFINITIONS,
    EXPORT,
    TAG_MAP,
    export_without_column,
    sample_objects,
)

from . import web_support as w

ROLES = ("viewer", "curator", "approver")
SYNC = "/admin/catalog/sync"
INDEX = "/admin/catalog/index-sync"


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The catalog file the button reads (`[catalog] file`)."""
    path = tmp_path_factory.mktemp("live") / "live.catalog.yaml"
    shutil.copy(EXPORT, path)
    return path


def make_app(engine: Engine, live: Path, **overrides: Any) -> Any:
    settings = w.make_settings(engine.url, definitions_repo=str(DEFINITIONS))
    catalog = overrides.pop("catalog", CatalogSettings(file=live))
    return create_app(settings.model_copy(update={"catalog": catalog, **overrides}))


@pytest.fixture
def app(web_engine: Engine, live: Path) -> Iterator[Any]:
    """The application, after a clean sync of the whole sample (no open issue)."""
    shutil.copy(EXPORT, live)
    entities, terms = sample_objects()
    sync_catalog(
        web_engine, FileConnector(EXPORT), tag_map=TAG_MAP, entities=entities, glossary_terms=terms
    )
    app = make_app(web_engine, live)
    yield app
    app.state.services.dispose()


def admin_client(engine: Engine, app: Any) -> Any:
    return w.signed_in(app, w.make_user(engine, "admin"))


def count(engine: Engine, table: Any) -> int:
    with engine.connect() as connection:
        return connection.execute(select(func.count()).select_from(table)).scalar_one()


def run_count(engine: Engine) -> int:
    return count(engine, sync_run)


def post(
    client: Any, path: str, data: dict[str, str] | None = None, page: str = "/admin/catalog"
) -> Any:
    return client.post(path, data={**(data or {}), "csrf_token": w.page_csrf(client, page)})


def open_issues(engine: Engine) -> list[tuple[str, str, str]]:
    with engine.connect() as connection:
        return [
            (r.object_id, r.part, r.code)
            for r in connection.execute(
                select(reference_issue).where(reference_issue.c.closed_at.is_(None))
            )
        ]


# --- who ---


@pytest.mark.parametrize("role", ROLES)
def test_every_other_role_gets_403_on_the_page_and_on_both_buttons(
    web_engine: Engine, app: Any, role: str
) -> None:
    client = w.signed_in(app, w.make_user(web_engine, role))
    token = w.page_csrf(client)  # the session's own token: only the permission refuses
    runs = run_count(web_engine)
    audit = count(web_engine, audit_event)
    for query in ("", "?done=catalog-synced", "?x=%00"):
        assert client.get("/admin/catalog" + query).status_code == 403, query
    for path in (SYNC, INDEX):
        for data in ({"csrf_token": token}, {"csrf_token": token, "source": "openmetadata"}):
            response = client.post(path, data=data)
            assert response.status_code == 403, (role, path)
            assert "do not have access" in response.text
    assert run_count(web_engine) == runs and count(web_engine, audit_event) == audit
    nav = re.search(r"<nav.*?</nav>", client.get("/account").text, re.S)
    assert nav and "/admin/catalog" not in nav.group(0)


def test_an_admin_sees_the_page_and_the_link(web_engine: Engine, app: Any) -> None:
    client = admin_client(web_engine, app)
    page = client.get("/admin/catalog")
    assert page.status_code == 200
    nav = re.search(r"<nav.*?</nav>", page.text, re.S)
    assert nav and 'href="/admin/catalog"' in nav.group(0)


def test_a_token_reaches_no_page(web_engine: Engine, app: Any) -> None:
    from makna.services import accounts

    admin = w.make_user(web_engine, "admin")
    token = accounts.create_token(web_engine, admin.email, "t").token
    client = w.make_client(app)
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/admin/catalog", headers=headers).status_code == 303
    assert client.post(SYNC, headers=headers).status_code in (303, 403)


def test_the_services_refuse_a_curator_a_viewer_and_a_token_that_acts_for_an_admin(
    web_engine: Engine, app: Any
) -> None:
    from makna.services import Caller, ServiceError

    services = app.state.services
    admin = w.make_user(web_engine, "admin")
    callers = [
        Caller(user_id=admin.id, role="viewer", channel="web"),
        Caller(user_id=admin.id, role="curator", channel="web"),
        Caller(user_id=admin.id, role="approver", channel="web"),
        Caller(user_id=admin.id, role="admin", channel="mcp", token_id=1),
    ]
    runs = run_count(web_engine)
    for caller in callers:
        for call in (
            services.catalog_admin.overview,
            services.catalog_admin.start_catalog_sync,
            services.catalog_admin.start_index_sync,
        ):
            with pytest.raises(ServiceError) as raised:
                call(caller)
            assert str(raised.value.code) == "PERMISSION_DENIED"
    assert run_count(web_engine) == runs


# --- CSRF and GET ---


def test_both_buttons_need_the_csrf_token_of_the_session(web_engine: Engine, app: Any) -> None:
    client = admin_client(web_engine, app)
    own = w.page_csrf(client, "/admin/catalog")
    runs = run_count(web_engine)
    wrong = secrets.token_urlsafe(32)
    attempts: list[dict[str, Any]] = [
        {"data": {}},
        {"data": {"csrf_token": ""}},
        {"data": {"csrf_token": wrong}},
        {"data": {}, "params": {"csrf_token": own}},
        {"data": {}, "headers": {"X-CSRF-Token": wrong}},
    ]
    for path in (SYNC, INDEX):
        for arguments in attempts:
            response = client.post(path, **arguments)
            assert response.status_code == 403, (path, arguments)
            assert "could not be verified" in response.text
    assert run_count(web_engine) == runs
    # The forms carry the token and nothing else: no source, no path, no option.
    page = client.get("/admin/catalog").text
    forms = re.findall(
        r'<form method="post" action="(/admin/catalog/[^"]+)"[^>]*>(.*?)</form>', page, re.S
    )
    assert [action for action, _ in forms][:1] == [SYNC]
    for _, body in forms:
        assert re.findall(r"<input[^>]*>", body) == [
            f'<input type="hidden" name="csrf_token" value="{own}">'
        ]


def test_a_get_changes_nothing(web_engine: Engine, app: Any) -> None:
    client = admin_client(web_engine, app)
    tables = (sync_run, catalog_dataset, catalog_source, reference_issue, audit_event, index_state)
    before = [count(web_engine, table) for table in tables]
    with web_engine.connect() as connection:
        versions = connection.execute(select(catalog_dataset.c.content_hash)).all()
    for query in ("", "?done=catalog-synced", "?done=index-synced", "?done=nonsense"):
        assert client.get("/admin/catalog" + query).status_code == 200
    assert [count(web_engine, table) for table in tables] == before
    with web_engine.connect() as connection:
        assert connection.execute(select(catalog_dataset.c.content_hash)).all() == versions
    # A made-up notice is not shown.
    assert (
        "synced"
        not in client.get("/admin/catalog?done=nonsense").text.split("<h1>")[1].split("<h2>")[0]
    )


# --- what it shows ---


def test_the_last_run_is_shown_in_full_and_the_runs_are_bounded(
    web_engine: Engine, app: Any
) -> None:
    client = admin_client(web_engine, app)
    page = client.get("/admin/catalog").text
    summary = page[page.index('data-field="summary"') : page.index("</dl>")]
    for label in ("Datasets", "Columns", "Glossary terms", "Reference issues", "Changes in all"):
        assert label in summary
    assert "unchanged 9" in summary  # the sample has nine tables, and the sync before changed none
    with web_engine.begin() as connection:
        source_id = connection.execute(select(catalog_source.c.id).limit(1)).scalar_one()
        connection.execute(
            insert(sync_run),
            [
                {
                    "source_id": source_id,
                    "started_at": datetime.now(UTC),
                    "finished_at": datetime.now(UTC),
                    "status": "ok",
                    "summary": {"columns": {"added": 4, "changed": 0, "removed": 0}},
                }
                for _ in range(RUNS_SHOWN + 3)
            ],
        )
    total = run_count(web_engine)
    page = client.get("/admin/catalog").text
    table = page[page.index('class="runs"') : page.index("</table>", page.index('class="runs"'))]
    assert len(re.findall(r'<tr data-id="\d+"', table)) == RUNS_SHOWN
    assert f"The newest {RUNS_SHOWN} of {total}." in page
    newest = max(int(i) for i in re.findall(r'<tr data-id="(\d+)"', table))
    with web_engine.connect() as connection:
        assert newest == connection.execute(select(func.max(sync_run.c.id))).scalar_one()
    assert "columns: added 4" not in page and "added 4, changed 0, removed 0" in page


def test_the_open_issues_are_listed_with_object_part_and_code_and_bounded(
    web_engine: Engine, app: Any
) -> None:
    client = admin_client(web_engine, app)
    extra = 5
    with web_engine.begin() as connection:
        ids = list(
            connection.execute(
                insert(reference_issue).returning(reference_issue.c.id),
                [
                    {
                        "object_id": f"entity:bounds_{n}",
                        "part": "source.table",
                        "code": "R01",
                        "message": f"table t{n} is not in the catalog",
                        "opened_at": datetime.now(UTC),
                    }
                    for n in range(ISSUES_SHOWN + extra)
                ],
            ).scalars()
        )
    try:
        page = client.get("/admin/catalog").text
        section = page[page.index('data-field="issues"') :]
        section = section[: section.index("</table>")]
        assert len(re.findall(r'<tr data-id="\d+"', section)) == ISSUES_SHOWN
        assert f"{ISSUES_SHOWN + extra} open." in page
        assert f"{extra} more are not shown here" in page
        assert "entity:bounds_0" in page and f"entity:bounds_{ISSUES_SHOWN + extra - 1}" not in page
    finally:
        with web_engine.begin() as connection:
            connection.execute(delete(reference_issue).where(reference_issue.c.id.in_(ids)))


def test_a_catalog_that_never_synced_says_so(migrated_engine: Engine, live: Path) -> None:
    app = make_app(migrated_engine, live)
    try:
        client = w.signed_in(app, w.make_user(migrated_engine, "admin"))
        page = client.get("/admin/catalog")
        assert page.status_code == 200
        assert 'data-field="no-runs"' in page.text and "0 open." in page.text
    finally:
        app.state.services.dispose()


def test_what_an_outside_catalog_and_the_definitions_write_is_escaped_and_made_visible(
    web_engine: Engine, app: Any
) -> None:
    client = admin_client(web_engine, app)
    attack = "</td></tr><script>alert(1)</script>\"'<img src=x onerror=alert(2)>"
    bidi, zero = chr(0x202E), chr(0x200B)
    with web_engine.begin() as connection:
        source_id = connection.execute(
            insert(catalog_source)
            .values(name="src" + attack + bidi, connector="file" + zero)
            .returning(catalog_source.c.id)
        ).scalar_one()
        run_id = connection.execute(
            insert(sync_run)
            .values(
                source_id=source_id,
                started_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
                status="ok" + bidi,
                summary={},
            )
            .returning(sync_run.c.id)
        ).scalar_one()
        issue_id = connection.execute(
            insert(reference_issue)
            .values(
                object_id="entity:" + attack,
                part="dimension:" + attack + zero,
                code="R02",
                message="column " + attack + bidi + chr(0x00A0) + " is not in table",
                opened_at=datetime.now(UTC),
            )
            .returning(reference_issue.c.id)
        ).scalar_one()
    try:
        page = client.get("/admin/catalog").text
        assert "<script>alert" not in page and "<img src=x" not in page
        assert page.count("&lt;/td&gt;&lt;/tr&gt;&lt;script&gt;alert(1)&lt;/script&gt;") >= 4
        for mark in ("U+202E", "U+200B", "U+00A0"):
            assert f"&lt;{mark}&gt;" in page, mark
        for char in (bidi, zero, chr(0x00A0)):
            assert char not in page
        # The object is not an id of a page, so it is not a link.
        assert 'href="/entities/' not in page
    finally:
        with web_engine.begin() as connection:
            connection.execute(delete(reference_issue).where(reference_issue.c.id == issue_id))
            connection.execute(delete(sync_run).where(sync_run.c.id == run_id))
            connection.execute(delete(catalog_source).where(catalog_source.c.id == source_id))


# --- acceptance 2: the button fixes the fixture --------------------------------------------


def test_a_sync_through_the_button_that_fixes_the_fixture_closes_the_issues(
    web_engine: Engine, app: Any, live: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    entities, terms = sample_objects()
    reduced = export_without_column(tmp_path / "reduced.yaml", "loan_applications", "sts_putusan")
    sync_catalog(
        web_engine, FileConnector(reduced), tag_map=TAG_MAP, entities=entities, glossary_terms=terms
    )
    opened = open_issues(web_engine)
    assert opened and {code for _, _, code in opened} == {"R02"}
    client = admin_client(web_engine, app)
    page = client.get("/admin/catalog").text
    assert f"{len(opened)} open." in page
    for object_id, part, code in opened:
        row = re.search(
            rf'<tr data-id="\d+" data-code="{code}">\s*<td data-field="object">(.*?)</td>\s*'
            rf'<td data-field="part">{re.escape(part)}</td>',
            page,
            re.S,
        )
        assert row and object_id in row.group(1), (object_id, part)
    assert "sts_putusan is not in table" in page and "removed 1" in page
    # The configured file is whole again: the button reads it, not anything in the form.
    shutil.copy(EXPORT, live)
    runs = run_count(web_engine)
    caplog.set_level(logging.INFO)
    response = post(client, SYNC, {"source": "openmetadata", "file": str(reduced)})
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/catalog?done=catalog-synced"
    assert run_count(web_engine) == runs + 1
    assert open_issues(web_engine) == []
    page = client.get(response.headers["location"]).text
    assert "The catalog was synced." in page
    assert "0 open." in page and 'data-field="issues"' not in page
    assert f"closed {len(opened)}" in page and "added 1" in page  # the column came back
    with web_engine.connect() as connection:
        newest = connection.execute(
            select(catalog_source.c.name)
            .join(sync_run, sync_run.c.source_id == catalog_source.c.id)
            .order_by(sync_run.c.id.desc())
            .limit(1)
        ).scalar_one()
    assert newest == "lending-sample"  # not the "openmetadata" of the form
    # One info line: the user, which sync, the outcome class, and the seconds. No path.
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("catalog admin")]
    assert len(lines) == 1
    assert re.fullmatch(
        r"catalog admin: catalog sync: user=\d+ outcome=ok seconds=\d+\.\d", lines[0]
    )
    assert str(live) not in caplog.text and str(reduced) not in caplog.text


def test_the_buttons_write_no_audit_row(web_engine: Engine, app: Any) -> None:
    client = admin_client(web_engine, app)
    audit = count(web_engine, audit_event)
    assert w.followed(client, post(client, SYNC))[0].endswith("done=catalog-synced")
    # a plain directory: nothing to sync
    assert w.followed(client, post(client, INDEX))[0].endswith("problem=plain")
    assert count(web_engine, audit_event) == audit


# --- the index sync in a plain directory ---------------------------------------------------


def test_in_a_plain_directory_there_is_no_index_sync_button_and_a_post_is_refused(
    web_engine: Engine, app: Any
) -> None:
    client = admin_client(web_engine, app)
    page = client.get("/admin/catalog").text
    assert 'data-field="index-sync"' not in page and 'data-field="no-index-sync"' in page
    assert "plain directory" in page and 'data-field="catalog-sync"' in page
    before = [count(web_engine, t) for t in (audit_event, index_state, sync_run)]
    location, page = w.followed(client, post(client, INDEX))
    assert location == "/admin/catalog?problem=plain"
    assert PLAIN_MESSAGE in page.text.replace("&#39;", "'")
    assert [count(web_engine, t) for t in (audit_event, index_state, sync_run)] == before


# --- failures are shown by class, never by text --------------------------------------------


class Marker(Exception):
    pass


def refused_with(
    web_engine: Engine,
    app: Any,
    message: str,
    key: str,
    marker: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = admin_client(web_engine, app)
    runs = run_count(web_engine)
    caplog.set_level(logging.DEBUG)
    response = post(client, SYNC)
    assert response.status_code == 303 and marker not in response.headers["location"]
    location, page = w.followed(client, response)
    assert location == f"/admin/catalog?problem={key}"
    assert message in page.text.replace("&#39;", "'")
    assert marker not in page.text and marker not in caplog.text
    assert 'role="alert"' in page.text and 'data-field="actions"' in page.text
    assert run_count(web_engine) == runs  # a failed sync leaves no run
    outcome = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("catalog admin: catalog sync")
    ]
    assert len(outcome) == 1 and "outcome=ok" not in outcome[0]


def test_a_file_that_cannot_be_read_is_a_connector_failure_without_its_text_or_path(
    web_engine: Engine, live: Path, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "marker" + secrets.token_hex(4)
    live.write_text(f"format: makna-catalog/v1\nsecret: {marker}\n{{ broken", encoding="utf-8")
    app = make_app(web_engine, live)
    try:
        refused_with(web_engine, app, CONNECTOR_MESSAGE, "connector", marker, caplog)
        assert str(live) not in caplog.text
    finally:
        app.state.services.dispose()
        shutil.copy(EXPORT, live)


def test_a_missing_file_does_not_show_its_path(
    web_engine: Engine, live: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "marker" + secrets.token_hex(4)
    app = make_app(web_engine, live, catalog=CatalogSettings(file=tmp_path / f"{marker}.yaml"))
    try:
        refused_with(web_engine, app, CONNECTOR_MESSAGE, "connector", marker, caplog)
    finally:
        app.state.services.dispose()


def test_a_missing_token_or_section_is_a_setting_problem(
    web_engine: Engine, live: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for catalog in (
        CatalogSettings(source="openmetadata"),
        CatalogSettings.model_validate(
            {
                "source": "openmetadata",
                "openmetadata": {"base_url": "http://localhost:8585", "services": {"s": "lending"}},
            }
        ),
    ):
        app = make_app(web_engine, live, catalog=catalog)
        try:
            refused_with(
                web_engine, app, CONFIG_MESSAGE, "config", "MAKNA_OPENMETADATA_TOKEN", caplog
            )
        finally:
            app.state.services.dispose()
            caplog.clear()


def test_a_definitions_directory_that_is_gone_is_refused_without_its_path(
    web_engine: Engine, live: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "marker" + secrets.token_hex(4)
    app = make_app(web_engine, live, definitions_repo=str(tmp_path / marker))
    try:
        refused_with(web_engine, app, DEFINITIONS_MESSAGE, "definitions", marker, caplog)
        client = admin_client(web_engine, app)
        page = client.get("/admin/catalog").text
        assert "cannot be used" in page and "never read as plain files" in page
        assert 'data-field="index-sync"' not in page
        assert w.followed(client, post(client, INDEX))[0].endswith("problem=definitions")
    finally:
        app.state.services.dispose()


def test_a_database_error_is_shown_as_the_class_without_the_sql_or_its_parameters(
    web_engine: Engine, app: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "marker" + secrets.token_hex(4)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise OperationalError(f"SELECT {marker}", {"p": marker}, Exception(marker))

    monkeypatch.setattr(admin_module, "sync_with", broken)
    refused_with(web_engine, app, DATABASE_MESSAGE, "database", marker, caplog)


def test_a_value_error_from_a_file_is_anything_else_and_not_an_uncaught_exception(
    web_engine: Engine, app: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "marker" + secrets.token_hex(4)

    def broken(self: Any) -> Any:
        raise ValueError(marker)
        yield  # pragma: no cover

    monkeypatch.setattr(FileConnector, "list_datasets", broken)
    refused_with(web_engine, app, OTHER_MESSAGE, "other", marker, caplog)
    assert any("ValueError" in r.getMessage() for r in caplog.records)  # the class is logged


def test_a_sync_that_another_process_runs_is_refused_by_the_database_lock(
    web_engine: Engine, app: Any, caplog: pytest.LogCaptureFixture
) -> None:
    holder = web_engine.connect()
    try:
        holder.execute(text(f"SELECT pg_advisory_lock({SYNC_LOCK_KEY})"))
        refused_with(web_engine, app, CATALOG_BUSY, "catalog-busy", "marker", caplog)
    finally:
        holder.execute(text(f"SELECT pg_advisory_unlock({SYNC_LOCK_KEY})"))
        holder.close()
    other = admin_client(web_engine, app)
    assert w.followed(other, post(other, SYNC))[0].endswith("done=catalog-synced")  # free again


# --- the time limit and one sync at a time -------------------------------------------------


def test_a_sync_that_takes_too_long_goes_on_and_a_second_click_is_refused_until_it_ends(
    web_engine: Engine, app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = threading.Event(), threading.Event()
    original = FileConnector.list_datasets

    def slow(self: FileConnector) -> Any:
        started.set()
        assert release.wait(30), "the test never released the sync"
        yield from original(self)

    monkeypatch.setattr(FileConnector, "list_datasets", slow)
    monkeypatch.setattr(operations, "SYNC_WAIT_SECONDS", 0.3)
    client = admin_client(web_engine, app)
    runs = run_count(web_engine)
    begun = time.monotonic()
    first = post(client, SYNC)
    assert time.monotonic() - begun < 10
    assert started.is_set()
    location, page = w.followed(client, first)
    assert location == "/admin/catalog?done=running"
    assert "still running" in page.text and "reload" not in page.text.lower().split("<main>")[1]
    assert 'data-field="running"' in page.text and "has been running since" in page.text
    # While it runs, neither button starts another one, and nothing was started twice.
    again, shown = w.followed(client, post(client, SYNC))
    assert again == "/admin/catalog?problem=running" and "already running" in shown.text
    # (the index sync of a plain directory is refused for that reason first; the repository tests
    # show it refused as running)
    assert w.followed(client, post(client, INDEX))[0].endswith("problem=plain")
    assert run_count(web_engine) == runs
    release.set()
    deadline = time.monotonic() + 30
    while run_count(web_engine) == runs and time.monotonic() < deadline:
        time.sleep(0.05)
    assert run_count(web_engine) == runs + 1  # it was not killed, and ran exactly once
    monkeypatch.setattr(operations, "SYNC_WAIT_SECONDS", 30.0)
    monkeypatch.setattr(FileConnector, "list_datasets", original)
    for _ in range(100):  # the lock is free as soon as the sync ends
        location = w.followed(client, post(client, SYNC))[0]
        if not location.endswith("problem=running"):
            break
        time.sleep(0.05)
    assert location.endswith("done=catalog-synced")
    assert run_count(web_engine) == runs + 2
