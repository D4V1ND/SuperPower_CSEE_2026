# 07 MCP server (draft, round 2)

Thin MCP layer over the ToolManager. Tools stay plain functions. The server (a) reads bundle and case from the connection, (b) lists that bundle, (c) routes every call through `ToolManager.call`, where all policy gates live.

**Primary path for the demo is in-process** (section 8). MCP is the transport layer on top of the same `ToolManager.call`, switched by one flag (`TRANSPORT=inproc|mcp`).

## 1. Dependencies on docs 05 and 06 (contract)

This doc is written against exactly these signatures:

```python
# doc 05, registry
registry.get(name: str) -> ToolSpec            # name, description, fn, side_effect, ...
registry.list() -> list[ToolSpec]
registry.schema_for(name: str) -> dict         # JSON Schema (draft 2020-12) of the arguments

# doc 06, ToolManager
tm.get_bundle(name: str) -> Bundle             # .name, .description, .tool_names: list[str]; "a+b" = combination
tm.call(bundle: str, tool: str, args: dict, case_id: str, agent_id: str) -> ToolResult
# ToolResult: status in {"ok","policy_blocked","invalid_args","not_in_bundle","approval_required","error"},
#             data: dict | None, error: dict | None, gate: str | None, deduplicated: bool
```

`tm.call` does bundle membership, argument validation, gates, execution, audit. The MCP layer holds no business logic. Unknown bundle: `get_bundle` raises `KeyError`.

## 2. What I verified (docs, 2026-12-12) and what is still open

Source: Python SDK docs, https://py.sdk.modelcontextprotocol.io/ (documents v2, "the current stable release line"). PyPI JSON: `mcp` latest 2.3.0.

| Confirmed | Page |
|---|---|
| `from mcp.server import MCPServer`; `@mcp.tool()` | /  |
| `mcp.streamable_http_app()` returns a Starlette app with one route `/mcp`; `streamable_http_path="/"` changes it | /run/asgi/ |
| Mounting: `Mount("/notes", app=notes.streamable_http_app())`. Mounting disables the sub-app lifespan: the host must do `async with mcp.session_manager.run():` (several servers: one `AsyncExitStack`). Without it: `RuntimeError: Task group is not initialized` | /run/asgi/ |
| Tool handler gets `ctx: Context` by annotation; `ctx.headers` (None on stdio), `ctx.request_id`, `ctx.session` (`send_tool_list_changed()`). The page warns headers are client-supplied, "never an identity" | /handlers/context/ |
| **No documented way to read the request URL path in a handler** | /handlers/context/ |
| Errors: `raise ToolError(msg)` (`mcp.server.mcpserver.exceptions`) gives `is_error=True` with the message visible to the model. Any other exception: `is_error=True`, model sees only "Error executing tool <name>". `MCPError` = JSON-RPC protocol error | /servers/handling-errors/ |
| Low-level `Server("name", on_list_tools=..., on_call_tool=...)`, handlers `async (ctx, params)`, `Tool(name, description, input_schema=dict)`, `CallToolResult(content=[TextContent(type="text", text=...)], is_error=True)`. Input schema is advertised, **not enforced** (we validate in `tm.call`). Exceptions in low-level handlers become protocol errors, so we return `is_error` results ourselves | /advanced/low-level-server/ |

Agents SDK (https://openai.github.io/openai-agents-python/mcp/): `MCPServerStreamableHttp(params={"url","headers","timeout"}, cache_tools_list=)`, `MCPServerStdio`, `Agent(mcp_servers=[...])`, `create_static_tool_filter(allowed_tool_names=, blocked_tool_names=)`, `invalidate_tools_cache()`.

**Not confirmed (spike needed before building):** `stateless_http` (not on the pages I read); how to hand a low-level `Server` to a streamable HTTP ASGI app (the pages show `streamable_http_app()` only on `MCPServer`); whether `MCPServer` can register a tool with an explicit JSON schema (needed to use `registry.schema_for`). The v2 PyPI metadata says `requires_python >=3.10`, the docs say Python 3.11+: use 3.11+.

### Consequence for passing bundle and case_id

Headers are readable (`ctx.headers`) but documented as client-supplied and not identity, and the path is not readable in a handler. So **everything goes in the URL path and is bound by closure, not read at call time**:

```
http://127.0.0.1:8765/bundles/{bundle}/cases/{case_id}/mcp
http://127.0.0.1:8765/bundles/price_guard+supplier_fallback/cases/C-2026-0417/mcp
```

`X-Agent-Id` stays an optional header, used for log labelling only (never for authorisation).

## 3. Pinned dependencies (do not edit requirements.txt here, add these)

```
mcp>=2.3.0,<3        # server (MCPServer) and client; Python 3.11+ recommended
openai-agents>=0.27  # MCPServerStreamableHttp, tool filters (PyPI latest seen: 0.27.0)
uvicorn>=0.30        # ASGI runner
starlette            # comes with mcp; used for the dispatcher
```

`openai` is already listed. FastAPI is not needed: a ~40 line Starlette dispatcher is enough. Only the demo-time `mcp` extras are needed; the in-process path needs none of the first three.

## 4. Transport: streamable HTTP, single process

stdio spawns one child per agent, so each child would open its own case store and logs. One long-running HTTP process owns ToolManager, case store and log, and serves all agents. stdio remains a one-agent smoke test only.

## 5. Server design: one process, apps created per (bundle, case)

```python
# toolkit/mcp_server.py  (sketch; items marked SPIKE are unverified, see section 2)
from contextlib import AsyncExitStack
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.applications import Starlette
from starlette.routing import Mount

def build_app(tm, registry, bundle: str, case_id: str) -> MCPServer:
    app = MCPServer(f"toolkit:{bundle}", streamable_http_path="/")      # kwarg location: SPIKE
    for name in tm.get_bundle(bundle).tool_names:                       # only this bundle exists here
        def make(name):
            schema = registry.schema_for(name)
            def _call(**args):                                          # schema registration: SPIKE
                r = tm.call(bundle, name, args, case_id, agent_id=current_agent())
                if r.status == "ok" or r.status == "approval_required":
                    return r.data | {"status": r.status, "deduplicated": r.deduplicated}
                raise ToolError(json.dumps({"error": r.status, "gate": r.gate, **(r.error or {})}))
            app.add_tool(_call, name=name,
                         description=registry.get(name).description)    # add_tool/schema arg: SPIKE
        make(name)
    return app

class Dispatcher:                       # ASGI: /bundles/{b}/cases/{c}/... -> cached app for (b, c)
    def __init__(self, tm, registry): self.apps, self.stack = {}, AsyncExitStack()
    async def __call__(self, scope, receive, send):
        b, c = parse_path(scope["path"])                                # 404 if malformed
        try: app = self.apps.get((b, c)) or await self._create(b, c)
        except KeyError: return await respond_404(send, "unknown bundle")
        scope = {**scope, "path": "/" + rest, "root_path": f"/bundles/{b}/cases/{c}"}
        await app_asgi(scope, receive, send)

    async def _create(self, b, c):                                      # enters session_manager.run()
        app = build_app(tm, registry, b, c)
        await self.stack.enter_async_context(app.session_manager.run())
        self.apps[(b, c)] = app; return app
```

Why one app per (bundle, case): `list_tools` is correct by construction (the tool simply does not exist outside the bundle), nothing depends on reading the path or a contextvar inside a long-lived session, and one process serves all bundles and cases. Apps are cheap and cached; close them with the stack at shutdown (and optionally on case close). `not_in_bundle` still comes back from `tm.call` as defence in depth (a client that bypasses the list).

Fallback if `MCPServer` cannot take a registry schema: use low-level `Server(on_list_tools=..., on_call_tool=...)` with `Tool(input_schema=registry.schema_for(name))` and return `CallToolResult(..., is_error=True)` ourselves; this needs the SPIKE item for serving a low-level server over HTTP.

## 6. Results and errors

| `ToolResult.status` | MCP result |
|---|---|
| `ok` | normal result: JSON text content (+ structured content); `deduplicated` flag kept |
| `approval_required` | normal result `{"status":"approval_required","approver":...}`; the agent escalates (not an error) |
| `policy_blocked` | `ToolError`, body `{"error":"policy_blocked","gate":"registered_sender","message":...,"hint":"escalate"}` |
| `invalid_args` | `ToolError`, `{"error":"invalid_args","fields":[...]}` |
| `not_in_bundle` | `ToolError`, `{"error":"not_in_bundle","available":[...]}` |
| `error` (unhandled) | `ToolError`, `{"error":"internal","ref":"<log id>"}`; stack trace only in the server log |
| unknown bundle / bad path | HTTP 404, before any MCP session |

The model must see what it can react to, so these are tool results with `is_error=True`, never JSON-RPC errors. Do not return error strings as normal results (the docs warn this reads as success).

## 7. Mid-case bundle switch

Reconnect first: the factory leaves the `async with`, opens `MCPServerStreamableHttp` on `/bundles/{new}/cases/{same_case}/mcp`, builds a new `Agent` with the new bundle description, and case memory (doc 04) restores state by `case_id`. One session = one bundle keeps audit and gates simple. `tools/list_changed` (`ctx.session.send_tool_list_changed()` exists, verified) is deferred: the Agents SDK caches the tool list, so the client would also need `invalidate_tools_cache()`, and whether it reacts to the notification itself is unverified.

## 8. Demo: in-process first, MCP on top

`demo/run_agents.py --transport inproc|mcp` (default `inproc`). The agent code is identical; only tool attachment differs.

```python
from agents import Agent, Runner, FunctionTool
from agents.mcp import MCPServerStreamableHttp

def inproc_tools(tm, registry, bundle, case_id, agent_id):      # first-class path
    tools = []
    for name in tm.get_bundle(bundle).tool_names:
        async def invoke(ctx, args_json, name=name):
            return render(tm.call(bundle, name, json.loads(args_json), case_id, agent_id))
        tools.append(FunctionTool(name=name, description=registry.get(name).description,
                                  params_json_schema=registry.schema_for(name),
                                  on_invoke_tool=invoke))      # FunctionTool field names: check vs installed version
    return tools

async def run_agent(a, transport):                              # a: agent_id, bundle, case_id, task, instructions
    if transport == "inproc":
        agent = Agent(name=a.agent_id, instructions=a.instructions,
                      tools=inproc_tools(tm, registry, a.bundle, a.case_id, a.agent_id))
        return await Runner.run(agent, a.task)
    async with MCPServerStreamableHttp(
        name=f"toolkit-{a.bundle}",
        params={"url": f"http://127.0.0.1:8765/bundles/{a.bundle}/cases/{a.case_id}/mcp",
                "headers": {"X-Agent-Id": a.agent_id}, "timeout": 10},
        cache_tools_list=True,                                  # safe: one session = one bundle
    ) as server:
        agent = Agent(name=a.agent_id, instructions=a.instructions, mcp_servers=[server])
        return await Runner.run(agent, a.task)
```

Run: `await asyncio.gather(*(run_agent(a, T) for a in AGENTS))` with four agents: `line_stoppers`/C-001, `price_guard`/C-002, `price_guard+supplier_fallback`/C-003, and a negative-test agent on `price_guard` told to send mail (must get `not_in_bundle`). Both paths pass through `tm.call`, so gate behaviour is identical; one test suite runs against both transports to stop drift. If MCP gives trouble, the demo still runs unchanged with `--transport inproc`. Add a bearer token in `headers` only if the server leaves localhost (bind `case_id` to it server-side).

## 9. Session visibility: JSONL log and viewer

One file, `logs/sessions.jsonl`, written by one `SessionLog.write(...)` helper (`toolkit/session_log.py`, append + flush, a lock for concurrent agents). **Written by the runner, not by the transport**, so in-process and MCP produce the same lines. One line per tool call and one per agent message:

```
{"ts":"2026-12-12T10:41:07.512Z","kind":"agent_message","agent_id":"agent-2","case_id":"C-002","bundle":"price_guard","role":"assistant","text":"Checking the price deviation."}
{"ts":"...","kind":"tool_call","agent_id":"agent-2","case_id":"C-002","bundle":"price_guard","tool":"check_price","args":{"order_id":"4500012"},"result_summary":"deviation +6.2%","status":"ok","ms":14}
{"ts":"...","kind":"tool_call","agent_id":"agent-4","case_id":"C-004","bundle":"price_guard","tool":"send_email","args":{"to":"..."},"result_summary":"not in bundle","status":"not_in_bundle","ms":1}
```

Fields: `ts, kind (tool_call|agent_message), agent_id, case_id, bundle, tool, args, result_summary, status` (+ `ms`, `role`, `text` where relevant). `status` values equal `ToolResult.status`. `result_summary` is at most 120 chars, built by one function. Hooks: tool calls are logged around `tm.call` (inside `run_agent`'s wrapper); agent messages from the Agents SDK run hooks / result items. The ToolManager's own audit entry (gates) carries the same `agent_id` and `case_id` for joining.

Viewer, `python -m toolkit.tail_sessions [--file logs/sessions.jsonl] [--agent agent-2] [--case C-002]`: opens the file, seeks to the end (`--from-start` to replay), polls for new lines, filters, prints one colour-coded line per event:

```
10:41:07 agent-2 C-002 price_guard  MSG   Checking the price deviation.
10:41:07 agent-2 C-002 price_guard  CALL  check_price(order_id=4500012) -> ok  deviation +6.2%  14ms
10:41:08 agent-4 C-004 price_guard  CALL  send_email(...) -> not_in_bundle
```

About 30 lines of Python (`rich` optional). Demo pass criteria: each agent only calls tools of its bundle, agent-4 is rejected, a `side_effect` tool shows its gate verdict, lines from different agents interleave.

## Session log

- Round 2: checked the SDK docs. Headers readable via `ctx.headers` but documented as non-identity; path not readable in handlers. Therefore bundle and case_id both go in the URL path and are bound by closure per (bundle, case) app; one process serves all.
- Pinned `mcp>=2.3.0,<3`, `openai-agents>=0.27`, `uvicorn`; Python 3.11+ (docs) although PyPI metadata says 3.10.
- In-process is now the default demo path; MCP is a flag over the same `tm.call`. The JSONL log is written by the runner so both transports look identical.
- Contract with docs 05 and 06 fixed in section 1 (`schema_for`, `get_bundle`, `call(...)`, `ToolResult.status`).
- Doubts: (a) `stateless_http`, passing explicit JSON schemas to `MCPServer` and serving a low-level `Server` over HTTP are unconfirmed, so a half-day spike comes before building; (b) one app per (bundle, case) grows with case count (cache eviction on case close needed); (c) `FunctionTool` constructor field names and run-hook names for agent messages need checking against the installed `openai-agents`.
