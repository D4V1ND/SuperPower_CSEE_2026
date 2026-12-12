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


DRAFT_OPTIONS = [{"key": "approve", "label": "Approve and send it as written"},
                 {"key": "rewrite", "label": "Don't send it: write what to change and the agent rewrites it"}]
PAUSE_OPTIONS = [{"key": "continue", "label": "Hand it back to the agent: write what it should do next"},
                 {"key": "close", "label": "Close the case as solved"}]


def pending(con, case: dict) -> dict | None:
    """What a paused case waits on, as one thing to ask: key (stable while it waits), kind, title, text, options
    (None: any words answer it) and owner. None when nothing waits, or a person took the case over in the app."""
    if case["state"] != "awaiting_human":
        return None
    pa = case.get("pending_action") if isinstance(case.get("pending_action"), dict) else {}
    e = con.execute("SELECT * FROM escalation WHERE escalation_id=? AND status='open'", (pa.get("escalation_id"),)).fetchone() \
        if pa.get("escalation_id") else None
    if e:
        return {"key": e["escalation_id"], "kind": "escalation", "title": "Decision needed", "text": e["brief"],
                "options": json.loads(e["options"] or "[]"), "recommended": e["recommended"], "owner": e["owner"], "row": e}
    d = con.execute("SELECT * FROM message WHERE message_id=? AND status='draft'", (pa.get("draft_message_id"),)).fetchone() \
        if pa.get("draft_message_id") else None
    if d:
        return {"key": d["message_id"], "kind": "draft", "title": "Approve an email", "options": DRAFT_OPTIONS,
                "text": f"The agent wants to send this email:\n\n----\nSubject: {d['subject']}\n\n{d['body_text']}\n----"}
    q = con.execute("SELECT * FROM open_question WHERE case_id=? AND status='open' ORDER BY asked_at, qid",
                    (case["case_id"],)).fetchone()
    if q:
        return {"key": q["qid"], "kind": "question", "title": "Question", "text": f"The agent asks: {q['text']}", "options": None}
    t = con.execute("SELECT seq, tool FROM audit_log WHERE case_id=? AND decision='transition' AND state_after='awaiting_human' "
                    "ORDER BY seq DESC LIMIT 1", (case["case_id"],)).fetchone()
    if not t or t["tool"] == "takeover":
        return None
    note = pa.get("escalation") or pa.get("reason") or "The agent stopped and needs a person to say what comes next."
    return {"key": f"P{t['seq']}", "kind": "pause", "title": "Direction needed", "options": PAUSE_OPTIONS,
            "text": f"The agent paused this case: {note}"}


def asked(con, case: dict, root: Path) -> str | None:
    """'Name, Role' of the colleague emailed about what the case waits on now."""
    p = pending(con, case)
    r = con.execute("SELECT supplier_id FROM message WHERE idempotency_key=?", (f"{p['key']}:ask",)).fetchone() if p else None
    who = {c["email"]: c for c in contacts(root)}.get(r[0][len(TAG):]) if r else None
    return f"{who['name']}, {who['role']}" if who else None


def _about(case: dict, claims) -> str:
    """One line on which order this is: order, Part, Supplier, need date."""
    part = sup = None
    if claims is not None:
        part = next(iter(claims.execute("SELECT name FROM part WHERE part_id=?", (case.get("part_id"),)).fetchall()), [None])[0]
        sup = next(iter(claims.execute("SELECT name FROM supplier WHERE supplier_id=?", (case.get("supplier_id"),)).fetchall()), [None])[0]
    bits = [f"Order {case['order_number']}/{case['line_number']}" if case.get("order_number") else case["case_id"],
            part or case.get("part_id"), f"Supplier {sup or case.get('supplier_id')}",
            f"needed by {case['need_date']}" if case.get("need_date") else None]
    return " · ".join(b for b in bits if b)


def ask_open(con, outbox, sender: str, root: Path, claims=None, now=None,
             signoff: str = "Supplier Chaser (procurement agent)") -> list[str]:
    """Email what every paused case waits on (a decision, a draft to approve, a question, a pause) to the right
    colleague, once per item. Returns the keys asked."""
    out = []
    for row in con.execute('SELECT * FROM "case" WHERE state=\'awaiting_human\'').fetchall():
        case = cs.case_dict(row)
        p = pending(con, case)
        if not p or con.execute("SELECT 1 FROM message WHERE idempotency_key=?", (f"{p['key']}:ask",)).fetchone():
            continue
        who = pick(root, case.get("part_id"), p.get("owner"))
        if not who:
            continue
        cid, ref = case["case_id"], _about(case, claims).split(" · ")[0]
        subject = with_case_token(f"{p['title']}: {ref} ({p['key']})", cid)
        if p["options"]:
            how = ("Options:\n" + "\n".join(f"{i}. {o['label']}{' (recommended)' if o['key'] == p.get('recommended') else ''}"
                                             f"{': ' + o['consequence'] if o.get('consequence') else ''}" for i, o in enumerate(p["options"], 1))
                   + "\n\nPlease reply with the number of your choice, for example: 1. Add a comment after it if you like.")
        else:
            how = "Please reply with your answer. The agent continues with it."
        first = re.sub(r"^(Dr|Prof)\.\s*", "", who["name"]).split()[0]   # a regex with backslashes cannot sit inside an f-string before Python 3.12
        body = (f"Hello {first},\n\n{_about(case, claims)}\n\n{p['text']}\n\n{how}"
                f"\n\nThank you,\n{signoff}")
        mid = outbox.send(OutboundMail(sender=sender, to=who["email"], subject=subject, body=body,
                                       thread_id=f"CASE-{cid}", headers={"X-Case-Id": cid}))
        cs.add_message(con, case_id=cid, direction="out", supplier_id=TAG + who["email"], status=STATUS, subject=subject,
                       body=body, channel_msg_id=mid, thread_id=f"CASE-{cid}", template="colleague_ask",
                       idempotency_key=f"{p['key']}:ask", now=now)
        cs.audit_write(con, actor="system:colleagues", case_id=cid, tool="ask_colleague", decision="sent",
                       output={"to": who["email"], "role": who["role"], "kind": p["kind"], "key": p["key"]}, now=now)
        out.append(p["key"])
    return out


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


def read_answers(con, mails: list[dict], root: Path, apply, now=None) -> list[dict]:
    """Store each colleague's reply on its case and act on it when it answers what the case waits on now. `mails` are
    the inbox's unmatched mails (message_id, sender, subject, body); `apply(con, case, item, text, who)` acts and
    returns what it did, or None when the reply is unclear (it then waits for a person in the app)."""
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
        keys = [r[0][:-4] for r in con.execute("SELECT idempotency_key FROM message WHERE case_id=? AND supplier_id=? "
                                               "AND template='colleague_ask' ORDER BY at", (cid, TAG + who["email"]))]
        if not keys:
            continue   # we never asked this person about this case
        cs.add_message(con, case_id=cid, direction="in", supplier_id=TAG + who["email"], status=STATUS,
                       subject=mail["subject"], body=mail.get("body") or "", channel_msg_id=mail["message_id"],
                       thread_id=f"CASE-{cid}", template="colleague_answer", now=now, commit=True)
        key = next((k for k in reversed(keys) if f"({k})" in mail["subject"]), keys[-1])   # older asks have no (key)
        p = pending(con, case)
        did = apply(con, case, p, own_words(mail.get("body") or ""), f"{who['name']} ({who['role']}) by email") \
            if p and p["key"] == key else None
        cs.audit_write(con, actor=f"human:{who['name']}", case_id=cid, tool="colleague_answer",
                       decision=did or ("no_clear_answer" if p and p["key"] == key else "stale"),
                       input={"from": who["email"], "role": who["role"], "key": key}, now=now)
        done.append({"case_id": cid, "from": who["name"], "key": key, "did": did})
    return done
