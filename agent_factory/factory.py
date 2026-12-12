"""Builds Agents SDK agents from AgentSpecs and runs them with tracing and per-tool caps."""
from __future__ import annotations

import dataclasses
from collections import Counter
from typing import Any, Optional

from agents import Agent, RunHooks, Runner, ToolGuardrailFunctionOutput, ToolInputGuardrail
from pydantic import BaseModel

from agent_factory import config
from agent_factory.spec import AgentSpec
from tools.context import ToolContext


class RunTrace(RunHooks[ToolContext]):
    """Counts model turns and tool calls for one run; `admit` enforces the per-tool cap."""

    def __init__(self, max_calls_per_tool: int = config.MAX_CALLS_PER_TOOL):
        self.max_calls = max_calls_per_tool
        self.turns = 0
        self.counts: Counter[str] = Counter()
        self.calls: list[dict] = []

    def admit(self, tool_name: str) -> bool:
        # Called from the tool input guardrail, which runs before on_tool_start and can reject.
        self.counts[tool_name] += 1
        return self.counts[tool_name] <= self.max_calls

    async def on_llm_start(self, context, agent, system_prompt, input_items) -> None:
        self.turns += 1

    async def on_tool_start(self, context, agent, tool) -> None:
        self.calls.append({"tool": tool.name, "args": getattr(context, "tool_arguments", None)})

    async def on_tool_end(self, context, agent, tool, result) -> None:
        if self.calls and self.calls[-1]["tool"] == tool.name:
            self.calls[-1]["result"] = str(result)[:300]


def _capped(trace: RunTrace) -> ToolInputGuardrail:
    def cap(data) -> ToolGuardrailFunctionOutput:
        name = data.context.tool_name
        if trace.admit(name):
            return ToolGuardrailFunctionOutput.allow()
        return ToolGuardrailFunctionOutput.reject_content(
            f"Blocked: {name} already called {trace.max_calls} times in this run. Use what you have and answer."
        )
    return ToolInputGuardrail(guardrail_function=cap, name="per_tool_cap")


def build(spec: AgentSpec, context: Optional[dict] = None, trace: Optional[RunTrace] = None) -> Agent[ToolContext]:
    from tools.registry import tools_for

    tools = tools_for(spec.tools)
    if trace is not None:
        # Copies, so the shared registry tools never carry one run's guardrail.
        tools = [dataclasses.replace(t, tool_input_guardrails=[*(t.tool_input_guardrails or []), _capped(trace)])
                 for t in tools]
    return Agent[ToolContext](
        name=spec.name,
        instructions=spec.render(context or {}),
        tools=tools,
        output_type=spec.output_type,
        model=spec.model,
    )


def run_spec(spec: AgentSpec, ctx: ToolContext, context: dict, input: str) -> Any:
    if spec.before:
        context = spec.before(ctx, context)
    trace = RunTrace()
    case_id = context.get("case_id") or ctx.case_id
    try:
        result = Runner.run_sync(build(spec, context, trace), input, context=ctx, max_turns=spec.max_turns, hooks=trace)
    except Exception as e:
        ctx.store.log("agent_run", case_id, agent=spec.name, turns=trace.turns, tool_calls=trace.calls,
                      error=f"{type(e).__name__}: {e}")
        raise
    output = result.final_output_as(spec.output_type, raise_if_incorrect_type=True)
    if spec.after:
        output = spec.after(ctx, context, output)
    ctx.store.log("agent_run", case_id, agent=spec.name, turns=trace.turns, tool_calls=trace.calls,
                  output=output.model_dump() if isinstance(output, BaseModel) else output)
    return output
