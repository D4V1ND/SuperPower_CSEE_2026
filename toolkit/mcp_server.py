"""MCP layer over the ToolManager (doc 07, as verified in SPIKE.md).

One low-level Server, one ASGI app. URL: /bundles/{bundle}/cases/{case_id}/mcp. Bundle and case are parsed from
the URL path inside the handlers; tools/list returns only that bundle's tools; every call goes to ToolManager.call.
Run: python -m toolkit.mcp_server  (demo database, dry-run mail).
"""
from __future__ import annotations

import asyncio
import json
import re
import socket
from contextlib import asynccontextmanager

from mcp import types
from mcp.server.lowlevel import Server

PATH_RX = re.compile(r"^/bundles/([^/]+)/cases/([^/]+)/mcp/?$")


def _route(ctx) -> tuple[str, str] | None:
    req = ctx.request
    if req is None:
        return None
    m = PATH_RX.match(req.scope.get("root_path", ""))
    return m.groups() if m else None


def _err(payload: dict) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(payload, default=str))],
                                is_error=True)


def build_server(tm) -> Server:
    async def list_tools(ctx, params):
        r = _route(ctx)
        if r is None:
            return types.ListToolsResult(tools=[])
        try:
            b = tm.get_bundle(r[0])
        except KeyError:
            return types.ListToolsResult(tools=[])
        return types.ListToolsResult(tools=[
            types.Tool(name=t.name, description=t.description, input_schema=t.input_schema) for t in b.tools])

    async def call_tool(ctx, params):
        r = _route(ctx)
        if r is None:
            return _err({"ok": False, "error": "not_allowed", "message": "bad path"})
        bundle, case_id = r
        agent_id = ctx.request.headers.get("x-agent-id", "unknown")      # label only, never authorisation
        res = tm.call(bundle, params.name, dict(params.arguments or {}), case_id, agent_id)
        body = json.dumps(res, default=str)
        return types.CallToolResult(content=[types.TextContent(type="text", text=body)],
                                    is_error=not res.get("ok", False))

    return Server("toolkit", on_list_tools=list_tools, on_call_tool=call_tool)


def build_app(tm):
    """ASGI app. 404 for malformed paths and unknown bundles before any MCP session."""
    mcp_app = build_server(tm).streamable_http_app(streamable_http_path="/", stateless_http=True,
                                                   json_response=True)

    async def not_found(send, why: str):
        await send({"type": "http.response.start", "status": 404,
                    "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": why.encode()})

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return await mcp_app(scope, receive, send)       # lifespan runs the session manager
        m = PATH_RX.match(scope["path"])
        if not m:
            return await not_found(send, "malformed path")
        try:
            tm.get_bundle(m.group(1))
        except KeyError:
            return await not_found(send, "unknown bundle")
        await mcp_app({**scope, "root_path": scope["path"].rstrip("/"), "path": "/"}, receive, send)

    return app


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@asynccontextmanager
async def running_server(tm, port: int | None = None):
    """Serve in the current event loop (same loop = same sqlite connections). Yields the base URL."""
    import uvicorn
    port = port or free_port()
    server = uvicorn.Server(uvicorn.Config(build_app(tm), host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


if __name__ == "__main__":
    from toolkit.demo import make_demo_manager
    async def _main():
        tm, _ = make_demo_manager()
        async with running_server(tm, 8765) as url:
            print("toolkit MCP server on", url, "(Ctrl+C to stop)")
            await asyncio.Event().wait()
    asyncio.run(_main())
