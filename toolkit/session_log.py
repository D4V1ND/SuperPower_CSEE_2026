"""JSONL session log: one line per tool call and per agent message."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_PATH = Path("logs") / "sessions.jsonl"


def summarize(result: Any, limit: int = 120) -> str:
    """One function builds result_summary (max 120 chars)."""
    if isinstance(result, dict):
        if result.get("ok") is False or "error" in result:
            text = f"{result.get('error', 'error')}: {result.get('message', '')}".strip(": ")
            if result.get("gate"):
                text += f" [gate {result['gate']}]"
        else:
            data = result.get("result", result)
            if isinstance(data, dict):
                text = ", ".join(f"{k}={v}" for k, v in list(data.items())[:6])
            else:
                text = str(data)
            if result.get("deduplicated"):
                text = "deduplicated; " + text
    else:
        text = str(result)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def status_of(result: dict) -> str:
    """Map a ToolManager result dict to a status string."""
    if result.get("ok"):
        return "deduplicated" if result.get("deduplicated") else "ok"
    err = result.get("error", "error")
    gate = result.get("gate")
    if err == "not_allowed" and gate == "bundle_membership":
        return "not_in_bundle"
    if err == "needs_approval":
        return "approval_required"
    if err == "invalid_input":
        return "invalid_args"
    if err == "not_allowed":
        return "policy_blocked"
    return err


class SessionLog:
    def __init__(self, path: str | Path | None = DEFAULT_PATH):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, kind: str, **fields: Any) -> dict:
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
               "kind": kind, **fields}
        if self.path:
            line = json.dumps(rec, ensure_ascii=False, default=str)
            with self._lock:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                    f.flush()
        return rec

    def tool_call(self, *, agent_id, case_id, bundle, tool, args, result: dict, ms: int | None = None) -> dict:
        return self.write("tool_call", agent_id=agent_id, case_id=case_id, bundle=bundle, tool=tool,
                          args=args, result_summary=summarize(result), status=status_of(result), ms=ms)

    def message(self, *, agent_id, case_id, bundle, text: str, role: str = "assistant") -> dict:
        return self.write("agent_message", agent_id=agent_id, case_id=case_id, bundle=bundle,
                          role=role, text=text)

    def read(self) -> list[dict]:
        if not self.path or not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text(encoding="utf-8").splitlines() if l.strip()]
