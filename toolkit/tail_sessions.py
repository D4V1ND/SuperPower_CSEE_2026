"""Tail logs/sessions.jsonl: python -m toolkit.tail_sessions [--file F] [--agent A] [--case C] [--from-start]"""
from __future__ import annotations

import argparse
import json
import sys
import time

COLORS = {"ok": "32", "deduplicated": "36", "not_in_bundle": "31", "policy_blocked": "31",
          "approval_required": "33", "invalid_args": "35", "error": "31"}


def _short(v, n: int = 24) -> str:
    t = str(v)
    return t if len(t) <= n else t[: n - 3] + "..."


def format_line(e: dict, color: bool = False) -> str:
    t = e.get("ts", "")[11:19]
    head = f"{t} {e.get('agent_id', ''):<10} {e.get('case_id', ''):<8} {e.get('bundle', ''):<20}"
    if e.get("kind") == "agent_message":
        return f"{head} MSG   {e.get('text', '')}"
    args = ", ".join(f"{k}={_short(v)}" for k, v in (e.get("args") or {}).items())
    st = e.get("status", "")
    if color and st in COLORS:
        st = f"\033[{COLORS[st]}m{st}\033[0m"
    ms = f"  {e['ms']}ms" if e.get("ms") is not None else ""
    return f"{head} CALL  {e.get('tool') or e.get('kind')}({args}) -> {st}  {e.get('result_summary', '')}{ms}"


def matches(e: dict, agent=None, case=None) -> bool:
    return (not agent or e.get("agent_id") == agent) and (not case or e.get("case_id") == case)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="logs/sessions.jsonl")
    ap.add_argument("--agent")
    ap.add_argument("--case")
    ap.add_argument("--from-start", action="store_true")
    ap.add_argument("--once", action="store_true", help="print and exit instead of following")
    a = ap.parse_args(argv)
    color = sys.stdout.isatty()
    while True:
        try:
            f = open(a.file, encoding="utf-8")
            break
        except FileNotFoundError:
            if a.once:
                return
            time.sleep(0.5)
    with f:
        if not a.from_start and not a.once:
            f.seek(0, 2)
        while True:
            line = f.readline()
            if not line:
                if a.once:
                    return
                time.sleep(0.3)
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if matches(e, a.agent, a.case):
                print(format_line(e, color), flush=True)


if __name__ == "__main__":
    main()
