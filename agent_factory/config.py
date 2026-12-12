"""Agent factory settings. Every value can be overridden by an env var of the same name."""
from __future__ import annotations

import os
from datetime import date, timedelta
from typing import Optional


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


MAX_ATTEMPTS = _int("MAX_ATTEMPTS", 5)
FOLLOW_UP_BUSINESS_DAYS = _int("FOLLOW_UP_BUSINESS_DAYS", 2)
FOLLOW_UP_BUSINESS_DAYS_SHORT = _int("FOLLOW_UP_BUSINESS_DAYS_SHORT", 1)
SHORT_COVER_DAYS = _int("SHORT_COVER_DAYS", 10)
MAX_TURNS = _int("MAX_TURNS", 8)
MODEL = os.environ.get("OPENAI_AGENT_MODEL", "gpt-5-mini")
REVIEW_MAX_REJECTIONS = _int("REVIEW_MAX_REJECTIONS", 1)
DUE_WINDOW_DAYS = _int("DUE_WINDOW_DAYS", 40)
CONFIRMATION_GRACE_DAYS = _int("CONFIRMATION_GRACE_DAYS", 3)
MAX_CALLS_PER_TOOL = _int("MAX_CALLS_PER_TOOL", 4)
# 0 = reviewed drafts wait for a human to approve them in the UI.
AUTO_SEND = os.environ.get("AUTO_SEND", "1") != "0"

# Typical door-to-door transit per shipping mode, used to decide when a booking is overdue.
MODE_TRANSIT_DAYS = {"sea": 35, "rail": 20, "air": 7, "road": 4, "truck": 4, "courier": 3}


def follow_up_days(days_of_cover: Optional[float]) -> int:
    if days_of_cover is not None and days_of_cover < SHORT_COVER_DAYS:
        return FOLLOW_UP_BUSINESS_DAYS_SHORT
    return FOLLOW_UP_BUSINESS_DAYS


def add_business_days(start: date, n: int) -> date:
    d = start
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def reply_by(today: date, days_of_cover: Optional[float]) -> date:
    """The deadline the chaser asks for; the reviewer allows exactly this date in a draft."""
    return add_business_days(today, follow_up_days(days_of_cover))
