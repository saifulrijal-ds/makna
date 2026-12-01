"""The tool-call log, read for `/logs/tool-calls` (GOV-2, D-24, ARCHITECTURE sections 13 and 14).

`read_tool_calls` is the one reader of `tool_call_log`. It needs `SEE_TOOL_CALL_LOG` (approver and
admin; a curator may see the audit log but not this one, because the requests are free text that
agents and users typed), and it never writes a row: reading the log is not a tool call.

- Rows come newest first (`id` descending), by keyset: `before` is a row id, only older rows
  come back, and `ToolCallPage.older` is the `before` of the next page. A page is stable while
  rows are added.
- `tool` is one of `calllog.TOOLS` and `status` one of `calllog.STATUSES`; anything else is
  `INVALID_INPUT` and is not echoed. The filters use the indexes of migration 0003.
- `request` and `result` are what the log stored (the request after redaction), written out as
  indented JSON and clipped to `JSON_CLIP` characters. Nothing is re-run or un-redacted. Every
  text here was written by an agent or a user: the page shows it as text and nothing else.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError

from makna.index.tables import api_token, app_user, tool_call_log
from makna.services import permissions
from makna.services.caller import Caller
from makna.services.calllog import STATUSES, TOOLS
from makna.services.errors import ServiceError, ServiceErrorCode, invalid_input

logger = logging.getLogger(__name__)

DEFAULT_CALL_PAGE = 50
MAX_CALL_PAGE = 100
JSON_CLIP = 3000
"""Characters of a request or result shown; a longer one is cut and marked `clipped`."""
MAX_ID = 2**62


@dataclass(frozen=True)
class ToolCallRow:
    """One `tool_call_log` row. Every text is untrusted."""

    id: int
    at: datetime
    channel: str
    tool: str
    status: str
    error_code: str | None
    duration_ms: int | None
    user_email: str | None
    token_name: str | None
    request: str
    request_clipped: bool
    result: str
    result_clipped: bool


@dataclass(frozen=True)
class ToolCallPage:
    rows: tuple[ToolCallRow, ...]
    older: int | None
    """The `before` value that gives the next, older page; None when this is the last one."""


MAX_INDENT_DEPTH = 20
"""Nesting deeper than this is shown compactly: the indentation of a deep value grows with its
depth on every line, so an indented dump of a value nested a thousand deep would be millions of
characters before it is cut."""


def _depth(compact: str) -> int:
    """The deepest bracket nesting of compact JSON text (brackets inside strings not counted)."""
    deepest = depth = 0
    in_string = escaped = False
    for char in compact:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            deepest = max(deepest, depth)
        elif char in "]}":
            depth -= 1
    return deepest


def _block(value: Any) -> tuple[str, bool]:
    """`value` as indented JSON, cut to `JSON_CLIP` characters; whether it was cut. The size is
    checked on the compact form first, and a value that is large or deeply nested is shown
    compactly, so nothing big is built only to be cut."""
    if value is None:
        return "", False
    try:
        compact = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(compact) > JSON_CLIP:
            return compact[:JSON_CLIP], True
        if _depth(compact) > MAX_INDENT_DEPTH:
            return compact, False
        text = json.dumps(value, indent=2, ensure_ascii=False)
        return text[:JSON_CLIP], len(text) > JSON_CLIP
    except (TypeError, ValueError, RecursionError):
        return "[the stored value cannot be shown]", False


def read_tool_calls(
    engine: Engine,
    caller: Caller,
    *,
    tool: str | None = None,
    status: str | None = None,
    before: int | None = None,
    size: int = DEFAULT_CALL_PAGE,
) -> ToolCallPage:
    """A page of the log, newest first. `PERMISSION_DENIED` unless the caller may see the
    tool-call log (checked before any argument is read); `INVALID_INPUT` for a `tool`, `status`,
    `before`, or `size` outside what is described above."""
    permissions.require(caller, permissions.Permission.SEE_TOOL_CALL_LOG)
    if tool is not None and tool not in TOOLS:
        raise invalid_input("tool", "one of the tools Makna logs")
    if status is not None and status not in STATUSES:
        raise invalid_input("status", "one of ok, refused, error")
    if before is not None and (
        isinstance(before, bool) or not isinstance(before, int) or not 1 <= before < MAX_ID
    ):
        raise invalid_input("before", "the id of a row")
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= MAX_CALL_PAGE:
        raise invalid_input("size", f"a whole number from 1 to {MAX_CALL_PAGE}")
    statement = (
        select(
            tool_call_log.c.id,
            tool_call_log.c.at,
            tool_call_log.c.channel,
            tool_call_log.c.tool,
            tool_call_log.c.status,
            tool_call_log.c.error_code,
            tool_call_log.c.duration_ms,
            tool_call_log.c.request,
            tool_call_log.c.result,
            app_user.c.email.label("user_email"),
            api_token.c.name.label("token_name"),
        )
        .select_from(
            tool_call_log.outerjoin(app_user, app_user.c.id == tool_call_log.c.user_id).outerjoin(
                api_token, api_token.c.id == tool_call_log.c.token_id
            )
        )
        .order_by(tool_call_log.c.id.desc())
        .limit(size + 1)
    )
    if tool is not None:
        statement = statement.where(tool_call_log.c.tool == tool)
    if status is not None:
        statement = statement.where(tool_call_log.c.status == status)
    if before is not None:
        statement = statement.where(tool_call_log.c.id < before)
    try:
        with engine.connect() as connection:
            found = connection.execute(statement).all()
    except SQLAlchemyError as error:
        logger.error("tool-call log: it cannot be read (%s)", type(error).__name__)
        raise ServiceError(ServiceErrorCode.INTERNAL, "The tool-call log cannot be read.") from None
    rows: list[ToolCallRow] = []
    for row in found[:size]:
        request, request_clipped = _block(row.request)
        result, result_clipped = _block(row.result)
        rows.append(
            ToolCallRow(
                row.id,
                row.at,
                row.channel,
                row.tool,
                row.status,
                row.error_code,
                row.duration_ms,
                row.user_email,
                row.token_name,
                request,
                request_clipped,
                result,
                result_clipped,
            )
        )
    return ToolCallPage(tuple(rows), rows[-1].id if len(found) > size and rows else None)
