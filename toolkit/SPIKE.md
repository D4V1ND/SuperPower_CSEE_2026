# Spike: mcp 2.3.0 + openai-agents 0.27.0 (verified 2026-12-12 against installed packages)

Verified by running a real uvicorn server and `agents.mcp.MCPServerStreamableHttp` as client:

- Low-level `mcp.server.lowlevel.Server("name", on_list_tools=..., on_call_tool=...)` has `.streamable_http_app(streamable_http_path="/", stateless_http=True, json_response=True)` and returns a Starlette app. So the low-level server CAN be served over HTTP, with explicit `types.Tool(name, description, input_schema=<registry schema>)`.
- `stateless_http=True` exists and works (no session id needed; each request is independent).
- Handlers receive `ctx.request` (the Starlette Request): headers are readable (`ctx.request.headers`), and the original URL path is readable as `ctx.request.scope["root_path"]` when the wrapper ASGI app moves the path into `root_path` and sets `path="/"`. (`ctx.request.url.path` is NOT the original path then.) DEVIATION from doc 07 ("path not readable"): no per-(bundle, case) app is needed. ONE Server and ONE session manager serve every `/bundles/{bundle}/cases/{case}/mcp`, bundle and case parsed from the path in the handler. Avoids the lazy `session_manager.run()` problem (entering it inside a request task fails with "exit cancel scope in a different task").
- Lifespan: forward ASGI `lifespan` scopes to the Starlette app; uvicorn then runs the session manager. No AsyncExitStack needed.
- `MCPServerStreamableHttp(params={"url", "headers"}, cache_tools_list=True)` connects; `list_tools()` returns the per-URL list; `call_tool` returns a result whose `is_error` is True for our error results (it does not raise).
- A `+` in the URL path (`price_guard+supplier_fallback`) arrives literally.
- Unknown path: our wrapper answers 404 before MCP.
- Caveat: a synchronous `httpx.post` in the same event loop as uvicorn deadlocks; use async clients or a thread.
- `FunctionTool(name, description, params_json_schema, on_invoke_tool(ctx, args_json) -> str, strict_json_schema=True)`. Pass `strict_json_schema=False` because our schemas have optional fields.
- Unverified: `tools/list_changed` handling by the Agents SDK; real LLM runs (no OpenAI key used).
