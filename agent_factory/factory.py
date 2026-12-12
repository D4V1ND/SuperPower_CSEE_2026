"""Builds an Agents SDK Agent from an AgentSpec and runs it with a turn cap and one trace line per run.

Every tool the agent sees is a FunctionTool from toolkit.runner.openai_agent_tools(session), so each call goes
through ToolManager.call and its gates. The agent never gets a tool outside its bundle.
"""
from __future__ import annotations

import os
from contextlib import nullcontext

from agents import Agent, AgentOutputSchema, RunConfig, Runner
from pydantic import BaseModel

from agent_factory.spec import AgentSpec
from toolkit.runner import Session, openai_agent_tools
from toolkit.session_log import SessionLog

_langfuse_on: bool | None = None


def _langfuse_scope(spec: AgentSpec, case_id: str | None):
    """Langfuse tracing, on only when LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set.

    The first call hooks the Agents SDK (OpenInference) into Langfuse; every run then carries the case as
    session_id, so all runs of one case group in Langfuse's Sessions view. Langfuse flushes at process exit.
    """
    global _langfuse_on
    if _langfuse_on is None:
        _langfuse_on = bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"))
        if _langfuse_on:
            from langfuse import get_client
            from openinference.instrumentation.openai_agents import OpenAIAgentsInstrumentor
            OpenAIAgentsInstrumentor().instrument()
            get_client()
    if not _langfuse_on:
        return nullcontext()
    from langfuse import propagate_attributes
    return propagate_attributes(session_id=case_id, trace_name=spec.name,
                                tags=[t for t in (spec.name, spec.bundle) if t])


def model_for(spec: AgentSpec):
    """The model an agent runs on. Tests replace this with a scripted model."""
    return spec.model


def build(spec: AgentSpec, session: Session | None = None, context: dict | None = None) -> Agent:
    return Agent(name=spec.name, instructions=spec.render(context or {}),
                 tools=openai_agent_tools(session) if session else [],
                 output_type=AgentOutputSchema(spec.output_type, strict_json_schema=False),
                 model=model_for(spec))


def run(spec: AgentSpec, input: str, *, session: Session | None = None, context: dict | None = None,
        case_id: str | None = None, log: SessionLog | None = None) -> BaseModel:
    """Run one agent to its typed output. Raises on model errors or the turn cap; both are logged first."""
    log = log or (session.log if session else SessionLog(None))
    where = dict(agent_id=spec.name, case_id=case_id or (session.case_id if session else None),
                 bundle=spec.bundle, tool=None)
    try:
        with _langfuse_scope(spec, where["case_id"]):
            result = Runner.run_sync(build(spec, session, context), input, max_turns=spec.max_turns,
                                     run_config=RunConfig(workflow_name=spec.name, group_id=where["case_id"]))
        out = result.final_output_as(spec.output_type, raise_if_incorrect_type=True)
    except Exception as e:
        log.write("agent_run", **where, status="error", result_summary=f"{type(e).__name__}: {e}"[:300])
        raise
    log.write("agent_run", **where, status="ok", turns=len(result.raw_responses),
              result_summary=out.model_dump_json()[:300])
    return out
