"""Mail transport. SMTP/IMAP when SMTP_HOST is set, otherwise JSON files under data/outbox and data/inbox."""
from __future__ import annotations

import email
import imaplib
import json
import os
import smtplib
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from email.policy import default as default_policy
from email.utils import make_msgid, parsedate_to_datetime
from pathlib import Path
from typing import Optional

from tools.context import Mailer

DATA_DIR = Path("data")


class LocalMailer:
    """send writes data/outbox/*.json; fetch reads every data/inbox/*.json (same dict shape as Mailer.fetch)."""

    def __init__(self, root: Path = DATA_DIR, sender: str = "buyer@acme.local"):
        self.outbox, self.inbox, self.sender = Path(root) / "outbox", Path(root) / "inbox", sender

    def send(self, to: str, subject: str, body: str, in_reply_to: Optional[str] = None) -> str:
        self.outbox.mkdir(parents=True, exist_ok=True)
        mid = f"<{uuid.uuid4().hex}@acme.local>"
        mail = {"message_id": mid, "sender": self.sender, "to": to, "subject": subject, "body": body,
                "sent_at": datetime.now(timezone.utc).isoformat(), "in_reply_to": in_reply_to, "attachments": []}
        (self.outbox / f"{mid.strip('<>')}.json").write_text(json.dumps(mail, indent=2, ensure_ascii=False))
        return mid

    def fetch(self, since_iso: Optional[str] = None) -> list[dict]:
        if not self.inbox.is_dir():
            return []
        out = []
        for p in sorted(self.inbox.glob("*.json")):
            mail = json.loads(p.read_text())
            mail.setdefault("message_id", f"<{p.stem}@inbox.local>")
            if since_iso and mail.get("sent_at") and mail["sent_at"] < since_iso:
                continue
            out.append(mail)
        return out


class SMTPMailer:
    def __init__(self, env=os.environ, root: Path = DATA_DIR):
        self.env, self.attach_dir = env, Path(root) / "inbox_attachments"
        self.sender = env.get("SENDER_EMAIL") or env.get("SMTP_USER", "")

    def send(self, to: str, subject: str, body: str, in_reply_to: Optional[str] = None) -> str:
        e = self.env
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.sender, to, subject
        msg["Message-ID"] = mid = make_msgid(domain=self.sender.partition("@")[2] or None)
        if in_reply_to:
            msg["In-Reply-To"] = msg["References"] = in_reply_to
        msg.set_content(body)
        port = int(e.get("SMTP_PORT", "587"))
        cls = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
        with cls(e["SMTP_HOST"], port, timeout=30) as s:
            if cls is smtplib.SMTP and e.get("SMTP_STARTTLS", "1") != "0":
                s.starttls()
            if e.get("SMTP_USER"):
                s.login(e["SMTP_USER"], e.get("SMTP_PASSWORD", ""))
            s.send_message(msg)
        return mid

    def fetch(self, since_iso: Optional[str] = None) -> list[dict]:
        e = self.env
        # ponytail: re-reads the whole SINCE window each call; the store dedups by Message-ID.
        criteria = "ALL"
        if since_iso:
            criteria = f'(SINCE "{datetime.fromisoformat(since_iso):%d-%b-%Y}")'
        with imaplib.IMAP4_SSL(e.get("IMAP_HOST") or e["SMTP_HOST"]) as imap:
            imap.login(e.get("IMAP_USER") or e["SMTP_USER"], e.get("IMAP_PASSWORD") or e.get("SMTP_PASSWORD", ""))
            imap.select(e.get("IMAP_FOLDER", "INBOX"), readonly=True)
            _, ids = imap.search(None, criteria)
            out = []
            for num in ids[0].split():
                _, data = imap.fetch(num, "(BODY.PEEK[])")
                out.append(self._parse(data[0][1]))
            return out

    def _parse(self, raw: bytes) -> dict:
        msg = email.message_from_bytes(raw, policy=default_policy)
        mid = msg.get("Message-ID") or f"<{uuid.uuid4().hex}@imap.local>"
        part = msg.get_body(preferencelist=("plain", "html"))
        attachments = []
        for att in msg.iter_attachments():
            name = Path(att.get_filename() or "attachment.bin").name
            folder = self.attach_dir / mid.strip("<>").replace("/", "_")
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(att.get_payload(decode=True) or b"")
            attachments.append({"filename": name, "path": str(folder / name)})
        sent_at = parsedate_to_datetime(msg["Date"]).isoformat() if msg["Date"] else None
        return {"message_id": mid, "sender": msg.get("From", ""), "to": msg.get("To", ""),
                "subject": msg.get("Subject", ""), "body": part.get_content() if part else "",
                "sent_at": sent_at, "in_reply_to": msg.get("In-Reply-To"), "attachments": attachments}


def make_mailer() -> Mailer:
    return SMTPMailer() if os.environ.get("SMTP_HOST") else LocalMailer()
