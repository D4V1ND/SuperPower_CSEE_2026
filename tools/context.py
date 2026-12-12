"""Run context handed to every tool call. Passed as RunContextWrapper[ToolContext] by the Agents SDK."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Optional, Protocol

from data_factory.store import Store


class Mailer(Protocol):
    def send(self, to: str, subject: str, body: str, in_reply_to: Optional[str] = None) -> str:
        """Send one email. Returns the Message-ID."""

    def fetch(self, since_iso: Optional[str] = None) -> list[dict]:
        """New inbound mails as dicts: message_id, sender, to, subject, body, sent_at, in_reply_to, attachments[]."""


@dataclass
class ToolContext:
    store: Store
    data_root: Path
    mailer: Mailer
    today: date
    case_id: Optional[str] = None  # the case this run works on
    approved_drafts: set[str] = field(default_factory=set)  # draft hashes the reviewer approved
