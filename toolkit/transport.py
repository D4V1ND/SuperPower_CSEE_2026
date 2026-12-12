"""Mail transport (doc 03 section 4): minimal send / fetch_new contract, dry-run and in-memory fakes, SMTP/IMAP."""
from __future__ import annotations

import email
import imaplib
import itertools
import os
import re
import smtplib
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from email.policy import default as default_policy
from email.utils import make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path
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


class SmtpImapTransport:
    """Real mail: SMTP to send, IMAP to fetch replies. Env vars as in .env.example (SMTP_*, IMAP_*, SENDER_EMAIL).
    Network and protocol errors surface as ConnectionError, which send_email reports as upstream_failed."""

    def __init__(self, env=None, attach_dir: str = "data/inbox_attachments"):
        self.env = os.environ if env is None else env
        self.attach_dir = attach_dir

    def send(self, msg: OutboundMail) -> str:
        e = self.env
        sender = msg.sender or e.get("SENDER_EMAIL") or e.get("SMTP_USER", "")
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = sender, msg.to, msg.subject
        m["Message-ID"] = mid = make_msgid(domain=sender.partition("@")[2] or None)
        if msg.in_reply_to:
            m["In-Reply-To"] = m["References"] = msg.in_reply_to
        for k, v in msg.headers.items():
            m[k] = v
        m.set_content(msg.body)
        port = int(e.get("SMTP_PORT", "587"))
        cls = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
        try:
            with cls(e["SMTP_HOST"], port, timeout=30) as s:
                if cls is smtplib.SMTP and e.get("SMTP_STARTTLS", "1") != "0":
                    s.starttls()
                if e.get("SMTP_USER"):
                    s.login(e["SMTP_USER"], e.get("SMTP_PASSWORD", ""))
                s.send_message(m)
        except (smtplib.SMTPException, OSError) as err:
            raise ConnectionError(f"smtp: {err}") from err
        return mid

    def fetch_new(self, since: datetime) -> list[InboundMail]:
        e = self.env
        s = _aware(since)
        # ponytail: IMAP SINCE is day-granular, so the same day is re-read every poll; callers dedupe by message_id.
        try:
            with imaplib.IMAP4_SSL(e.get("IMAP_HOST") or e["SMTP_HOST"], timeout=30) as imap:
                imap.login(e.get("IMAP_USER") or e["SMTP_USER"], e.get("IMAP_PASSWORD") or e.get("SMTP_PASSWORD", ""))
                imap.select(e.get("IMAP_FOLDER", "INBOX"), readonly=True)
                _, ids = imap.search(None, f'(SINCE "{s:%d-%b-%Y}")')
                raws = [imap.fetch(n, "(BODY.PEEK[])")[1][0][1] for n in ids[0].split()]
        except (imaplib.IMAP4.error, OSError) as err:
            raise ConnectionError(f"imap: {err}") from err
        return [m for m in (self.parse(r) for r in raws) if _aware(m.received_at) > s]

    def parse(self, raw: bytes) -> InboundMail:
        msg = email.message_from_bytes(raw, policy=default_policy)
        mid = msg.get("Message-ID") or f"<{uuid.uuid4().hex}@imap.local>"
        part = msg.get_body(preferencelist=("plain", "html"))
        attachments = []
        for att in msg.iter_attachments():
            folder = Path(self.attach_dir) / mid.strip("<>").replace("/", "_")
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / Path(att.get_filename() or "attachment.bin").name
            path.write_bytes(att.get_payload(decode=True) or b"")
            attachments.append(str(path))
        received = parsedate_to_datetime(msg["Date"]) if msg["Date"] else datetime.now(timezone.utc)
        return InboundMail(message_id=mid, thread_id=msg.get("In-Reply-To") or "", sender=parseaddr(msg.get("From", ""))[1],
                           received_at=received, subject=msg.get("Subject", ""),
                           body=part.get_content() if part else "", attachments=attachments)
