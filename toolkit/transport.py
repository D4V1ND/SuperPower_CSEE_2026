"""Mail transport (doc 03 section 4): minimal send / fetch_new contract, dry-run and in-memory fakes."""
from __future__ import annotations

import itertools
import re
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field


class OutboundMail(BaseModel):
    sender: str
    to: str
    subject: str
    body: str
    thread_id: str | None = None
    in_reply_to: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)


class InboundMail(BaseModel):
    message_id: str
    thread_id: str = ""
    sender: str
    received_at: datetime
    subject: str
    body: str
    attachments: list[str] = Field(default_factory=list)


@runtime_checkable
class MailTransport(Protocol):
    def send(self, msg: OutboundMail) -> str: ...
    def fetch_new(self, since: datetime) -> list[InboundMail]: ...


# --- case token -------------------------------------------------------------------------------
_TOKEN = re.compile(r"\[CASE-([A-Za-z0-9_.:-]+)\]")


def case_token(case_id: str) -> str:
    return f"[CASE-{case_id}]"


def with_case_token(subject: str, case_id: str) -> str:
    """Append the token once (idempotent)."""
    tok = case_token(case_id)
    return subject if tok in subject else f"{subject} {tok}"


def parse_case_token(subject: str) -> str | None:
    """Case id from the LAST token in a subject, or None. The token alone never matches a case:
    the poller must also check the sender (doc 03 section 5)."""
    found = _TOKEN.findall(subject or "")
    return found[-1] if found else None


# --- implementations --------------------------------------------------------------------------
def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class _Base:
    def __init__(self) -> None:
        self.sent: list[OutboundMail] = []
        self._inbox: list[InboundMail] = []
        self._ids = itertools.count(1)

    def _record(self, msg: OutboundMail, prefix: str) -> str:
        self.sent.append(msg)
        return f"<{prefix}-{next(self._ids)}@toolkit.local>"

    def inject(self, mail: InboundMail) -> None:
        """Test hook: make an inbound reply appear on the next fetch_new."""
        self._inbox.append(mail)

    def fetch_new(self, since: datetime) -> list[InboundMail]:
        s = _aware(since)
        return [m for m in self._inbox if _aware(m.received_at) > s]


class InMemoryTransport(_Base):
    """Tests: records outbound mail, lets tests inject inbound replies."""
    def send(self, msg: OutboundMail) -> str:
        return self._record(msg, "mem")


class DryRunTransport(_Base):
    """Records outbound mail and never sends. Message ids start with 'dryrun-'.
    `is_dry_run` lets callers report status=dry_run."""
    is_dry_run = True

    def send(self, msg: OutboundMail) -> str:
        return self._record(msg, "dryrun")
