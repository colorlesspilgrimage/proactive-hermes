#!/usr/bin/env python3
"""Facts the mail radar gate works out before the agent wakes: the Sent check and ledger candidates.

Both are deterministic and read-only. The result puts headers, ids, `sent` and candidate keys on each new message and
nothing else: no body, no preview, no ledger text. A body preview never goes into the agent's prompt.

Sent check. For each account that has new mail, the gate lists the newest envelopes of that account's Sent folder with
himalaya (`folder list`, then `envelope list`: headers only, no bodies, no flag changes). Only a sent message newer
than the mail counts:
  answered    it is addressed to the mail's sender, or it is a reply (Re, Aw, Sv, Vs, R) with the same subject once
              prefixes are stripped
  maybe       it has the same subject but is not a reply and not to the sender (a fresh mail with a common subject)
  none        nothing like that was sent. A forward (Fwd, Fw, Wg, Tr, Rv) never counts, a forward to a colleague is
              not an answer
  unreadable  the Sent folder could not be read. Never "unanswered".

Candidates. Existing desk matters (promises, goals, actions, recently said items) that look related to the sender or
the subject, as keys only, so the agent reuses a key instead of raising the same matter twice.
"""
from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone
from email.utils import getaddresses
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -P / PYTHONSAFEPATH: the script folder is not on sys.path
import google_backend
import phconf

# Folder names tried in this order. Gmail and iCloud come first; the rest cover other IMAP servers.
SENT_NAMES = ("[Gmail]/Sent Mail", "Sent Messages", "Sent Items", "Sent", "INBOX.Sent", "INBOX/Sent")
SENT_SCAN = 30           # newest sent envelopes read per account
GMAIL_ACCOUNT = "gmail"  # connector Gmail account label used by the mail gate
GMAIL_SENT_QUERY = "in:sent"
MAX_CANDIDATES = 5
MAX_NEEDLES = 10         # search words per mail, most telling first
LEDGER_ROWS = 50         # rows one needle may return
KEY = re.compile(r"^[a-z0-9][a-z0-9-]{2,79}$")
REPLY_TAGS = {"re", "aw", "sv", "vs", "r"}
FORWARD_TAGS = {"fwd", "fw", "wg", "tr", "rv"}
REPLY_PREFIX = re.compile(r"^\s*(?:(?:re|fwd?|aw|sv|rv|wg|tr|vs|r)\s*(?:\[\d+\])?\s*:\s*)+", re.I)
_TAG = re.compile(r"^\s*([a-z]{1,3})\s*(?:\[\d+\])?\s*:", re.I)
# What a context message may carry. Anything else (a body, a snippet, a preview) is dropped.
HEADER_FIELDS = ("account", "folder", "id", "date", "from", "subject", "injection_suspected", "injection_probability")

FREE_MAIL = {"gmail", "googlemail", "icloud", "me", "mac", "outlook", "hotmail", "live", "msn", "yahoo", "aol",
             "proton", "protonmail", "pm", "gmx", "yandex", "fastmail"}
SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu"}   # acme.co.example: the brand is the label before these
GENERIC_LOCAL = {"info", "hello", "hallo", "contact", "support", "team", "admin", "sales", "office", "mail", "post",
                 "noreply", "billing", "accounts", "account", "service", "services", "help", "events", "press", "jobs",
                 "invoices", "invoice", "reply", "donotreply", "mailer", "alerts", "news", "newsletter", "updates",
                 "orders", "receipts", "system", "customer", "care", "marketing", "finance", "accounting", "payments",
                 "notifications", "notification", "notify", "vip", "security", "no"}
# Company names often carry one of these (fabrikamglobal is Fabrikam); the ledger says "Fabrikam", so both forms are searched.
AFFIXES = sorted({"global", "group", "mail", "email", "inc", "corp", "hq", "app", "apps", "labs", "lab", "team", "info",
                  "invoices", "invoice", "billing", "noreply", "notifications", "notify", "support", "services",
                  "service", "online", "systems", "solutions", "tech", "technologies", "holdings", "international",
                  "ltd", "llc", "gmbh", "co", "company", "accounts", "mailer", "customer", "secure"},
                 key=lambda a: (-len(a), a))
# Words and acronyms that say nothing about a company or a matter.
GENERIC_WORDS = {"meeting", "update", "updates", "question", "questions", "request", "thanks", "thank", "hello",
                 "regarding", "please", "reminder", "follow", "following", "invoice", "invoices", "payment", "receipt",
                 "order", "confirmation", "notification", "document", "documents", "report", "email", "message",
                 "today", "tomorrow", "urgent", "important", "action", "required", "review", "details", "information",
                 "account", "attached", "attachment", "attachments", "image", "images", "file", "files", "statement",
                 "status", "confirm", "confirmed", "verify", "verification", "welcome", "security", "alert", "alerts",
                 "your", "with", "from", "about", "this", "that", "have", "will", "been", "just", "need", "needs",
                 "re", "fwd", "fw", "the", "and", "for", "you", "are", "not", "new", "fyi", "asap", "eod", "pdf", "doc",
                 "free", "sale", "now", "help", "info", "news", "mail", "test", "demo", "only", "last", "fast", "best",
                 "plus", "more", "view", "read", "open", "here", "link", "code", "sign", "inc", "llc", "ltd", "vip",
                 "rsvp", "all", "any", "can", "has", "was", "get", "see", "out", "off", "done", "copy", "draft",
                 "final", "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec", "mon",
                 "tue", "wed", "thu", "fri", "sat", "sun"}


def _himalaya(args: list[str], timeout: int = 25) -> str:
    proc = subprocess.run(["himalaya", *args], capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"himalaya failed: {' '.join(args[:4])}")
    return proc.stdout


def owner_emails() -> set[str]:
    owner = phconf.CFG.get("owner") or {}
    return {str(e).strip().lower() for field in ("work_emails", "personal_emails") for e in (owner.get(field) or [])
            if str(e).strip()}


def configured_accounts() -> set[str]:
    """Names of the himalaya accounts the desk was given (mail.himalaya_accounts, plain names or {"account": name})."""
    raw = (phconf.CFG.get("mail") or {}).get("himalaya_accounts")
    names = [str((a.get("account") if isinstance(a, dict) else a) or "").strip() for a in (raw if isinstance(raw, list) else [])]
    return {n for n in names if n}


def headers_only(message: dict) -> dict:
    return {k: message[k] for k in HEADER_FIELDS if k in message}


# --------------------------------------------------------------------------- Sent check

def _when(value) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _addresses(value) -> set[str]:
    """Every address in a himalaya `to`: one {name, addr} object, a list of them, or a header string."""
    if isinstance(value, dict):
        value = [value]
    if isinstance(value, list):
        return {str(v.get("addr") if isinstance(v, dict) else v).strip().lower() for v in value
                if (v.get("addr") if isinstance(v, dict) else v)}
    return {addr.strip().lower() for _, addr in getaddresses([str(value or "")]) if addr}


def normalize_subject(subject) -> str:
    return " ".join(REPLY_PREFIX.sub("", str(subject or "")).split()).casefold()


def sent_folder(account: str, run=None) -> str | None:
    """The account's Sent folder: the first of SENT_NAMES the server lists. None when the list cannot be read."""
    run = run or _himalaya
    rows = json.loads(run(["folder", "list", "-a", account, "-o", "json"]))
    by_fold = {str(r["name"]).casefold(): str(r["name"]) for r in rows if isinstance(r, dict) and r.get("name")}
    return next((by_fold[n.casefold()] for n in SENT_NAMES if n.casefold() in by_fold), None)


def sent_rows(account: str, run=None) -> list[dict] | None:
    """Newest SENT_SCAN envelopes of the account's Sent folder, or None when it cannot be read."""
    run = run or _himalaya
    if account not in configured_accounts():
        return None   # never read a mailbox the desk was not given
    try:
        folder = sent_folder(account, run)
        if not folder:
            return None
        rows = json.loads(run(["envelope", "list", "-a", account, "-f", folder, "-o", "json", "-s", str(SENT_SCAN)]))
    except Exception:
        return None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else None


def connector_sent_rows(search=None) -> list[dict] | None:
    """Newest SENT_SCAN sent messages through the Google backend (connector), or None when it cannot be read.

    Rows are mapped to the shape find_reply/_addresses use (id, threadId, from, to, subject, date, labels).
    When the labels list is present only rows carrying Gmail's SENT label id count as sent.
    """
    run = search or google_backend.gmail_search
    try:
        rows = run(GMAIL_SENT_QUERY, max_results=SENT_SCAN)
    except Exception:
        return None
    if not isinstance(rows, list):
        return None
    out = []
    for row in rows[:SENT_SCAN]:
        if not isinstance(row, dict):
            continue
        labels = row.get("labels")
        if isinstance(labels, list) and "SENT" not in labels:
            continue
        out.append({
            "id": row.get("id") or "",
            "threadId": row.get("threadId") or "",
            "from": row.get("from") or "",
            "to": row.get("to") or "",
            "subject": row.get("subject") or "",
            "date": row.get("date") or "",
            "labels": list(labels) if isinstance(labels, list) else [],
        })
    return out


def is_connector_account(account: str) -> bool:
    """The connector Gmail account, or a connector message that is not a configured himalaya account."""
    if phconf.google_backend() != "connector":
        return False
    return account == GMAIL_ACCOUNT or account not in configured_accounts()


def subject_tags(subject) -> set[str]:
    """The reply and forward tags that lead a subject, lower case: "Re: Fwd: x" gives {"re", "fwd"}."""
    text, tags = str(subject or ""), set()
    while (m := _TAG.match(text)) and m.group(1).casefold() in REPLY_TAGS | FORWARD_TAGS:
        tags.add(m.group(1).casefold())
        text = text[m.end():]
    return tags


def find_reply(message: dict, rows: list[dict] | None) -> tuple[str, dict | None]:
    """("answered" | "maybe" | "none", the sent row behind it). Only rows newer than MESSAGE count, the newest wins
    within a kind, and answered beats maybe."""
    arrived = _when(message.get("date"))
    sender = str(message.get("from") or "").strip().lower()
    subject = normalize_subject(message.get("subject"))
    found: dict[str, tuple[datetime, dict]] = {}
    for row in rows or []:
        at = _when(row.get("date"))
        if arrived is None or at is None or at <= arrived:
            continue
        tags = subject_tags(row.get("subject"))
        if sender and sender in _addresses(row.get("to")):
            kind = "answered"
        elif subject and normalize_subject(row.get("subject")) == subject and not tags & FORWARD_TAGS:
            kind = "answered" if tags & REPLY_TAGS else "maybe"
        else:
            continue
        if kind not in found or at > found[kind][0]:
            found[kind] = (at, row)
    for kind in ("answered", "maybe"):
        if kind in found:
            return kind, found[kind][1]
    return "none", None


def sent_status(message: dict, rows: list[dict] | None) -> str:
    """answered | maybe | none | unreadable. ROWS None means the Sent folder could not be read."""
    if str(message.get("from") or "").strip().lower() in owner_emails():
        return "none"   # the owner's own mail is not waiting for an answer from the owner
    if rows is None or _when(message.get("date")) is None:
        return "unreadable"
    return find_reply(message, rows)[0]


# --------------------------------------------------------------------------- ledger candidates

def _strip_affixes(word: str) -> str:
    """fabrikamglobal -> fabrikam. Strips known company affixes while at least 3 letters remain: from the end for any affix
    (a two letter one needs 4 letters left, so "acmehq" is "acme"), from the start only for affixes of 4 letters or
    more, so "coinbase" is not read as "inbase"."""
    changed = True
    while changed:
        changed = False
        for affix in AFFIXES:
            floor = 4 if len(affix) <= 2 else 3
            if len(affix) >= 4 and word.startswith(affix) and len(word) - len(affix) >= floor:
                word, changed = word[len(affix):], True
                break
            if word.endswith(affix) and len(word) - len(affix) >= floor:
                word, changed = word[:-len(affix)], True
                break
    return word


def _brand(message: dict) -> list[str]:
    """Who sent it: the company in the domain (affixes stripped first, then as written) and the sender's own name
    words. The owner's own domain says nothing, and a free mail provider is not a company."""
    sender = str(message.get("from") or "").strip().lower()
    local, _, domain = sender.partition("@")
    out: list[str] = []
    labels = [p for p in domain.split(".") if p]
    if len(labels) >= 3 and labels[-2] in SECOND_LEVEL:
        labels = labels[:-2] + labels[-1:]
    stem = labels[-2] if len(labels) >= 2 else ""
    if stem and stem not in FREE_MAIL and domain not in {e.partition("@")[2] for e in owner_emails()}:
        parts = [p for p in re.split(r"[-_]+", stem) if p and p not in AFFIXES]   # acme-labs: "acme", not "labs"
        out += [t for t in (_strip_affixes(p) for p in parts) if len(t) >= 3 and t not in GENERIC_WORDS]
        out.append(stem)
    if local not in GENERIC_LOCAL:
        out += [p for p in re.split(r"[^a-z]+", local) if len(p) >= 3 and p not in GENERIC_LOCAL and p not in GENERIC_WORDS][:3]
    return [w for w in dict.fromkeys(out) if len(w) >= 3]


def _identifiers(subject) -> list[str]:
    """What a subject names that a ledger row would repeat: digit runs of 5 or more (an account or invoice number),
    ALL-CAPS acronyms of 3 or 4 letters (TUVA, WDGT, AWS) and letter-and-digit codes (B2B, INV2041)."""
    out = []
    for token in re.findall(r"[^\W_]+", REPLY_PREFIX.sub("", str(subject or ""))):
        low = token.casefold()
        if token.isdigit():
            keep = len(token) >= 5
        elif token.isalpha():
            keep = token.isupper() and 3 <= len(token) <= 4 and low not in GENERIC_WORDS
        else:
            keep = 3 <= len(token) <= 12 and any(c.isdigit() for c in token) and any(c.isalpha() for c in token)
        if keep:
            out.append(low)
    return list(dict.fromkeys(out))


def _words(subject, taken: list[str]) -> list[str]:
    """The three longest ordinary subject words (5 letters or more): weak evidence, a coincidence is easy."""
    found = {w for w in re.findall(r"[^\W\d_]{5,}", normalize_subject(subject)) if w not in GENERIC_WORDS and w not in taken}
    return sorted(found, key=lambda w: (-len(w), w))[:3]


def _needles(message: dict) -> list[tuple[str, str]]:
    """(needle, tier) in the order they are worth searching: brand (sender), id (subject identifiers), word."""
    brand = _brand(message)
    ids = [w for w in _identifiers(message.get("subject")) if w not in brand]
    words = _words(message.get("subject"), brand + ids)
    pairs = [(w, "brand") for w in brand] + [(w, "id") for w in ids] + [(w, "word") for w in words]
    return pairs[:MAX_NEEDLES]


def needles(message: dict) -> list[str]:
    """Words that tie a mail to an existing matter, most telling first: the sender's company and name, identifiers in
    the subject (account numbers, acronyms), then a few ordinary subject words."""
    return [w for w, _ in _needles(message)]


def candidates(message: dict, search=None) -> list[dict]:
    """Up to MAX_CANDIDATES existing matters that look related, {"key", "source"} each (no ledger text). SEARCH
    defaults to ea_resolve.search_ledgers, which reads the ledgers under phconf.state_dir() and matches whole words.

    Each needle is searched alone, so every row is credited with exactly the needles it holds and no row is lost to a
    cap shared with other needles. A row is a candidate when it holds a brand or an identifier, or at least two of the
    ordinary subject words (one shared word is a coincidence). A needle that many rows hold (the owner's own company
    in a subject) counts for less than one that few rows hold. Rows holding the sender's brand rank first, then rows
    with more identifiers, then more words."""
    pairs = _needles(message)
    if not pairs:
        return []
    if search is None:
        import ea_resolve
        search = ea_resolve.search_ledgers
    sources: dict[str, str] = {}
    held: list[tuple[str, set[str]]] = []       # (tier, keys of the rows that hold the needle)
    for word, tier in pairs:
        keys: set[str] = set()
        for row in search(word, [], with_decisions=False, limit=LEDGER_ROWS).get("ledger") or []:
            key = row.get("key") if isinstance(row, dict) else None
            if isinstance(key, str) and KEY.match(key):
                keys.add(key)
                sources.setdefault(key, str(row.get("source") or ""))
        held.append((tier, keys))
    score: dict[str, dict] = {}
    for tier, keys in held:
        for key in keys:
            row = score.setdefault(key, {"brand": 0.0, "id": 0.0, "word": 0.0, "words": 0, "seen": len(score)})
            row[tier] += 1 / len(keys)
            row["words"] += tier == "word"
    eligible = [(key, row) for key, row in score.items() if row["brand"] or row["id"] or row["words"] >= 2]
    eligible.sort(key=lambda kv: (-(kv[1]["brand"] > 0), -kv[1]["brand"], -kv[1]["id"], -kv[1]["word"], kv[1]["seen"]))
    return [{"key": key, "source": sources[key]} for key, _ in eligible[:MAX_CANDIDATES]]


# --------------------------------------------------------------------------- the gate's entry point

def enrich(messages: list[dict], *, himalaya=None, search=None, gmail=None) -> list[dict]:
    """MESSAGES with their headers only, plus `sent` (and `sent_at` when answered or maybe) and `candidates` on each.

    The Sent folder is read once per account (himalaya) or once through the connector Gmail backend (injectable
    via `gmail`, default google_backend.gmail_search). Nothing here raises for one bad mail: a failure becomes
    `sent: unreadable` or an empty candidate list for that mail."""
    folders: dict[str, list[dict] | None] = {}
    connector_loaded = False
    connector_rows: list[dict] | None = None
    out = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        row = headers_only(message)
        account = str(message.get("account") or "")
        if is_connector_account(account):
            if not connector_loaded:
                connector_rows = connector_sent_rows(gmail)
                connector_loaded = True
            rows = connector_rows
        else:
            if account not in folders:
                folders[account] = sent_rows(account, himalaya)
            rows = folders[account]
        try:
            row["sent"] = sent_status(message, rows)
            if row["sent"] in ("answered", "maybe"):
                row["sent_at"] = str((find_reply(message, rows)[1] or {}).get("date") or "")
        except Exception:
            row["sent"] = "unreadable"
        try:
            row["candidates"] = candidates(message, search)
        except Exception:
            row["candidates"] = []
        out.append(row)
    return out
