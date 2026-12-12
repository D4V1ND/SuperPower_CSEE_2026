"""Builds an Agents SDK Agent from an AgentSpec and runs it with a turn cap and one trace line per run.

Every tool the agent sees is a FunctionTool from toolkit.runner.openai_agent_tools(session), so each call goes
through ToolManager.call and its gates. The agent never gets a tool outside its bundle.
"""
from __future__ import annotations

from agents import Agent, AgentOutputSchema, Runner
from pydantic import BaseModel

from agent_factory.spec import AgentSpec
from toolkit.runner import Session, openai_agent_tools
from toolkit.session_log import SessionLog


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
        result = Runner.run_sync(build(spec, session, context), input, max_turns=spec.max_turns)
        out = result.final_output_as(spec.output_type, raise_if_incorrect_type=True)
    except Exception as e:
        log.write("agent_run", **where, status="error", result_summary=f"{type(e).__name__}: {e}"[:300])
        raise
    log.write("agent_run", **where, status="ok", turns=len(result.raw_responses),
              result_summary=out.model_dump_json()[:300])
    return out
