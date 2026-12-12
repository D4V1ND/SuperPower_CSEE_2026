"""In-process agent runner (first-class path) plus an MCP session with the same interface.

An agent only ever sees `Session`: `session.tools` (its bundle's tools), `await session.call(tool, args)` and
`session.say(text)`. Both transports go through ToolManager.call and write the same session-log lines.
Scripted fake agents (tests, demo) are `async def agent(session)`. A real LLM agent is attached with
`openai_agent_tools(session)` (FunctionTool list for the OpenAI Agents SDK).
"""
from __future__ import annotations

import json
import time
from typing import Any, Awaitable, Callable

from toolkit.session_log import SessionLog


class Session:
    """One agent, one bundle, one case."""

    def __init__(self, tm, bundle: str, case_id: str, agent_id: str, log: SessionLog | None = None):
        self.tm, self.bundle, self.case_id, self.agent_id = tm, bundle, case_id, agent_id
        self.log = log or SessionLog(None)
        self._b = tm.get_bundle(bundle)            # KeyError for an unknown bundle
        self.description = self._b.description

    @property
    def tools(self) -> list[str]:
        return [t.name for t in self._b.tools]

    def tool_specs(self) -> list[dict]:
        return [t.to_mcp() for t in self._b.tools]

    async def _invoke(self, tool: str, args: dict) -> dict:
        return self.tm.call(self.bundle, tool, args, self.case_id, self.agent_id)

    async def call(self, tool: str, args: dict | None = None) -> dict:
        args = dict(args or {})
        t0 = time.perf_counter()
        res = await self._invoke(tool, args)
        self.log.tool_call(agent_id=self.agent_id, case_id=self.case_id, bundle=self.bundle, tool=tool,
                           args=args, result=res, ms=int((time.perf_counter() - t0) * 1000))
        return res

    def say(self, text: str) -> None:
        self.log.message(agent_id=self.agent_id, case_id=self.case_id, bundle=self.bundle, text=text)


class McpSession(Session):
    """Same interface, tools come from and calls go to the MCP server over streamable HTTP."""

    def __init__(self, tm, bundle, case_id, agent_id, log=None, *, base_url: str):
        super().__init__(tm, bundle, case_id, agent_id, log)
        self.url = f"{base_url.rstrip('/')}/bundles/{bundle}/cases/{case_id}/mcp"
        self._server = None
        self._listed: list[str] = []

    async def __aenter__(self):
        from agents.mcp import MCPServerStreamableHttp
        self._server = MCPServerStreamableHttp(
            name=f"toolkit-{self.bundle}", cache_tools_list=True,
            params={"url": self.url, "headers": {"X-Agent-Id": self.agent_id}, "timeout": 10})
        await self._server.__aenter__()
        self._listed = [t.name for t in await self._server.list_tools()]
        return self

    async def __aexit__(self, *exc):
        await self._server.__aexit__(*exc)

    @property
    def tools(self) -> list[str]:
        return self._listed

    async def _invoke(self, tool: str, args: dict) -> dict:
        r = await self._server.call_tool(tool, args)
        text = r.content[0].text if r.content else "{}"
        try:
            return json.loads(text)
        except ValueError:
            return {"ok": False, "error": "internal", "message": text}


Agent = Callable[[Session], Awaitable[Any]]


async def run_agent(agent: Agent, tm, bundle: str, case_id: str, agent_id: str, log: SessionLog | None = None,
                    *, transport: str = "inproc", base_url: str | None = None):
    """Run one scripted (or any async) agent against its bundle."""
    if transport == "mcp":
        async with McpSession(tm, bundle, case_id, agent_id, log, base_url=base_url) as s:
            return await agent(s)
    return await agent(Session(tm, bundle, case_id, agent_id, log))


def openai_agent_tools(session: Session) -> list:
    """FunctionTools for the OpenAI Agents SDK: exactly the bundle's tools, routed through session.call."""
    from agents import FunctionTool
    tools = []
    for spec in session.tool_specs():
        name = spec["name"]

        async def invoke(ctx, args_json: str, name=name) -> str:
            res = await session.call(name, json.loads(args_json or "{}"))
            return json.dumps(res, default=str)

        tools.append(FunctionTool(name=name, description=spec["description"],
                                  params_json_schema=spec["inputSchema"], on_invoke_tool=invoke,
                                  strict_json_schema=False))
    return tools
