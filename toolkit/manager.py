"""ToolManager (doc 06): bundles, combine, switch and the gated call() pipeline. Deterministic, no LLM."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from toolkit import policy as P
from toolkit.core import ToolContext, ToolError

LAYERS = ("state", "judgment", "action", "memory")
SIDE_EFFECT_ORDER = P.SIDE_EFFECT_ORDER
ESCALATE = "__escalate__"          # returned by switch() when the 3-switch limit is exceeded
MAX_SWITCHES = 3
STRIP_ARGS = {"idempotency_key", "key", "sender", "to", "round"}   # agent can never set these
FLAG_ORDER = [("price_changed", "price_guard"), ("quantity_changed", "quantity_guard"),
              ("date_changed", "delivery_watch")]
DEFAULT_YAML = Path(__file__).with_name("bundles.yaml")

_AUDIT_DDL = """CREATE TABLE IF NOT EXISTS audit_log(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, case_id TEXT, run_id TEXT,
  actor TEXT NOT NULL, bundle TEXT, tool TEXT, side_effect TEXT, decision TEXT,
  input TEXT, output TEXT, error TEXT, state_before TEXT, state_after TEXT,
  data_ref TEXT, idempotency_key TEXT, duration_ms INTEGER)"""


CTX_BOUND = ("case_id", "agent_id")      # bound by the connection, never shown to the agent


def agent_schema(schema: dict) -> dict:
    """Input schema without ctx-bound fields (case_id, agent_id)."""
    s = dict(schema)
    s["properties"] = {k: v for k, v in schema.get("properties", {}).items() if k not in CTX_BOUND}
    if "required" in s:
        s["required"] = [k for k in s["required"] if k not in CTX_BOUND]
    return s


def load_bundles_cfg(path: str | Path | None = None) -> dict:
    return yaml.safe_load(Path(path or DEFAULT_YAML).read_text(encoding="utf-8"))


@dataclass(frozen=True)
class ToolSpec:
    name: str
    layer: str
    side_effect: str
    description: str
    input_schema: dict = field(compare=False)
    output_schema: dict = field(compare=False)

    def to_mcp(self) -> dict:
        return {"name": self.name, "description": self.description,
                "inputSchema": self.input_schema, "outputSchema": self.output_schema,
                "annotations": {"readOnlyHint": self.side_effect == "read",
                                "destructiveHint": self.side_effect == "commit",
                                "openWorldHint": self.side_effect == "external_send"}}


@dataclass(frozen=True)
class Bundle:
    name: str
    description: str
    tools: list
    policy: dict
    sources: tuple

    def schemas(self) -> dict[str, dict]:
        return {t.name: {"input": t.input_schema, "output": t.output_schema} for t in self.tools}

    def names(self) -> set[str]:
        return {t.name for t in self.tools}

    def to_mcp_tools(self) -> list[dict]:
        return [t.to_mcp() for t in self.tools]


def build_manager(claims_db=None, case_db=None, transport=None, config: dict | None = None, clock=None,
                  registry=None, bundles_path=None) -> "ToolManager":
    """Factory for demo and tests: real registry (build_registry()) and real bundles.yaml by default."""
    if registry is None:
        from toolkit.core import build_registry
        registry = build_registry()
    return ToolManager(registry, bundles_path, claims_db, case_db, config, clock, transport)


def _get(obj: Any, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


class ToolManager:
    def __init__(self, registry, bundles_cfg: dict | str | Path | None = None, claims_db=None, case_db=None,
                 config: dict | None = None, clock=None, outbox=None):
        self.registry = registry
        self.cfg_all = bundles_cfg if isinstance(bundles_cfg, dict) else load_bundles_cfg(bundles_cfg)
        self.bundles_cfg: dict = self.cfg_all.get("bundles", self.cfg_all)
        self.triggers: dict = self.cfg_all.get("triggers", {})
        self.claims_db, self.case_db = claims_db, case_db
        self.config = dict(config or {})
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.outbox = outbox
        self._order = list(self.bundles_cfg)
        self._cache: dict[tuple, Bundle] = {}
        for name in self.bundles_cfg:            # startup validation: every tool must resolve
            self.get_bundle(name)

    # ---- bundles -----------------------------------------------------------------------
    def _names_of(self, name_or_combo) -> list[str]:
        names = list(name_or_combo) if isinstance(name_or_combo, (list, tuple)) else str(name_or_combo).split("+")
        names = [n.strip() for n in names if n.strip()]
        for n in names:
            if n not in self.bundles_cfg:
                raise KeyError(f"unknown bundle: {n}")
        return sorted(set(names), key=self._order.index)     # canonical order

    def get_bundle(self, name_or_combo) -> Bundle:
        return self.combine(self._names_of(name_or_combo))

    def combine(self, names: list[str]) -> Bundle:
        names = self._names_of(names)
        key = tuple(names)
        if key in self._cache:
            return self._cache[key]
        cfgs = [self.bundles_cfg[n] for n in names]
        # policy: strictest ceiling and limits
        policy: dict[str, Any] = {}
        ceilings = [c["policy"].get("max_side_effect", "read") for c in cfgs]
        policy["max_side_effect"] = min(ceilings, key=SIDE_EFFECT_ORDER.__getitem__)
        policy["commit"] = "escalate"
        if any(c["policy"].get("financial") == "human" for c in cfgs):
            policy["financial"] = "human"
        for c in cfgs:
            for k, v in c["policy"].items():
                if k.startswith("max_") and k != "max_side_effect":
                    policy[k] = min(policy.get(k, v), v)
        ceiling = SIDE_EFFECT_ORDER[policy["max_side_effect"]]
        seen: set[str] = set()
        specs: list[ToolSpec] = []
        for layer in LAYERS:
            for c in cfgs:
                for tname in c.get(layer, []):
                    if tname in seen:
                        continue
                    t = self.registry.get(tname)                   # unknown tool = startup error
                    if layer == "action" and SIDE_EFFECT_ORDER[t.side_effect] > ceiling:
                        continue
                    seen.add(tname)
                    specs.append(ToolSpec(t.name, t.layer, t.side_effect, t.description,
                                          agent_schema(t.input_schema()), t.output_model.model_json_schema()))
        name = "+".join(names)
        if len(names) == 1:
            desc = " ".join(str(cfgs[0]["description"]).split())
        else:
            desc = (f"Combined bundle: {' + '.join(names)}. "
                    + " ".join(" ".join(str(c["description"]).split()) for c in cfgs)
                    + f" Order of work: {names[0]} first, then {', '.join(names[1:])} if {names[0]} cannot resolve it.")
        b = Bundle(name, desc, specs, policy, tuple(names))
        self._cache[key] = b
        return b

    def bundle_for_trigger(self, trigger_type: str, *, has_promised_date: bool = False) -> str | None:
        """Doc 06 section 6 trigger mapping, from the triggers section of bundles.yaml."""
        if trigger_type == "line_stopper":
            return self.triggers.get("line_stopper_confirmed_late" if has_promised_date
                                     else "line_stopper_unconfirmed")
        return self.triggers.get(trigger_type)

    # ---- switch ------------------------------------------------------------------------
    def switch(self, case, classification: dict | None, event: str | None = None) -> str | None:
        """Next bundle name, None (stay) or ESCALATE (switch limit exceeded). Pure lookup plus an audit row."""
        if event == "no_reply" or not classification:
            return None
        cat = classification.get("category") or classification.get("label")
        threshold = float((self.config.get("classification") or {}).get("min_confidence", self.config.get("confidence_threshold", 0.7)))
        if classification.get("needs_human") or cat in ("unclear", None) \
                or float(classification.get("confidence", 1.0)) < threshold:
            return None
        flags = dict((classification.get("extracted") or {}))
        flags.update(classification.get("flags") or {})
        if cat == "cannot_deliver":
            target = "supplier_fallback"
        elif cat == "changed_conditions":
            picked = [b for f, b in FLAG_ORDER if flags.get(f)]
            if not picked:
                return None
            target = "+".join(picked)
        else:                                  # confirms, question_or_partial, auto_reply
            return None
        current = _get(case, "bundle")
        if current == target:
            return None
        case_id = _get(case, "case_id", "")
        used = _get(case, "switch_count")
        if used is None:
            used = self._switch_count(case_id)
        if used >= MAX_SWITCHES:
            self._audit(case_id, "tool_manager", current, "bundle_switch", "denied:switch_limit",
                        {"label": cat, "flags": flags, "to": target}, None)
            return ESCALATE
        self._audit(case_id, "tool_manager", current, "bundle_switch", "allowed",
                    {"label": cat, "flags": {k: v for k, v in flags.items() if k.endswith("_changed")}, "to": target}, None)
        return self.combine(target.split("+")).name

    def _switch_count(self, case_id: str) -> int:
        try:
            r = self.case_db.execute("SELECT COUNT(*) FROM audit_log WHERE case_id=? AND tool='bundle_switch' "
                                     "AND decision='allowed'", (case_id,)).fetchone()
            return int(r[0])
        except (sqlite3.Error, AttributeError):
            return 0

    # ---- audit -------------------------------------------------------------------------
    def _audit(self, case_id, actor, bundle, tool, decision, inp, out, *, side_effect=None, error=None, key=None):
        """Gate 7. Raises on failure so the call fails."""
        if self.case_db is None:
            return
        self.case_db.execute(_AUDIT_DDL)
        self.case_db.execute(
            "INSERT INTO audit_log(ts, case_id, actor, bundle, tool, side_effect, decision, input, output, error,"
            " idempotency_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (self.clock().isoformat(), case_id, actor, bundle, tool, side_effect, decision,
             json.dumps(inp, default=str), json.dumps(out, default=str) if out is not None else None, error, key))
        self.case_db.commit()

    # ---- call --------------------------------------------------------------------------
    def idempotency_key(self, case_id: str, tool: str, args: dict) -> str | None:
        row = None
        try:
            row = self.case_db.execute('SELECT order_number, line_number FROM "case" WHERE case_id=?',
                                       (case_id,)).fetchone()
        except (sqlite3.Error, AttributeError):
            pass
        line = f"{row[0]}/{row[1]}" if row and row[0] is not None else ""
        return P.idempotency_key(case_id, tool, args, target_line=line, round=P.followup_round(self.case_db, case_id))

    def call(self, bundle, tool: str, args: dict, case_id: str, agent_id: str) -> dict:
        """Run the gates in order, then Tool.call. Never raises."""
        try:
            return self._call(bundle, tool, args or {}, case_id, agent_id)
        except Exception as e:                                    # audit failure or bug: the call fails
            return {"ok": False, "error": "internal", "message": f"manager failure: {e!r}",
                    "retryable": False, "hint": "Stop and escalate.", "gate": "audit"}

    def _call(self, bundle, tool, args, case_id, agent_id):
        b = bundle if isinstance(bundle, Bundle) else self.get_bundle(bundle)
        args = {k: v for k, v in args.items() if k not in STRIP_ARGS}
        try:
            t = self.registry.get(tool)
        except ToolError as e:
            res = {"ok": False, **e.to_dict(), "gate": "bundle_membership"}
            self._audit(case_id, f"agent:{agent_id}", b.name, tool, "denied:not_found", args, res, error=res["error"])
            return res
        if "case_id" in t.input_model.model_fields:
            args["case_id"] = case_id            # a different case_id was already rejected by gate 1
        if "agent_id" in t.input_model.model_fields:
            args["agent_id"] = agent_id
        round_ = P.followup_round(self.case_db, case_id)
        key = self.idempotency_key(case_id, tool, args)
        g = P.GateCtx(b, t, args, case_id, agent_id, self.claims_db, self.case_db, self.config, key, round_)
        actor = f"agent:{agent_id}"
        for gate in P.GATES:
            v = gate(g)
            if not v.final:
                continue
            if v.kind == "dedup":
                out = {"ok": True, "result": v.stored, "deduplicated": True}
                self._audit(case_id, actor, b.name, tool, "deduplicated", args, out, side_effect=t.side_effect, key=key)
                return out
            res = v.to_error()
            decision = "needs_approval" if v.kind == "approval" else f"denied:{v.code}:{v.gate}"
            self._audit(case_id, actor, b.name, tool, decision, args, res, side_effect=t.side_effect,
                        error=v.code, key=key)
            return res
        cfg = dict(self.config)
        if g.sender:
            cfg["registered_sender"] = g.sender
        ctx = ToolContext(case_id=case_id, claims_db=self.claims_db, case_db=self.case_db, config=cfg,
                          now=self.clock, outbox=self.outbox, idempotency_key=key or "", agent_id=agent_id,
                          round=round_)
        if t.side_effect != "read":
            self._audit(case_id, actor, b.name, tool, "allowed:attempt", args, None, side_effect=t.side_effect, key=key)
        out = t.call(ctx, args)
        if g.approval and out.get("ok"):   # the approved email went out: the approval is spent
            P.use_approval(self.case_db, g.approval, (out.get("result") or {}).get("message_id"))
        if key and out.get("ok"):
            P.store_idempotent(self.case_db, key, tool, out.get("result"), self.clock().isoformat())
        self._audit(case_id, actor, b.name, tool, "allowed" if out.get("ok") else "error", args, out,
                    side_effect=t.side_effect, error=None if out.get("ok") else out.get("error"), key=key)
        return out
