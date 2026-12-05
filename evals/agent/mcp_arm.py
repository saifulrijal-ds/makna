"""Arm M: Makna over MCP (docs/EVALS.md section 5.1).

The four Makna tools are reached over MCP with the SDK's own client over Streamable HTTP, as any
agent would reach them, against a running Makna server: `MAKNA_URL` (the base URL; `/mcp` is
appended, as the `makna mcp` bridge does) and a token from `MAKNA_EVAL_TOKEN` (the environment
only, never an option). The declarations the model sees come from the server's `list_tools`, so
they cannot drift from the server's; the server's own instructions go into the system prompt. Plus
`run_sql`, the same function as arm R's, to run the SQL Makna compiles (Makna runs none, D-21).

The evals run as their own user with a clearly named token (`agent-eval@eval.example`, role
viewer; docs/EVALS.md section 5.5), because the tool-call log has no user filter.

The loop is plain synchronous code and the SDK's client is asynchronous, so the session lives in
a thread of its own that runs one event loop; `call` hands a request to it and waits. A tool that
answers with an error is a normal result (the model should read Makna's actionable errors, DR-7);
a failure to reach the server is `HarnessError('mcp_error')`.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import httpx2
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CONNECTION_CLOSED, REQUEST_TIMEOUT, TextContent

from evals.agent.model import HarnessError, SetupError, ToolDecl
from evals.agent.tools import RUN_SQL, SqlTool, error_result
from makna.mcp.bridge import BridgeSettingsError, settings_from

URL_VARIABLE = "MAKNA_URL"
TOKEN_VARIABLE = "MAKNA_EVAL_TOKEN"
CONNECT_SECONDS = 60.0
CALL_SECONDS = 120.0


def endpoint_from(environ: dict[str, str] | Any) -> tuple[str, str]:
    """The MCP endpoint and the token from `MAKNA_URL` and `MAKNA_EVAL_TOKEN`. Raises
    `SetupError` naming the variable, never a value."""
    try:
        return settings_from(
            {
                "MAKNA_URL": environ.get(URL_VARIABLE, ""),
                "MAKNA_TOKEN": environ.get(TOKEN_VARIABLE, ""),
            }
        )
    except BridgeSettingsError as error:
        text = str(error).replace("MAKNA_TOKEN", TOKEN_VARIABLE)
        raise SetupError(text) from None


EXPECTED_TOOLS = (
    "makna_search",
    "makna_get_definition",
    "makna_list_related",
    "makna_compile_query",
)
"""The four tools of arm M (DR-7). The harness refuses a server that lists any other set: a tool
that is added or missing changes what the comparison measures."""


def check_tools(session: McpSession) -> None:
    """Raises `SetupError` unless the server lists exactly `EXPECTED_TOOLS` (names only)."""
    listed = sorted(tool.name for tool in session.tools)
    if listed != sorted(EXPECTED_TOOLS):
        extra = sorted(set(listed) - set(EXPECTED_TOOLS))
        missing = sorted(set(EXPECTED_TOOLS) - set(listed))
        raise SetupError(
            "the Makna server of MAKNA_URL does not list exactly the four Makna tools "
            f"(unexpected: {', '.join(extra) or 'none'}; missing: {', '.join(missing) or 'none'})"
        )


class McpSession:
    """One MCP client session, kept open for the whole run."""

    def __init__(self, endpoint: str, token: str) -> None:
        self._endpoint = endpoint
        self._token = token
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._client: Client | None = None
        self._failure = ""
        self.tools: list[ToolDecl] = []
        self.instructions = ""

    def __enter__(self) -> McpSession:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._main = asyncio.run_coroutine_threadsafe(self._serve(), self._loop)
        if not self._ready.wait(CONNECT_SECONDS) or self._failure:
            self.close()
            raise SetupError(
                "cannot use the Makna server of MAKNA_URL with the token of "
                f"{TOKEN_VARIABLE} ({self._failure or 'TimeoutError'}); check the URL, that "
                "the server is up, and that the token is valid"
            )
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    async def _serve(self) -> None:
        self._stop = asyncio.Event()
        try:
            async with httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=httpx2.Timeout(30.0, read=CALL_SECONDS),
                follow_redirects=False,
            ) as http:
                async with Client(streamable_http_client(self._endpoint, http_client=http)) as c:
                    self._client = c
                    self.instructions = c.instructions or ""
                    cursor: str | None = None
                    while True:
                        page = await c.list_tools(cursor=cursor)
                        self.tools += [
                            ToolDecl(t.name, t.description or "", dict(t.input_schema))
                            for t in page.tools
                        ]
                        cursor = page.next_cursor
                        if not cursor:
                            break
                    self._ready.set()
                    await self._stop.wait()
        except Exception as error:  # reported by class only
            self._failure = type(error).__name__
            raise
        finally:
            self._client = None
            self._ready.set()

    def close(self) -> None:
        loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            return
        if self._stop is not None:
            loop.call_soon_threadsafe(self._stop.set)
        main = getattr(self, "_main", None)
        if main is not None:
            try:
                main.result(timeout=30)
            except Exception:  # a failed close has nothing left to do
                pass
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=10)
        loop.close()
        self._loop = self._thread = None

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """The text of the tool's result (an error result as it is). Raises
        `HarnessError('mcp_error')` when the server cannot be reached."""
        client, loop = self._client, self._loop
        if client is None or loop is None:
            raise HarnessError("mcp_error")
        try:
            result = asyncio.run_coroutine_threadsafe(
                client.call_tool(name, arguments), loop
            ).result(CALL_SECONDS + 10)
        except MCPError as error:
            if error.code in (CONNECTION_CLOSED, REQUEST_TIMEOUT):
                raise HarnessError("mcp_error") from None  # the server is gone or too slow
            # a refusal of the call itself (an unknown tool, arguments that do not fit): the model
            # reads it and tries again, as it does with a tool's own error
            return error_result(f"the call was refused: {error.error.message}")
        except Exception:  # the class is the only thing kept
            raise HarnessError("mcp_error") from None
        texts = [block.text for block in result.content if isinstance(block, TextContent)]
        return "\n".join(texts)


class MaknaToolbox:
    """The tools of arm M: the server's own and `run_sql`."""

    def __init__(self, session: McpSession, sql: SqlTool) -> None:
        self._session = session
        self._sql = sql
        self._names = {tool.name for tool in session.tools}
        self.declarations = (*session.tools, RUN_SQL)
        self.instructions = session.instructions

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "run_sql":
            return self._sql.call(arguments)
        if name not in self._names:
            return error_result(f"there is no tool named {name!r}")
        return self._session.call(name, arguments)
