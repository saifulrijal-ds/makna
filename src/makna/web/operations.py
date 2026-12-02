"""The tool-call log and the catalog administration pages (GOV-2, SEM-4, ARCHITECTURE section 13):
`/logs/tool-calls` and `/admin/catalog` with its two buttons.

- **Who.** `/logs/tool-calls` is for a caller who may see the tool-call log
  (`permissions.can_see_tool_call_log`: approver and admin, D-24); the audit permission is not
  reused, because a curator may read the audit log but the requests of this log are free text that
  agents and users typed. `/admin/catalog` and its two POST routes are for a caller who may manage
  (the admin). Everyone else gets the 403 page on every route, GET and POST, before a query
  parameter is read. The services check the same permission again.
- **Reads** are `Services.tool_calls` and `CatalogAdmin.overview`: they run in a worker thread,
  take no lock, and write nothing. A GET changes nothing.
- **The two buttons** start a sync in a worker thread of its own (`CatalogAdmin.start_*`): one at
  a time per process (a second click is refused with `?problem=running`), and the request waits
  for it at most `SYNC_WAIT_SECONDS`. Past that the answer is `?done=running`, which says the sync
  is still running, and the sync goes on; it is never stopped, and nothing is started twice for one
  click. The form carries no source, path, or option: the source is `[catalog]` of the
  configuration.
- **Every answer of a button is a 303** to `GET /admin/catalog` with a key of a fixed text, so a
  reload repeats a GET.
- **Failures** are shown by class, with the fixed message of the service. No exception text, path,
  URL, or catalog value reaches a page or a log line.
- **Escaping.** Autoescape is on, nothing is marked safe, and every stored text (a request, an
  email, a token name, a reference issue's message) goes through the filter `visible` or
  `visible_lines`.
- **Logging.** The services log one info line per sync (user id, which sync, outcome class,
  seconds). Admin actions write no `audit_event` row (ARCHITECTURE section 13).
"""

from __future__ import annotations

import concurrent.futures
import functools
import logging
import re
from typing import Any
from urllib.parse import quote, urlencode

import anyio.to_thread
from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.responses import RedirectResponse, Response

from makna.services import ServiceError, ServiceErrorCode, permissions
from makna.services.call_reader import DEFAULT_CALL_PAGE, JSON_CLIP, MAX_CALL_PAGE
from makna.services.calllog import STATUSES, TOOLS
from makna.services.catalog_admin import (
    INTENTS_SHOWN,
    ISSUES_SHOWN,
    PROBLEMS,
    REWRITTEN_MESSAGE,
    RUNS_SHOWN,
    CatalogAdmin,
    CatalogOverview,
    problem_error,
)
from makna.services.editing import is_object_id
from makna.web.common import Problem, problem_of, run_in_thread, status_of, utc_text
from makna.web.editor import VIEW_PREFIX
from makna.web.pages import WebContext
from makna.web.routes import _signed_in, _state, require_manager

logger = logging.getLogger(__name__)

SYNC_WAIT_SECONDS = 30.0
"""How long a click on a sync button waits for the sync before the page says it is still running."""
NOTICES = {
    "catalog-synced": "The catalog was synced. The new run and the open issues are listed below.",
    "index-synced": "The definitions were synced and the index was rebuilt.",
}
STILL_RUNNING = (
    "The sync is still running. It goes on without this page; its state and, when it ends, "
    "its result are shown below."
)
NOTICES["running"] = STILL_RUNNING
_ID = re.compile(r"[0-9]{1,18}")

logs_router = APIRouter()
catalog_router = APIRouter(prefix="/admin/catalog", dependencies=[Depends(require_manager)])


def _admin(request: Request) -> CatalogAdmin:
    return _state(request).services.catalog_admin


# --- the tool-call log -----------------------------------------------------------------------


def _guard_tool_log(request: Request) -> WebContext:
    context = _signed_in(request)
    if not permissions.can_see_tool_call_log(context.caller):
        raise HTTPException(status_code=403)
    return context


def _calls_link(tool: str, status: str, before: int | None, size: int | None = None) -> str:
    fields = {k: v for k, v in (("tool", tool), ("status", status)) if v}
    if before is not None:
        fields["before"] = str(before)
    if size is not None and size != DEFAULT_CALL_PAGE:
        fields["size"] = str(size)
    return "/logs/tool-calls" + (f"?{urlencode(fields)}" if fields else "")


def _bad_filter(field: str) -> Problem:
    return Problem(
        str(ServiceErrorCode.INVALID_INPUT),
        "That filter cannot be used.",
        f"{field}: a whole number is needed.",
    )


def _whole(text: str) -> int | None:
    """A non-negative whole number written with ASCII digits, else None (no sign, no spaces, no
    other script's digits, no underscores)."""
    return int(text) if _ID.fullmatch(text) else None


@logs_router.get("/logs/tool-calls")
async def tool_calls(
    request: Request,
    tool: str = "",
    status: str = "",
    before: str = "",
    size: str = "",
) -> Response:
    context = _guard_tool_log(request)
    wanted_tool, wanted_status = tool.strip(), status.strip()
    problem: Problem | None = None
    cursor: int | None = None
    limit = DEFAULT_CALL_PAGE
    if before.strip():
        cursor = _whole(before.strip())
        if cursor is None:
            problem = _bad_filter("before")
    if size.strip():
        parsed = _whole(size.strip())
        if parsed is None:
            problem = _bad_filter("size")
        else:
            limit = parsed
    http_status = 400 if problem is not None else 200
    page = None
    if problem is None:
        try:
            page = await run_in_thread(
                "tool calls",
                "read",
                _state(request).services.tool_calls,
                context.caller,
                tool=wanted_tool or None,
                status=wanted_status or None,
                before=cursor,
                size=limit,
            )
        except ServiceError as error:
            problem = Problem(
                str(error.code),
                "That filter cannot be used."
                if error.code == ServiceErrorCode.INVALID_INPUT
                else "The tool-call log cannot be shown.",
                error.message
                if error.code == ServiceErrorCode.INVALID_INPUT
                else "Try again in a little while.",
            )
            http_status = status_of(error)
    rows = [{"r": row, "when": utc_text(row.at)} for row in (page.rows if page else ())]
    older = (
        _calls_link(wanted_tool, wanted_status, page.older, limit)
        if page is not None and page.older is not None
        else None
    )
    pages = _state(request).pages
    return await run_in_thread(
        "tool calls",
        "render",
        pages.render,
        request.scope,
        "tool_calls.html",
        {
            "rows": rows,
            "problem": problem,
            "tool_filter": wanted_tool if wanted_tool in TOOLS and problem is None else "",
            "status_filter": wanted_status if wanted_status in STATUSES and problem is None else "",
            "tools": TOOLS,
            "statuses": STATUSES,
            "older": older,
            "all_link": "/logs/tool-calls",
            "page_size": limit,
            "json_clip": JSON_CLIP,
            "max_page": MAX_CALL_PAGE,
        },
        status=http_status,
    )


# --- the catalog page ------------------------------------------------------------------------


def _object_page(object_id: str) -> str | None:
    kind, _, name = object_id.partition(":")
    if kind not in VIEW_PREFIX or not is_object_id(kind, name):
        return None
    return f"{VIEW_PREFIX[kind]}/{quote(name, safe='')}"


async def _catalog_page(
    request: Request,
    context: WebContext,
    *,
    problem: Problem | None = None,
    notice: str | None = None,
    status: int = 200,
) -> Response:
    overview: CatalogOverview | None = None
    shown_problem = problem
    shown_status = status
    try:
        overview = await run_in_thread(
            "catalog", "overview", _admin(request).overview, context.caller
        )
    except ServiceError as error:
        if shown_problem is None:
            shown_problem = problem_of(error)
            shown_status = status_of(error)
    issues: list[dict[str, Any]] = []
    if overview is not None:
        issues = [
            {
                "i": issue,
                "href": _object_page(issue.object_id) if issue.has_page else None,
                "when": utc_text(issue.opened_at),
            }
            for issue in overview.issues
        ]
    pages = _state(request).pages
    return await run_in_thread(
        "catalog",
        "render",
        pages.render,
        request.scope,
        "admin_catalog.html",
        {
            "overview": overview,
            "runs": [
                {
                    "r": run,
                    "started": utc_text(run.started_at),
                    "finished": utc_text(run.finished_at),
                }
                for run in (overview.runs if overview else ())
            ],
            "issues": issues,
            "intents": [
                {"i": intent, "when": utc_text(intent.started_at)}
                for intent in (overview.store.intents if overview else ())
            ],
            "problem": shown_problem,
            "notice": notice,
            "runs_shown": RUNS_SHOWN,
            "issues_shown": ISSUES_SHOWN,
            "intents_shown": INTENTS_SHOWN,
            "rewritten_message": REWRITTEN_MESSAGE,
            "no_repository_message": PROBLEMS["no-repository"][1],
            "last": {item.kind: item for item in (overview.last if overview else ())},
            "running": {item.kind: item for item in (overview.running if overview else ())},
        },
        status=shown_status,
    )


@catalog_router.get("")
async def catalog(request: Request, done: str = "", problem: str = "") -> Response:
    """The page. `done` and `problem` are keys of fixed texts (an unknown one shows nothing): the
    answer of every button is a redirect here, so a reload of the page repeats a GET."""
    context = _signed_in(request)
    shown = problem_of(problem_error(problem)) if problem in PROBLEMS else None
    return await _catalog_page(request, context, problem=shown, notice=NOTICES.get(done))


async def _wait(future: concurrent.futures.Future[Any]) -> bool:
    """Whether the sync finished within `SYNC_WAIT_SECONDS`. Never cancels it."""
    done, _ = await anyio.to_thread.run_sync(
        functools.partial(concurrent.futures.wait, [future], SYNC_WAIT_SECONDS)
    )
    return bool(done)


def _back(**query: str) -> Response:
    return RedirectResponse(f"/admin/catalog?{urlencode(query)}", status_code=303)


def _key(error: BaseException) -> str:
    """The key of the problem of a service error, `other` for anything else."""
    if isinstance(error, ServiceError):
        key = error.details.get("problem")
        if isinstance(key, str) and key in PROBLEMS:
            return key
    return "other"


async def _sync(request: Request, which: str, done: str) -> Response:
    """Start a sync and wait for it. **Every answer is a 303** to `GET /admin/catalog` (post,
    redirect, get): `?done=<key>` for a success and for "still running", `?problem=<key>` for a
    refusal or a failure. A reload of the page that follows therefore repeats a GET, never the
    POST that starts a sync."""
    context = _signed_in(request)
    admin = _admin(request)
    start = admin.start_catalog_sync if which == "catalog" else admin.start_index_sync
    try:
        future = await run_in_thread("catalog", f"start {which} sync", start, context.caller)
    except ServiceError as error:
        return _back(problem=_key(error))
    if not await _wait(future):
        return _back(done="running")
    failure = future.exception()
    if failure is None:
        return _back(done=done)
    if not isinstance(failure, ServiceError):
        # The services raise only `ServiceError`; anything else is a mistake of ours. Its class
        # is logged, never its text.
        logger.error("web: %s sync ended with %s", which, type(failure).__name__)
    return _back(problem=_key(failure))


@catalog_router.post("/sync")
async def catalog_sync(request: Request) -> Response:
    return await _sync(request, "catalog", "catalog-synced")


@catalog_router.post("/index-sync")
async def index_sync(request: Request) -> Response:
    return await _sync(request, "index", "index-synced")
