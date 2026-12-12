"""Customer config loader. Reads toolkit/config/<customer>.yaml; ${ENV_VAR} placeholders resolve from the environment."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

CONFIG_DIR = Path(__file__).parent / "config"
REQUIRED_KEYS = ("deadline", "quantity", "price", "runway", "offer", "confirm_tolerance",
                 "caps", "mail", "business_hours")
_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ConfigMissing(KeyError):
    """A required config key is absent (never a silent default)."""


def _resolve(value: Any) -> Any:
    if isinstance(value, str):
        m = _ENV.fullmatch(value.strip())
        if m:
            return os.environ.get(m.group(1), "")
        return _ENV.sub(lambda mm: os.environ.get(mm.group(1), ""), value)
    if isinstance(value, dict):
        return {k: _resolve(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v) for v in value]
    return value


def load_config(customer: str = "acme", path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else CONFIG_DIR / f"{customer}.yaml"
    with open(p, encoding="utf-8") as f:
        cfg = _resolve(yaml.safe_load(f) or {})
    missing = [k for k in REQUIRED_KEYS if k not in cfg]
    if missing:
        raise ConfigMissing(f"config {p.name} is missing: {', '.join(missing)}")
    senders = [s for s in cfg.get("registered_senders", []) if isinstance(s, str) and "@" in s]
    cfg["registered_sender"] = senders[0] if senders else ""
    return cfg


def require(cfg: dict, dotted: str) -> Any:
    """cfg lookup by 'a.b.c'; raises ConfigMissing instead of defaulting."""
    cur: Any = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise ConfigMissing(dotted)
        cur = cur[part]
    return cur
