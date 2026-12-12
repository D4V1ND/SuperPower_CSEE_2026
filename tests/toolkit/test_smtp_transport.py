import smtplib
from datetime import datetime, timezone

import pytest

from toolkit.transport import MailTransport, OutboundMail, SmtpImapTransport

ENV = {"SMTP_HOST": "smtp.example.test", "SMTP_PORT": "587", "SMTP_USER": "u", "SMTP_PASSWORD": "p"}


class FakeSMTP:
    sent: list = []

    def __init__(self, host, port, timeout=None):
        self.host = host

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        pass

    def login(self, user, pw):
        pass

    def send_message(self, m):
        FakeSMTP.sent.append(m)


def test_smtp_send_sets_headers_and_returns_message_id(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    t = SmtpImapTransport(ENV)
    assert isinstance(t, MailTransport)
    mid = t.send(OutboundMail(sender="buyer@example.test", to="sales@alpha.example", subject="Order [CASE-C-1]",
                              body="hello", in_reply_to="<r1@alpha.example>", headers={"X-Case-Id": "C-1"}))
    m = FakeSMTP.sent[-1]
    assert m["Message-ID"] == mid and m["X-Case-Id"] == "C-1" and m["In-Reply-To"] == "<r1@alpha.example>"
    assert m["From"] == "buyer@example.test" and m["To"] == "sales@alpha.example"


def test_smtp_failure_is_a_connection_error(monkeypatch):
    class Down(FakeSMTP):
        def send_message(self, m):
            raise smtplib.SMTPServerDisconnected("gone")
    monkeypatch.setattr(smtplib, "SMTP", Down)
    with pytest.raises(ConnectionError):
        SmtpImapTransport(ENV).send(OutboundMail(sender="a@example.test", to="b@example.test", subject="s", body="b"))


def test_parse_inbound(tmp_path):
    raw = (b"From: Alpha Sales <sales@alpha.example>\r\nTo: buyer@example.test\r\nSubject: Re: Order [CASE-C-1]\r\n"
           b"Message-ID: <r1@alpha.example>\r\nIn-Reply-To: <m1@example.test>\r\n"
           b"Date: Mon, 02 Mar 2026 09:00:00 +0000\r\n\r\nWe confirm.\r\n")
    m = SmtpImapTransport(ENV, attach_dir=str(tmp_path)).parse(raw)
    assert (m.message_id, m.sender, m.thread_id) == ("<r1@alpha.example>", "sales@alpha.example", "<m1@example.test>")
    assert m.received_at == datetime(2026, 3, 2, 9, tzinfo=timezone.utc) and m.body.strip() == "We confirm."
