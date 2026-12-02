"""WP-19C acceptance 1 (GOV-2, D-24): `/logs/tool-calls` on the real application (integration tier).

Who may open it, the order and the filters, the stored request as it is, paging, bounds, escaping,
the time zone, and the indexes of migration 0003. One migrated database is shared by the module;
every test inserts rows of its own and looks only at those.
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from html import unescape
from typing import Any

import pytest
from sqlalchemy import Engine, func, insert, select, text
from sqlalchemy.engine import URL

from makna.index import migrate
from makna.index.tables import tool_call_log
from makna.services import Caller, ServiceError, accounts
from makna.services.call_reader import JSON_CLIP, MAX_CALL_PAGE

from . import web_support as w


@pytest.fixture
def app(web_engine: Engine) -> Iterator[Any]:
    app = w.make_app(web_engine.url)
    yield app
    app.state.services.dispose()


def add_rows(engine: Engine, rows: list[dict[str, Any]]) -> list[int]:
    with engine.begin() as connection:
        return [
            connection.execute(
                insert(tool_call_log)
                .values(
                    {
                        "channel": "mcp",
                        "tool": "search",
                        "status": "ok",
                        "duration_ms": 12,
                        "request": {"query": "x"},
                        "result": None,
                        **row,
                    }
                )
                .returning(tool_call_log.c.id)
            ).scalar_one()
            for row in rows
        ]


def listed(html: str) -> list[int]:
    """The row ids of the main table, in the order the page lists them."""
    return [int(i) for i in re.findall(r'<tr data-id="(\d+)" data-tool=', html)]


def detail_of(page: str, row_id: int) -> str:
    """The detail row (request and result) of a row, with the HTML escapes undone."""
    start = page.index(f'<tr class="detail" data-id="{row_id}"')
    return unescape(page[start : page.index("</tr>", start)])


def approver(engine: Engine, app: Any, role: str = "approver") -> Any:
    return w.signed_in(app, w.make_user(engine, role))


# --- who ---


@pytest.mark.parametrize("role", ["viewer", "curator"])
def test_a_viewer_and_a_curator_get_403_before_anything_in_the_address_is_read(
    web_engine: Engine, app: Any, role: str
) -> None:
    client = w.signed_in(app, w.make_user(web_engine, role))
    for query in ("", "?tool=search", "?size=abc", "?before=-1&tool=%00", "?status=%ff"):
        response = client.get("/logs/tool-calls" + query)
        assert response.status_code == 403, query
        assert "do not have access" in response.text
    assert "Tool calls" not in client.get("/account").text


@pytest.mark.parametrize("role", ["approver", "admin"])
def test_an_approver_and_an_admin_see_the_log_and_the_link(
    web_engine: Engine, app: Any, role: str
) -> None:
    client = approver(web_engine, app, role)
    assert client.get("/logs/tool-calls").status_code == 200
    nav = re.search(r"<nav.*?</nav>", client.get("/account").text, re.S)
    assert nav and 'href="/logs/tool-calls"' in nav.group(0)


def test_a_token_has_no_web_access_to_the_log(web_engine: Engine, app: Any) -> None:
    admin = w.make_user(web_engine, "admin")
    token = accounts.create_token(web_engine, admin.email, "t").token
    response = w.make_client(app).get(
        "/logs/tool-calls", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 303


def test_the_service_refuses_a_token_caller_even_with_an_admin_behind_it(
    web_engine: Engine, app: Any
) -> None:
    admin = w.make_user(web_engine, "admin")
    token_caller = Caller(user_id=admin.id, role="admin", channel="mcp", token_id=1)
    with pytest.raises(ServiceError) as raised:
        app.state.services.tool_calls(token_caller)
    assert str(raised.value.code) == "PERMISSION_DENIED"


# --- what it lists ---


def test_calls_are_listed_newest_first_with_channel_tool_status_error_and_duration(
    web_engine: Engine, app: Any
) -> None:
    user = w.make_user(web_engine, "curator")
    token = accounts.create_token(web_engine, user.email, "agent one")
    ids = add_rows(
        web_engine,
        [
            {"tool": "search", "channel": "web", "user_id": user.id, "duration_ms": 5},
            {
                "tool": "compile_query",
                "channel": "mcp",
                "user_id": user.id,
                "token_id": token.id,
                "status": "refused",
                "error_code": "PERSONAL_DATA_REFUSED",
                "duration_ms": 31,
                "request": {"metric": "m", "filters": [{"dimension": "d", "value": "[REDACTED]"}]},
                "result": {"error_code": "PERSONAL_DATA_REFUSED"},
            },
            {
                "tool": "get_definition",
                "channel": "mcp",
                "status": "error",
                "error_code": "INTERNAL",
            },
        ],
    )
    html = approver(web_engine, app).get("/logs/tool-calls").text
    mine = [i for i in listed(html) if i in ids]
    assert mine == sorted(ids, reverse=True)
    block = html[html.index(f'<tr data-id="{ids[1]}" data-tool=') :]
    row = block[: block.index("</tr>")]
    for expected in ("mcp", "compile_query", "refused", "PERSONAL_DATA_REFUSED", ">31<"):
        assert expected in row, expected
    assert user.email in row and "agent one" in row
    # The request is shown as it was stored: indented JSON, the redaction mark included.
    detail = detail_of(html, ids[1])
    assert '"metric": "m"' in detail and "[REDACTED]" in detail
    assert 'data-field="request"' in detail


def test_the_log_is_filtered_by_tool_and_by_status(web_engine: Engine, app: Any) -> None:
    ids = add_rows(
        web_engine,
        [
            {"tool": "list_related", "status": "ok"},
            {"tool": "list_related", "status": "refused", "error_code": "NOT_FOUND"},
            {"tool": "resolve", "status": "refused", "error_code": "NOT_FOUND"},
        ],
    )
    client = approver(web_engine, app)
    by_tool = listed(client.get("/logs/tool-calls?tool=list_related").text)
    assert {ids[0], ids[1]} <= set(by_tool) and ids[2] not in by_tool
    by_both = listed(client.get("/logs/tool-calls?tool=list_related&status=refused").text)
    assert ids[1] in by_both and ids[0] not in by_both and ids[2] not in by_both
    page = client.get("/logs/tool-calls?tool=resolve&status=refused").text
    assert ids[2] in listed(page) and ids[1] not in listed(page)
    assert '<option value="resolve" selected>' in page
    assert '<option value="refused" selected>' in page
    # Every row of a filtered page is of that tool and status.
    for tool, status in re.findall(r'data-tool="([^"]+)" data-status="([^"]+)"', page):
        assert (tool, status) == ("resolve", "refused")


def test_a_bad_filter_or_paging_value_is_a_400_that_echoes_nothing(
    web_engine: Engine, app: Any
) -> None:
    client = approver(web_engine, app)
    marker = "marker" + secrets.token_hex(4)
    for query in (
        f"tool={marker}",
        f"status={marker}",
        f"before={marker}",
        f"size={marker}",
        "before=-5",
        "size=-1",
        "size=0",
        f"size={MAX_CALL_PAGE + 1}",
        "size=99999999999999999999",
        "before=99999999999999999999",
        "before=1_0",
        "size=%EF%BC%91%EF%BC%92",  # fullwidth digits
        "before=0",
        "tool=SEARCH",
    ):
        response = client.get("/logs/tool-calls?" + query)
        assert response.status_code == 400, query
        assert marker not in response.text, query
        assert 'role="alert"' in response.text
        assert "<table" not in response.text


def test_paging_goes_by_row_id_and_keeps_the_filters(web_engine: Engine, app: Any) -> None:
    ids = add_rows(web_engine, [{"tool": "get_definition", "status": "error"} for _ in range(5)])
    client = approver(web_engine, app)
    first = client.get(
        f"/logs/tool-calls?tool=get_definition&status=error&size=2&before={ids[-1] + 1}"
    )
    assert listed(first.text) == [ids[4], ids[3]]
    older = re.search(r'href="([^"]+)" data-field="older"', first.text)
    assert older
    href = older.group(1).replace("&amp;", "&")
    assert "tool=get_definition" in href and "status=error" in href and "size=2" in href
    assert f"before={ids[3]}" in href
    second = client.get(href)
    assert listed(second.text) == [ids[2], ids[1]]
    # A page that reaches the end has no link, and rows added meanwhile do not move it.
    add_rows(web_engine, [{"tool": "get_definition", "status": "error"}])
    again = client.get(href)
    assert listed(again.text) == [ids[2], ids[1]]
    last = client.get(f"/logs/tool-calls?tool=get_definition&status=error&before={ids[1]}&size=100")
    assert 'data-field="older"' not in last.text
    assert ids[0] in listed(last.text)


def test_a_page_never_holds_more_than_the_largest_size(web_engine: Engine, app: Any) -> None:
    add_rows(web_engine, [{"tool": "resolve"} for _ in range(MAX_CALL_PAGE + 3)])
    page = approver(web_engine, app).get(f"/logs/tool-calls?size={MAX_CALL_PAGE}").text
    assert len(listed(page)) == MAX_CALL_PAGE
    assert 'data-field="older"' in page
    default = approver(web_engine, app).get("/logs/tool-calls").text
    assert len(listed(default)) == 50


def test_a_call_the_service_logged_is_in_the_log(web_engine: Engine, app: Any) -> None:
    viewer = w.make_user(web_engine, "viewer")
    caller = Caller(user_id=viewer.id, role="viewer", channel="web")
    with pytest.raises(ServiceError):
        app.state.services.get_definition(caller, "metric:no_such_metric_" + secrets.token_hex(3))
    page = approver(web_engine, app).get("/logs/tool-calls?tool=get_definition").text
    assert viewer.email in page
    assert re.search(r'data-tool="get_definition" data-status="(refused|error)"', page)


# --- the stored text is untrusted ---


def test_stored_text_is_shown_as_text_clipped_and_with_hidden_characters_marked(
    web_engine: Engine, app: Any
) -> None:
    attack = "</td></tr><script>alert(1)</script>\"'<img src=x onerror=alert(2)>"
    bidi, zero, nbsp = chr(0x202E), chr(0x200B), chr(0x00A0)
    email = f'a"{secrets.token_hex(3)}<b>' + chr(0x202E) + "@demo.example"
    user = accounts.create_user(web_engine, email, "N", "viewer", (), w.PASSWORD)
    token = accounts.create_token(web_engine, user.email, "tok</td><script>x</script>" + bidi)
    big = "z" * (JSON_CLIP + 500)
    ids = add_rows(
        web_engine,
        [
            {
                "tool": "search",
                "user_id": user.id,
                "token_id": token.id,
                "error_code": "E</td><script>" + zero,
                "request": {"query": attack + bidi + zero + nbsp},
                "result": {"ids": [attack + bidi + zero]},
            },
            {"tool": "resolve", "request": {"question": big}},
            {"tool": "resolve", "request": {"question": "short"}},
        ],
    )
    html = approver(web_engine, app).get(f"/logs/tool-calls?size=3&before={ids[-1] + 1}").text
    assert listed(html) == [ids[2], ids[1], ids[0]]
    assert "<script>alert" not in html and "<img src=x" not in html
    assert "<script>x</script>" not in html and "<b>@demo" not in html
    assert "&lt;/td&gt;&lt;/tr&gt;&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;img src=x onerror=alert(2)&gt;" in html
    for mark in ("U+202E", "U+200B", "U+00A0"):
        assert f"&lt;{mark}&gt;" in html, mark
    for char in (bidi, zero, nbsp):
        assert char not in html
    # The email and the result block are made visible too.
    assert html.count("&lt;U+202E&gt;") >= 4  # the request, the result, the email, the token
    detail = detail_of(html, ids[0])
    assert detail.count("<U+202E>") >= 2 and "<U+200B>" in detail  # request and result
    # A long request is cut at a fixed size and says so; a short one is not marked.
    big_block = detail_of(html, ids[1])
    assert 'data-field="request-clipped"' in big_block and "clipped" in big_block
    assert big[: JSON_CLIP - 40] in big_block and big not in big_block
    assert "request-clipped" not in detail_of(html, ids[2])


def test_the_time_is_shown_in_utc_when_the_database_session_is_not(
    web_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    moment = datetime(2026, 11, 21, 12, 47, 51, tzinfo=timezone(timedelta(hours=7)))
    (row_id,) = add_rows(web_engine, [{"at": moment, "tool": "resolve"}])
    monkeypatch.setenv("PGTZ", "Asia/Jakarta")  # libpq reads it for the application's connections
    app = w.make_app(web_engine.url)
    try:
        with app.state.services._engine.connect() as connection:
            assert connection.execute(text("SHOW timezone")).scalar_one() == "Asia/Jakarta"
            shown = connection.execute(
                select(tool_call_log.c.at).where(tool_call_log.c.id == row_id)
            ).scalar_one()
            assert shown.utcoffset() == timedelta(hours=7)  # the session gives local time
        page = approver(web_engine, app).get(f"/logs/tool-calls?size=1&before={row_id + 1}").text
    finally:
        app.state.services.dispose()
    assert "2026-11-21 05:47:51" in page and "12:47:51" not in page
    assert moment.astimezone(UTC).hour == 5


def test_reading_the_log_writes_no_row(web_engine: Engine, app: Any) -> None:
    client = approver(web_engine, app)
    with web_engine.connect() as connection:
        before = connection.execute(select(func.count()).select_from(tool_call_log)).scalar_one()
    for _ in range(2):
        assert client.get("/logs/tool-calls?tool=search").status_code == 200
    with web_engine.connect() as connection:
        after = connection.execute(select(func.count()).select_from(tool_call_log)).scalar_one()
    assert after == before


# --- the indexes of migration 0003 ---


def test_migration_0003_adds_two_indexes_and_removes_them_again(
    empty_database: URL, engine: Engine
) -> None:
    url = empty_database.render_as_string(hide_password=False)
    wanted = {"ix_tool_call_log_tool_id", "ix_tool_call_log_status_id"}

    def indexes() -> set[str]:
        with engine.connect() as connection:
            return set(
                connection.execute(
                    text("SELECT indexname FROM pg_indexes WHERE tablename = 'tool_call_log'")
                ).scalars()
            )

    migrate.upgrade(url)
    assert wanted <= indexes() and "ix_tool_call_log_at" in indexes()
    migrate.downgrade(url, "0002")
    assert not wanted & indexes() and "ix_tool_call_log_at" in indexes()
    migrate.upgrade(url)
    assert wanted <= indexes()
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            connection.execute(
                text(
                    "EXPLAIN SELECT id FROM tool_call_log WHERE tool = 'resolve' "
                    "ORDER BY id DESC LIMIT 51"
                )
            ).scalars()
        )
    assert "ix_tool_call_log_tool_id" in plan


def test_a_deeply_nested_request_is_shown_compactly_and_cheaply(
    web_engine: Engine, app: Any
) -> None:
    nested: Any = "leaf"
    for _ in range(400):
        nested = [nested]
    (row_id,) = add_rows(web_engine, [{"request": nested}])
    began = time.monotonic()
    response = approver(web_engine, app).get(f"/logs/tool-calls?size=1&before={row_id + 1}")
    assert response.status_code == 200 and time.monotonic() - began < 5
    assert len(response.text) < 60_000  # an indented dump would be about 160,000 characters
    assert "leaf" in detail_of(response.text, row_id)
