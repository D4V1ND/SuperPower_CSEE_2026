from datetime import datetime, timedelta, timezone
from typing import Annotated

import pytest
from pydantic import BaseModel, Field

from toolkit.config import ConfigMissing, load_config, require
from toolkit.core import (ErrorCode, Registry, ToolContext, ToolError, build_registry,
                          tool, tools_in_module)
from toolkit.transport import (DryRunTransport, InboundMail, InMemoryTransport, MailTransport,
                               OutboundMail, case_token, parse_case_token, with_case_token)


class Out(BaseModel):
    y: int


def make(reg, name="t", layer="state"):
    @tool(layer=layer, side_effect="read", name=name)
    def f(ctx: ToolContext, x: Annotated[int, Field(description="an int")]) -> Out:
        """Does a thing."""
        return Out(y=x)
    reg.register(f.tool)
    return f


def ctx():
    return ToolContext(case_id="C1")


def test_duplicate_name_rejected():
    reg = Registry(); make(reg)
    with pytest.raises(ValueError):
        make(reg)


def test_list_by_layer_sorted():
    reg = Registry(); make(reg, "b"); make(reg, "a"); make(reg, "c", layer="action")
    assert [t.name for t in reg.list("state")] == ["a", "b"]
    assert [t.name for t in reg.list()] == ["a", "b", "c"]


def test_unknown_tool_is_tool_error():
    with pytest.raises(ToolError) as e:
        Registry().get("nope")
    assert e.value.code is ErrorCode.NOT_FOUND


def test_missing_docstring_rejected():
    with pytest.raises(TypeError):
        @tool(layer="state", side_effect="read")
        def g(ctx: ToolContext) -> Out:
            return Out(y=1)


def test_call_ok_bad_args_and_errors():
    reg = Registry(); f = make(reg)
    assert f.tool.call(ctx(), {"x": 3}) == {"ok": True, "result": {"y": 3}}
    bad = f.tool.call(ctx(), {"x": "abc"})
    assert bad["ok"] is False and bad["error"] == "invalid_input"
    assert f.tool.call(ctx(), {})["error"] == "invalid_input"

    @tool(layer="state", side_effect="read")
    def boom(ctx: ToolContext) -> Out:
        """Raises."""
        raise ToolError(ErrorCode.NOT_FOUND, "nope", hint="h")

    @tool(layer="state", side_effect="read")
    def bug(ctx: ToolContext) -> Out:
        """Bug."""
        raise RuntimeError("x")
    r = boom.tool.call(ctx(), {})
    assert r["error"] == "not_found" and r["hint"] == "h" and r["retryable"] is False
    assert bug.tool.call(ctx(), {})["error"] == "internal"


def test_defaults_and_nested_models_kept():
    class Inner(BaseModel):
        a: int

    @tool(layer="action", side_effect="write")
    def h(ctx: ToolContext, inner: Inner, n: int = 2) -> Out:
        """Nested."""
        assert isinstance(inner, Inner)
        return Out(y=inner.a + n)
    assert h.tool.call(ctx(), {"inner": {"a": 1}})["result"] == {"y": 3}
    assert "n" not in h.tool.input_schema()["required"]


def test_schemas_same_parameters_and_annotations():
    reg = Registry(); make(reg)
    t = reg.get("t")
    mcp, oa = t.to_mcp(), t.to_openai()
    assert mcp["inputSchema"] == oa["function"]["parameters"]
    assert mcp["inputSchema"]["properties"]["x"]["description"] == "an int"
    assert "strict" not in oa["function"]
    assert mcp["annotations"]["readOnlyHint"] is True
    assert reg.schema_for("t") == mcp


def test_build_registry_strict_and_every_tool_registered():
    import importlib
    reg = build_registry(strict=False)           # tolerant while modules are being written
    names = {t.name for t in reg.list()}
    for m in ("toolkit.tools.state", "toolkit.tools.judgment",
              "toolkit.tools.cases", "toolkit.tools.actions"):
        try:
            mod = importlib.import_module(m)
        except ModuleNotFoundError:
            continue
        for t in tools_in_module(mod):
            assert t.name in names
    # every function in the modules with a .tool is registered (no forgotten ones)
    assert len(names) == len(reg)


def test_build_registry_strict_fails_on_missing_module():
    with pytest.raises(ModuleNotFoundError):
        build_registry(["toolkit.tools.does_not_exist"], strict=True)
    assert len(build_registry(["toolkit.tools.does_not_exist"])) == 0


def test_config_loads_without_numeric_auto_accept(monkeypatch):
    monkeypatch.setenv("MAIL_SENDER", "buyer@example.test")
    cfg = load_config()
    assert cfg["caps"]["max_chases_per_case"] == 2 and cfg["caps"]["max_rfqs_per_case"] == 5
    assert cfg["confirm_tolerance"]["date_days"] == 0
    assert cfg["mail"]["sender"] == "buyer@example.test"
    assert cfg["business_hours"]["default"]["tz"] == "Europe/Berlin"
    assert not any("auto_accept" in k for k in cfg)
    assert require(cfg, "quantity.tolerance_pct") == 5
    with pytest.raises(ConfigMissing):
        require(cfg, "price.nope")


def test_case_token():
    assert case_token("42") == "[CASE-42]"
    s = with_case_token("Order 1/2: late", "42")
    assert with_case_token(s, "42") == s
    assert parse_case_token("Re: " + s) == "42"
    assert parse_case_token("no token") is None


def test_transports():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for T in (DryRunTransport, InMemoryTransport):
        tr = T()
        assert isinstance(tr, MailTransport)
        mid = tr.send(OutboundMail(sender="a@x", to="b@y", subject="s", body="b"))
        assert mid and len(tr.sent) == 1
        assert tr.fetch_new(t0) == []
        tr.inject(InboundMail(message_id="m1", sender="b@y", received_at=t0 + timedelta(hours=1),
                              subject="Re: s [CASE-1]", body="ok"))
        assert [m.message_id for m in tr.fetch_new(t0)] == ["m1"]
        assert tr.fetch_new(t0 + timedelta(hours=2)) == []
