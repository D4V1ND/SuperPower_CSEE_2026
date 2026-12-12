"""Ask a colleague at the customer by email when the agent escalates, and apply the choice they email back.

Who is who comes from the customer's own files, read by content: a CSV with name, role and email columns (the
contacts), a markdown section headed "Who answers" (the people who reply to email; without one, everyone counts),
and a CSV with the Part's id and a category column. The app stays the fallback: the decision buttons keep working,
and a reply that names no option is stored on the case for a person to read.
"""
from __future__ import annotations

import csv
import json
import math
import re
from email.utils import parseaddr
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import pypdf

from toolkit import casestore as cs
from toolkit import policy as P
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


@lru_cache(maxsize=None)
def limits(root: Path) -> tuple[tuple[str, float], ...]:
    """Approval limits per order by role, lowest first, from the customer's approval policy: the PDF or markdown file
    with the most rows like "Buyer < 50,000". A "≥" row (e.g. "CPO and CFO jointly") has no upper limit."""
    best: tuple = ()
    for p in [*root.rglob("*.pdf"), *root.rglob("*.md")]:
        try:
            text = "\n".join(pg.extract_text() or "" for pg in pypdf.PdfReader(p).pages) if p.suffix == ".pdf" \
                else p.read_text(encoding="utf-8", errors="ignore")
        except Exception:  # noqa: BLE001 - a file pypdf cannot read holds no limits
            continue
        rows = tuple((r.strip(), float(n.replace(",", "")) if op == "<" else math.inf)
                     for r, op, n in re.findall(r"^[\s*|-]*([A-Za-z][\w &]*?)\s*\|?\s*(<|≥|>=)\s*([\d][\d,]*)\s*\|?\s*$", text, re.M))
        best = rows if len(rows) > len(best) else best
    return best


def limit(root: Path, role: str) -> float:
    """What a person may approve per order: the highest policy row whose role name is in their role. No policy, no
    limit."""
    rows = limits(root)
    return max((n for r, n in rows if n != math.inf and r.lower() in role.lower()), default=0.0) if rows else math.inf


def approver(root: Path, value: float) -> str | None:
    """The policy role to ask about an order of this value: the lowest one above it that someone who answers email
    holds (pick() then prefers the Part's category); else the lowest that may approve it, which nobody answers by
    email, so a person decides in the app."""
    who = responders(root)
    roles = [c["role"].lower() for c in contacts(root) if who is None or c["name"] in who]
    ok = [r for r, n in limits(root) if value < n]
    return next((r for r in ok if any(r.lower() in x for x in roles)), ok[0] if ok else None)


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
    if owner and owner not in ("senior_buyer", "head_of_procurement"):   # a role the approval policy named
        fit = [c for c in people if owner.lower() in c["role"].lower()]
        return next((c for c in fit if words & set(re.findall(r"[a-z]{4,}", c["role"].lower()))), fit[0] if fit else None)
    return (buyer if owner != "head_of_procurement" else None) or head or buyer


DRAFT_OPTIONS = [{"key": "approve", "label": "Approve and send it as written"},
                 {"key": "rewrite", "label": "Don't send it: write what to change and the agent rewrites it"}]
PAUSE_OPTIONS = [{"key": "continue", "label": "Hand it back to the agent: write what it should do next"},
                 {"key": "close", "label": "Close the case as solved"}]


REPLY_HOURS = 24   # ponytail: one wait for every last question; per Line Stopper urgency if 24 h proves too slow


def _question(q) -> dict:
    opts = json.loads(q["options"] or "null") or []
    return {"key": q["qid"], "kind": "question", "title": "Question", "text": f"The agent asks: {q['text']}",
            "options": [{"key": f"o{i}", "label": o} for i, o in enumerate(opts, 1)] or None}


def pending(con, case: dict) -> dict | None:
    """What a paused case waits on, as one ask: the main point (key stable while it waits, kind, title, text, options
    (None: any words answer it), owner) plus `items`, every open point in the order they are numbered (the main one
    first, then the agent's other open questions), `round` (the how-many-th question to people this is) and, on the
    last round, `default`: the safe option that applies with no reply by `due`. After the cap the case is handed
    over: kind handover, text a summary of what is known and still open, nothing to email. None when nothing waits,
    or a person took the case over in the app."""
    if case["state"] != "awaiting_human":
        return None
    cid = case["case_id"]
    pa = case.get("pending_action") if isinstance(case.get("pending_action"), dict) else {}
    t = con.execute("SELECT seq, tool, ts FROM audit_log WHERE case_id=? AND decision='transition' AND state_after='awaiting_human' "
                    "ORDER BY seq DESC LIMIT 1", (cid,)).fetchone()
    if not t or t["tool"] == "takeover":
        return None
    e = con.execute("SELECT * FROM escalation WHERE escalation_id=? AND status='open'", (pa.get("escalation_id"),)).fetchone() \
        if pa.get("escalation_id") else None
    d = con.execute("SELECT * FROM message WHERE message_id=? AND status='draft'", (pa.get("draft_message_id"),)).fetchone() \
        if pa.get("draft_message_id") else None
    qs = [_question(q) for q in con.execute("SELECT * FROM open_question WHERE case_id=? AND status='open' ORDER BY asked_at, qid", (cid,))]
    if e:
        main = {"key": e["escalation_id"], "kind": "escalation", "title": "Decision needed", "text": e["brief"],
                "options": json.loads(e["options"] or "[]"), "recommended": e["recommended"], "owner": e["owner"], "row": e}
    elif d:
        main = {"key": d["message_id"], "kind": "draft", "title": "Approve an email", "options": DRAFT_OPTIONS,
                "text": f"The agent wants to send this email:\n\n----\nSubject: {d['subject']}\n\n{d['body_text']}\n----"}
    elif qs:
        main = qs[0]
    else:
        note = pa.get("escalation") or pa.get("reason") or "The agent stopped and needs a person to say what comes next."
        main = {"key": f"P{t['seq']}", "kind": "pause", "title": "Direction needed", "options": PAUSE_OPTIONS,
                "text": f"The agent paused this case: {note}"}
    items = [main] + [q for q in qs if q["key"] != main["key"]]
    p = {**main, "items": items, "round": cs.questions_asked(con, cid)}
    if pa.get("handover") or p["round"] > cs.QUESTION_CAP:
        known = [f"- {q['text']} -> {q['answer']}" for q in cs.list_questions(con, cid) if q["status"] == "answered"]
        known += [f"- {c['supplier_id']}: {str(c['status']).replace('_', ' ')}" for c in cs.list_candidates(con, cid)]
        still = [f"- {i['title']}: {i['text']}" for i in items]
        return {**p, "key": f"H{t['seq']}", "kind": "handover", "title": "Handed to you",
                "text": f"The agent asked people {cs.QUESTION_CAP} times on this case and stops asking. It is yours now.\n"
                        f"Known so far:\n" + "\n".join(known or ["- nothing answered yet"])
                        + "\nStill open:\n" + "\n".join(still)}
    o = P.safe_default(main["options"]) if p["round"] == cs.QUESTION_CAP and main["kind"] == "escalation" else None
    if o:
        sent = con.execute("SELECT at FROM message WHERE case_id=? AND template='colleague_ask' AND idempotency_key LIKE ? "
                           "AND body_text LIKE '%my last question%' ORDER BY at LIMIT 1", (cid, f"{main['key']}:ask%")).fetchone()
        due = (cs._parse_ts(sent[0]) if sent else datetime.now(timezone.utc)) + timedelta(hours=REPLY_HOURS)
        p["default"] = {"key": o["key"], "n": main["options"].index(o) + 1, "label": o["label"],
                        "due": due.strftime("%Y-%m-%d %H:%M UTC"), "due_at": due.isoformat() if sent else None}
    return p


def asked(con, case: dict, root: Path) -> str | None:
    """'Name, Role' of the colleague emailed about what the case waits on now."""
    p = pending(con, case)
    r = con.execute("SELECT supplier_id FROM message WHERE idempotency_key LIKE ? ORDER BY rowid DESC",
                    (f"{p['key']}:ask%",)).fetchone() if p else None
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
        who = pick(root, case.get("part_id"), p.get("owner")) if p and p["kind"] != "handover" else None
        if not who or con.execute("SELECT 1 FROM message WHERE idempotency_key IN (?,?) AND supplier_id=?",
                                  (f"{p['key']}:ask", f"{p['key']}:ask:{who['email']}", TAG + who["email"])).fetchone():
            continue   # asked this person already (the first format has no email)
        cid, ref = case["case_id"], _about(case, claims).split(" · ")[0]
        title = p["title"] if len(p["items"]) == 1 else f"{len(p['items'])} points to decide"
        subject = with_case_token(f"{title}: {ref} ({p['key']})", cid)
        how = _how(p)
        first = re.sub(r"^(Dr|Prof)\.\s*", "", who["name"]).split()[0]   # a regex with backslashes cannot sit inside an f-string before Python 3.12
        body = (f"Hello {first},\n\n{_about(case, claims)}\n\n{how}"
                f"\n\nThank you,\n{signoff}")
        mid = outbox.send(OutboundMail(sender=sender, to=who["email"], subject=subject, body=body,
                                       thread_id=f"CASE-{cid}", headers={"X-Case-Id": cid}))
        cs.add_message(con, case_id=cid, direction="out", supplier_id=TAG + who["email"], status=STATUS, subject=subject,
                       body=body, channel_msg_id=mid, thread_id=f"CASE-{cid}", template="colleague_ask",
                       idempotency_key=f"{p['key']}:ask:{who['email']}", now=now)
        cs.audit_write(con, actor="system:colleagues", case_id=cid, tool="ask_colleague", decision="sent",
                       output={"to": who["email"], "role": who["role"], "kind": p["kind"], "key": p["key"],
                               "items": [i["key"] for i in p["items"]]}, now=now)
        out.append(p["key"])
    return out


def _opts(options: list, mark: str, rec: str | None) -> str:
    return "\n".join(f"{mark.format(i=i, a=chr(96 + i))} {o['label']}{' (recommended)' if o['key'] == rec else ''}"
                     f"{': ' + o['consequence'] if o.get('consequence') else ''}" for i, o in enumerate(options, 1))


def _how(p: dict) -> str:
    """The ask: one point with numbered options, or every open point numbered with lettered options, then how to
    reply. The last question says what happens with no reply."""
    last = (f"\n\nThis is my last question on this case. With no reply by {p['default']['due']} I'll choose "
            f"{p['default']['n']}: {p['default']['label']}.") if p.get("default") else ""
    if len(p["items"]) == 1:
        if not p["options"]:
            return f"{p['text']}\n\nPlease reply with your answer. The agent continues with it."
        n = len(p["options"])
        nums = " or ".join([", ".join(str(i) for i in range(1, n)), str(n)]) if n > 1 else "1"
        return (f"{p['text']}\n\nOptions:\n{_opts(p['options'], '{i}.', p.get('recommended'))}\n\n"
                f"Reply {nums}. Add a comment after the number if you like.{last}")
    parts = [f"{i}. {it['title']}: {it['text']}\n" + (_opts(it["options"], "   {a})", it.get("recommended")) if it["options"]
                                                    else "   (reply in your own words)") for i, it in enumerate(p["items"], 1)]
    ex = ", ".join(f"{i}a" if it["options"] else f"{i} <your answer>" for i, it in enumerate(p["items"], 1))
    last = last.replace(f"choose {p['default']['n']}:", f"choose 1{chr(96 + p['default']['n'])}:") if last else ""
    return ("\n\n".join(parts) + f"\n\nPlease answer every point, one line each, for example: {ex}.{last}")


def per_item(text: str, items: list[dict]) -> dict[int, str]:
    """A reply to several numbered points: "1a, 2b" on one line, or one line per point ("1b mention the partial
    delivery", "2 yes, split it"). Point -> its words, a letter turned into its option number ("2 mention ...").
    Letters count only for points with options."""
    letter = lambda i, a: str(ord(a.lower()) - 96) if a and items[i - 1]["options"] else a
    out: dict[int, str] = {}
    for line in (x for ln in text.splitlines()   # "1a, 2 500 pieces, 3b": split only a line that starts with a point
                 for x in (re.split(r"[,;]\s*(?=[1-9](?!\d)\s*[.):-]?\s*\S)", ln) if re.match(r"\s*[1-9](?!\d)", ln) else [ln])):
        pairs = [(int(i), a) for i, a in re.findall(r"(?<![\w.,])([1-9])(?!\d)\s*[.):]?\s*([a-dA-D])(?!\w)", line)
                 if int(i) <= len(items) and items[int(i) - 1]["options"]]
        if len(pairs) > 1:
            for i, a in pairs:
                out.setdefault(i, letter(i, a))
            continue
        m = re.match(r"\s*([1-9])(?!\d)\s*[.):-]?\s*(?:([a-dA-D])(?!\w)[.):,]?)?\s*(.*?)\s*$", line)
        if m and int(m[1]) <= len(items) and (m[2] or m[3]):
            i = int(m[1])
            words = m[3] if m[2] and items[i - 1]["options"] else " ".join(x for x in (m[2], m[3]) if x)
            out.setdefault(i, " ".join(x for x in (letter(i, m[2]) if items[i - 1]["options"] else None, words) if x))
    return out


def _as_asked(con, cid: str, key: str, email: str, p: dict) -> list[dict]:
    """The points in the order the email numbered them. A point answered since then stays in its place as done;
    an email sent before points were numbered asked about the main point alone."""
    now = {i["key"]: i for i in p["items"]}
    for (out,) in con.execute("SELECT output FROM audit_log WHERE case_id=? AND tool='ask_colleague' ORDER BY seq DESC", (cid,)):
        o = json.loads(out or "{}")
        if o.get("key") == key and o.get("to") == email:
            return [now.get(k) or {"key": k, "kind": "done", "options": None} for k in o.get("items") or [key]]
    return [p]


def apply_defaults(con, apply, now=None) -> list[dict]:
    """The last question's safe option, for every case whose person did not reply in time. Never anything financial:
    pending() offers a default only from options with no figures and no money words (policy.safe_default)."""
    now = now or datetime.now(timezone.utc)
    done = []
    for row in con.execute('SELECT * FROM "case" WHERE state=\'awaiting_human\'').fetchall():
        case = cs.case_dict(row)
        p = pending(con, case)
        d = p and p.get("default")
        if not d or not d["due_at"] or now < datetime.fromisoformat(d["due_at"]):   # not announced yet: never applies
            continue
        who = f"nobody replied by {d['due']} (safe default)"
        # ponytail: recorded as a person's choice because only a person may decide a paused case; the audit row and
        # the who text say it was silence
        did = apply(con, case, {**p, "items": [p]}, str(d["n"]), who, None)
        cs.audit_write(con, actor="system:colleagues", case_id=case["case_id"], tool="no_reply_default", decision=did or "none",
                       input={"key": p["key"], "option": d["key"], "due": d["due"]})
        done.append({"case_id": case["case_id"], "key": p["key"], "did": did})
    return done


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
    the inbox's unmatched mails (message_id, sender, subject, body); `apply(con, case, item, text, who, src)` acts and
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
        keys = [r[0].split(":ask")[0] for r in con.execute("SELECT idempotency_key FROM message WHERE case_id=? AND supplier_id=? "
                                               "AND template='colleague_ask' ORDER BY at", (cid, TAG + who["email"]))]
        if not keys:
            continue   # we never asked this person about this case
        mid = cs.add_message(con, case_id=cid, direction="in", supplier_id=TAG + who["email"], status=STATUS,
                       subject=mail["subject"], body=mail.get("body") or "", channel_msg_id=mail["message_id"],
                       thread_id=f"CASE-{cid}", template="colleague_answer", now=now, commit=True)
        tag = re.search(r"\(([^()]+)\)\s*\[CASE-", mail["subject"])
        if tag and tag[1] not in keys:
            continue   # answers an ask we never sent: another copy of the app sharing this mailbox and case numbers
        key = tag[1] if tag else keys[-1]   # older asks have no (key)
        p = pending(con, case)
        if p and p["key"] == key:
            p = {**p, "items": _as_asked(con, cid, key, who["email"], p)}
        did = apply(con, case, p, own_words(mail.get("body") or ""), f"{who['name']} ({who['role']}) by email",
                    {"role": who["role"], "reply_id": mid}) \
            if p and p["key"] == key else None
        cs.audit_write(con, actor=f"human:{who['name']}", case_id=cid, tool="colleague_answer",
                       decision=did or ("no_clear_answer" if p and p["key"] == key else "stale"),
                       input={"from": who["email"], "role": who["role"], "key": key}, now=now)
        done.append({"case_id": cid, "from": who["name"], "key": key, "did": did})
    return done
