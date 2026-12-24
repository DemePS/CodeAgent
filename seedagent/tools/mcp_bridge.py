"""MCP (Model Context Protocol) client support: connects to the servers configured in mcp_config,
discovers their tools, and registers each one with the agent's own tool registry (register_tool).

The MCP SDK is async-only (anyio); the rest of the agent is synchronous. The bridge is the one place
that crosses that line: a single background thread runs a dedicated asyncio event loop that owns
every server connection for the life of the process, and the functions below hop onto it with
run_coroutine_threadsafe and block for the result -- nothing elsewhere in the codebase needs to know
MCP is async."""

import asyncio
import atexit
import contextlib
import logging
import sys
import threading

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from .. import state
from ..common import ToolError
from . import register_tool

CALL_TIMEOUT_SECONDS = 120
CONNECT_TIMEOUT_SECONDS = 30
# Extra slack given to the _run() calls that start or stop a server's task, on top of
# CONNECT_TIMEOUT_SECONDS: on a timeout, that task still has to be cancelled and awaited (so it can
# close its own connection -- see _start_server), and that teardown must have time to finish before
# the _run() call itself gives up.
_SHUTDOWN_GRACE_SECONDS = 10

_loop: asyncio.AbstractEventLoop | None = None
_loop_lock = threading.Lock()
_shutting_down_flag = False  # set by the atexit hook below: the interpreter is tearing down


def _shutting_down() -> bool:
    """True while the interpreter is exiting: an asyncio loop can no longer schedule work."""
    return _shutting_down_flag or sys.is_finalizing()


_sessions: dict[str, ClientSession] = {}  # server name -> its live session, kept open for the process
_connected: set[str] = set()  # server names already connected and registered (connect_configured_servers is idempotent)


def _ensure_loop() -> asyncio.AbstractEventLoop:
    """The bridge's event loop, started lazily on first use and kept running for the process (closing
    MCP sessions one at a time, by hand, is simpler and safer than tearing the loop down and back up)."""
    global _loop
    with _loop_lock:
        if _loop is not None and not _loop.is_closed():
            return _loop
        ready = threading.Event()

        def run() -> None:
            global _loop
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            _loop = loop
            ready.set()
            loop.run_forever()

        threading.Thread(target=run, name="mcp-bridge", daemon=True).start()
        ready.wait()
        return _loop


def _run(coro, timeout: float):
    """Run `coro` on the bridge loop from any (sync) thread and return its result."""
    future = asyncio.run_coroutine_threadsafe(coro, _ensure_loop())
    return future.result(timeout=timeout)


async def _connect_one(name: str, cfg: dict, stack) -> ClientSession:
    """Open a server's transport and MCP session into `stack` (its AsyncExitStack), so the connection
    outlives this coroutine and is closed later, in one place, by the same task (see _serve_one)."""
    if "url" in cfg:
        read, write, *_ = await stack.enter_async_context(streamable_http_client(cfg["url"]))
    else:
        params = StdioServerParameters(command=cfg["command"], args=cfg.get("args", []), env=cfg.get("env"))
        read, write = await stack.enter_async_context(stdio_client(params))
    session = await stack.enter_async_context(ClientSession(read, write))
    await asyncio.wait_for(session.initialize(), timeout=CONNECT_TIMEOUT_SECONDS)
    return session


async def _serve_one(name: str, cfg: dict, ready: "asyncio.Future", stop: asyncio.Event) -> None:
    """The long-lived task that owns one server's connection for its whole life.

    The transports MCP uses (stdio_client, streamable_http_client) open anyio cancel scopes that must
    be exited by the very task that entered them. Running everything -- connect, list tools, serve
    calls, close -- in this one task (instead of a fresh task per _run() call) is what guarantees that.
    It connects, lists tools, reports readiness through `ready` (success or failure), then waits for
    `stop` before its `async with` unwinds and closes the connection itself."""
    async with contextlib.AsyncExitStack() as stack:
        try:
            session = await _connect_one(name, cfg, stack)
            tools = (await session.list_tools()).tools
        except Exception as e:
            if not ready.done():
                ready.set_exception(e)
            return
        if not ready.done():
            ready.set_result((session, tools))
        await stop.wait()


async def _start_server(name: str, cfg: dict):
    """Start `_serve_one` and wait for it to report ready or failure. On timeout, cancel the task and
    wait for it to finish (so it gets to close its own connection) before giving up on this server."""
    ready: "asyncio.Future" = asyncio.get_running_loop().create_future()
    stop = asyncio.Event()
    task = asyncio.create_task(_serve_one(name, cfg, ready, stop))
    try:
        session, tools = await asyncio.wait_for(ready, timeout=CONNECT_TIMEOUT_SECONDS)
    except Exception:
        task.cancel()
        # Awaiting a task we just cancelled raises asyncio.CancelledError, a BaseException (not an
        # Exception since Python 3.8): suppress it too, or it would replace the TimeoutError/connect
        # error we are about to re-raise below.
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await task
        raise
    return session, tools, task, stop


async def _stop_one(task: "asyncio.Task", stop: asyncio.Event) -> None:
    """Tell `_serve_one` to stop and wait for it to finish closing its own connection."""
    stop.set()
    await task


def _real_error(e: BaseException) -> BaseException:
    """Unwrap a single-cause ExceptionGroup: anyio's TaskGroups (inside the MCP transports) raise one
    when the transport fails, and logging it as "unhandled errors in a TaskGroup" hides the actual
    cause (e.g. the "Connection closed" of a server that died at startup)."""
    while True:
        causes = getattr(e, "exceptions", None)
        if not causes or len(causes) != 1:
            return e
        e = causes[0]


# Each connected server's long-lived task and the Event that tells it to stop (see _serve_one). A
# plain dict instead of a module-level pair: `connect_configured_servers` can be called more than once
# (e.g. a new project), and a server already connected is left alone (see _connected).
_tasks: dict[str, tuple["asyncio.Task", asyncio.Event]] = {}


def _content_blocks(result: types.CallToolResult) -> list[dict]:
    """MCP content (TextContent, ImageContent; embedded resources are shown as their text/description,
    not fetched) converted to the content blocks a tool_result may carry."""
    blocks = []
    for item in result.content:
        if isinstance(item, types.TextContent):
            blocks.append({"type": "text", "text": item.text})
        elif isinstance(item, types.ImageContent):
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": item.mime_type, "data": item.data}})
        else:  # an embedded resource or another content type: show what we can as text
            text = getattr(item, "text", None) or getattr(getattr(item, "resource", None), "text", None)
            blocks.append({"type": "text", "text": text or f"[{type(item).__name__}, not shown]"})
    return blocks or [{"type": "text", "text": "(no content)"}]


def _make_handler(server: str, tool: types.Tool):
    """The sync handler registered for one MCP tool: runs the call on the bridge loop, confirms first
    unless the server marked the tool read-only, and turns an MCP/tool error into a ToolError."""
    read_only = bool(tool.annotations and tool.annotations.read_only_hint)

    def handler(**kwargs):
        if not read_only:
            label = f"{server}.{tool.name}"
            if state.auto_mode:
                state.ui.status(f"(autonomous mode: calling {label} without asking)")
            elif state.ui.confirm(f"\nAllow the MCP tool {label} to run with {kwargs!r}?") != "yes":
                raise ToolError(f"The user declined to run {label}.")
        try:
            result = _run(_sessions[server].call_tool(tool.name, kwargs), timeout=CALL_TIMEOUT_SECONDS)
        except MCPError as e:
            raise ToolError(f"{server}.{tool.name}: {e}") from e
        except TimeoutError as e:
            raise ToolError(f"{server}.{tool.name} timed out after {CALL_TIMEOUT_SECONDS}s.") from e
        if result.is_error:
            raise ToolError(f"{server}.{tool.name}: {_content_blocks(result)[0].get('text', 'error')}")
        return _content_blocks(result)

    handler.__name__ = f"mcp_{server}_{tool.name}"
    return handler


def _qualified_schema(server: str, tool: types.Tool) -> dict:
    schema = dict(tool.input_schema) if tool.input_schema else {"type": "object", "properties": {}}
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    description = tool.description or f"Tool {tool.name!r} from the MCP server {server!r}."
    return {"name": f"mcp__{server}__{tool.name}", "description": description, "input_schema": schema}


def connect_configured_servers(configs: dict[str, dict]) -> list[str]:
    """Connect to every configured MCP server not already connected, discover its tools, and register
    each with register_tool (mcp__<server>__<tool>). Returns the names of the servers that failed to
    connect (logged, never raised: one bad server must not stop the agent from starting)."""
    log = logging.getLogger("seedagent.mcp")
    failed = []
    for name, cfg in configs.items():
        if name in _connected:
            continue
        try:
            session, tools, task, stop = _run(
                _start_server(name, cfg), timeout=CONNECT_TIMEOUT_SECONDS + _SHUTDOWN_GRACE_SECONDS
            )
        except Exception as e:
            real = _real_error(e)
            log.warning("MCP server %r: could not connect (%s: %s)", name, type(real).__name__, real)
            failed.append(name)
            continue
        _sessions[name] = session
        _tasks[name] = (task, stop)
        _connected.add(name)
        for tool in tools:
            try:
                register_tool(_qualified_schema(name, tool), _make_handler(name, tool))
            except (ValueError, TypeError) as e:
                # e.g. a tool name register_tool's naming rules reject, or two servers offering the
                # same tool name: skip that one tool, the rest of this server's tools still work.
                log.warning("MCP server %r: tool %r not registered (%s)", name, tool.name, e)
    return failed


def close_all() -> None:
    """Close every MCP session and its transport (process exit; also used by tests)."""
    if _shutting_down():
        # Interpreter shutdown: the bridge loop's default executor is already gone, so scheduling
        # _stop_one there raises "cannot schedule new futures after shutdown". The daemon thread and
        # the server processes die with the interpreter anyway; just forget the bookkeeping.
        _tasks.clear()
        _sessions.clear()
        _connected.clear()
        return
    for name in list(_connected):
        entry = _tasks.pop(name, None)
        if entry is not None:
            task, stop = entry
            try:
                _run(_stop_one(task, stop), timeout=CONNECT_TIMEOUT_SECONDS + _SHUTDOWN_GRACE_SECONDS)
            except Exception:
                pass  # the server's own process may already be gone
        _sessions.pop(name, None)
    _connected.clear()


def _atexit_close_all() -> None:
    """The interpreter is going: mark it before touching the loop (atexit runs before the executor
    is shut down, so the flag is what tells close_all not to schedule anything)."""
    global _shutting_down_flag
    _shutting_down_flag = True
    close_all()


atexit.register(_atexit_close_all)
