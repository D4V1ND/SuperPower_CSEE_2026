"""Ask a colleague at the customer by email when the agent escalates, and apply the choice they email back.

Who is who comes from the customer's own files, read by content: a CSV with name, role and email columns (the
contacts), a markdown section headed "Who answers" (the people who reply to email; without one, everyone counts),
and a CSV with the Part's id and a category column. The app stays the fallback: the decision buttons keep working,
and a reply that names no option is stored on the case for a person to read.
"""
from __future__ import annotations

import csv
import json
import re
from email.utils import parseaddr
from functools import lru_cache
from pathlib import Path

from toolkit import casestore as cs
from toolkit.transport import OutboundMail, parse_case_token, with_case_token

TAG = "colleague:"   # message.supplier_id of a colleague's email, so it never counts as a chase of the Supplier
STATUS = "internal"   # not 'sent': chase caps and follow-ups only count mail to the Supplier


def _csvs(root: Path):
    for p in sorted(root.rglob("*.csv")):
        try:
            with open(p, newline="", encoding="utf-8-sig") as f:
                yield list(csv.DictReader(f))
        except (OSError, UnicodeDecodeError, csv.Error):
            continue


@lru_cache(maxsize=None)
def contacts(root: Path) -> tuple[dict, ...]:
    """Every person with an email: any CSV whose header has name, role and email."""
    out = []
    for rows in _csvs(root):
        if rows and {"name", "role", "email"} <= set(rows[0]):
            out += [{"name": r["name"], "role": r["role"], "email": r["email"].strip().lower()} for r in rows if r.get("email")]
    return tuple(out)


@lru_cache(maxsize=None)
def responders(root: Path) -> frozenset[str] | None:
    """Names listed under a "Who answers" heading in any markdown file; None when no file says."""
    names: set[str] = set()
    for p in root.rglob("*.md"):
        text = p.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"^#+ *Who answers.*?$(.*?)(?=^#|\Z)", text, re.M | re.S | re.I)
        if m:
            names |= {b.split(",")[0].strip() for b in re.findall(r"^\s*[-*] +(.+)$", m.group(1), re.M)}
    return frozenset(names) or None


@lru_cache(maxsize=None)
def categories(root: Path) -> dict[str, str]:
    """Part id -> category from any CSV with a category column and an *_id column."""
    out = {}
    for rows in _csvs(root):
        if rows and "category" in rows[0]:
            key = next((k for k in rows[0] if k.endswith("_id")), None)
            out.update({r[key]: r["category"] for r in rows if key and r.get(key)})
    return out


def pick(root: Path, part_id: str | None, owner: str | None) -> dict | None:
    """The colleague to ask: the buyer for the Part's category when the agent named a buyer, else the head of
    procurement. Only people who answer email. ponytail: matches role text ("Buyer", "Head of Procurement");
    move to a routing table in config if a customer names roles differently."""
    who = responders(root)
    people = [c for c in contacts(root) if who is None or c["name"] in who]
    cat = categories(root).get(part_id or "", "")
    words = {w.lower() for w in re.findall(r"[A-Za-z]{4,}", cat)}
    buyer = next((c for c in people if "buyer" in c["role"].lower() and words & set(re.findall(r"[a-z]{4,}", c["role"].lower()))), None)
    head = next((c for c in people if "head of procurement" in c["role"].lower()), None)
    return (buyer if owner != "head_of_procurement" else None) or head or buyer


def ask_open_escalations(con, outbox, sender: str, root: Path, now=None, signoff: str = "Supplier Chaser (procurement agent)") -> list[str]:
    """Email every open escalation that has not been sent to a colleague yet. Returns the escalation ids asked."""
    asked = []
    for e in con.execute("SELECT e.* FROM escalation e JOIN \"case\" c USING (case_id) WHERE e.status='open' "
                         "AND c.state='awaiting_human'").fetchall():
        if con.execute("SELECT 1 FROM message WHERE idempotency_key=?", (f"{e['escalation_id']}:ask",)).fetchone():
            continue
        case = cs.get_case(con, e["case_id"])
        who = pick(root, case.get("part_id"), e["owner"])
        if not who:
            continue
        opts = json.loads(e["options"] or "[]")
        ref = f"Order {case.get('order_number')}/{case.get('line_number')}" if case.get("order_number") else case["case_id"]
        subject = with_case_token(f"Decision needed: {ref}", case["case_id"])
        first = re.sub(r"^(Dr|Prof)\.\s*", "", who["name"]).split()[0]   # a regex with backslashes cannot sit inside an f-string before Python 3.12
        body = (f"Hello {first},\n\n"
                f"{e['brief']}\n\nOptions:\n"
                + "\n".join(f"{i}. {o['label']}{' (recommended)' if o['key'] == e['recommended'] else ''}: {o.get('consequence') or ''}"
                            for i, o in enumerate(opts, 1))
                + "\n\nPlease reply with the number of your choice, for example: 1. You can add a comment.\n\n"
                  f"Thank you,\n{signoff}")
        mid = outbox.send(OutboundMail(sender=sender, to=who["email"], subject=subject, body=body,
                                       thread_id=f"CASE-{case['case_id']}", headers={"X-Case-Id": case["case_id"]}))
        cs.add_message(con, case_id=case["case_id"], direction="out", supplier_id=TAG + who["email"], status=STATUS,
                       subject=subject, body=body, channel_msg_id=mid, thread_id=f"CASE-{case['case_id']}",
                       template="colleague_ask", idempotency_key=f"{e['escalation_id']}:ask", now=now)
        cs.audit_write(con, actor="system:colleagues", case_id=case["case_id"], tool="ask_colleague", decision="sent",
                       output={"to": who["email"], "role": who["role"], "escalation_id": e["escalation_id"]}, now=now)
        asked.append(e["escalation_id"])
    return asked


def own_words(body: str) -> str:
    """The reply above the quoted mail."""
    cut = re.split(r"^\s*(?:>|On .+wrote:|Am .+schrieb|-----\s*Original|From: )", body or "", maxsplit=1, flags=re.M)[0]
    return cut.strip()


def choice(text: str, options: list[dict]) -> str | None:
    """The option key the reply picks: the first number standing alone at the start of a line or sentence ("1",
    "hi. 2. start…", "Option 2"), or one option's label quoted."""
    m = re.search(r"(?:^|[.!?,;:]\s+|\boption\s*|\bnr\.?\s*|#)\s*([1-9])(?=[.):,]|\s|$)", text, re.I | re.M)
    if m and int(m.group(1)) <= len(options):
        return options[int(m.group(1)) - 1]["key"]
    hits = [o["key"] for o in options if o["label"].lower() in text.lower()]
    return hits[0] if len(hits) == 1 else None


def read_answers(con, mails: list[dict], root: Path, decide, now=None) -> list[dict]:
    """Store each colleague's reply on its case and apply the option it picks. `mails` are the inbox's unmatched
    mails (message_id, sender, subject, body); `decide(con, case, escalation, option, who)` applies a choice."""
    people = {c["email"]: c for c in contacts(root)}
    done = []
    for mail in mails:
        who = people.get(parseaddr(mail["sender"])[1].lower())
        cid = parse_case_token(mail.get("subject") or "")
        if not who or not cid:
            continue
        if con.execute("SELECT 1 FROM message WHERE channel_msg_id=?", (mail["message_id"],)).fetchone():
            continue
        try:
            case = cs.get_case(con, cid)
        except cs.NotFound:
            continue
        if not con.execute("SELECT 1 FROM message WHERE case_id=? AND supplier_id=?", (cid, TAG + who["email"])).fetchone():
            continue   # we never asked this person about this case
        cs.add_message(con, case_id=cid, direction="in", supplier_id=TAG + who["email"], status=STATUS,
                       subject=mail["subject"], body=mail.get("body") or "", channel_msg_id=mail["message_id"],
                       thread_id=f"CASE-{cid}", template="colleague_answer", now=now, commit=True)
        eid = (case.get("pending_action") or {}).get("escalation_id")
        e = con.execute("SELECT * FROM escalation WHERE escalation_id=? AND status='open'", (eid,)).fetchone() if eid else None
        key = choice(own_words(mail.get("body") or ""), json.loads(e["options"] or "[]")) if e else None
        cs.audit_write(con, actor=f"human:{who['name']}", case_id=cid, tool="colleague_answer",
                       decision=key or "no_clear_option", input={"from": who["email"], "role": who["role"]}, now=now)
        if e and key and case["state"] == "awaiting_human":
            opt = next(o for o in json.loads(e["options"]) if o["key"] == key)
            decide(con, case, e, opt, f"{who['name']} ({who['role']}) by email")
        done.append({"case_id": cid, "from": who["name"], "option": key})
    return done
