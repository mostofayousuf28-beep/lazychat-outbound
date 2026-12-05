"""Read Gmail (IMAP): stop sequences on any reply, honour opt-outs at once, record bounces,
and leave an AI-drafted answer in Gmail Drafts for Mostofa to edit and send himself."""
from __future__ import annotations

import email
import imaplib
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr

from .compose import compose
from .config import ROOT
from .llm import LLMUnavailable, generate
from .store import BaseStore, domain_of, now_iso

OPT_OUT = re.compile(
    r"^\s*(no|nope|stop|remove)\s*[.!]*\s*$"            # a bare "no" / "stop" on its own line
    r"|^\s*no,?\s*(thanks?|thank you)\b"                 # "no thanks", "No, thank you"
    r"|unsubscribe|remove me|not interested|take me off|stop (emailing|sending|contacting)"
    r"|do not (email|contact)|don't (email|contact)|opt.?out",
    re.I | re.M,
)
AUTO_SUBJECT = re.compile(r"out of (the )?office|automatic reply|auto.?reply|away from|on leave|vacation", re.I)
BOUNCE_FROM = re.compile(r"mailer-daemon|postmaster", re.I)


def body_text(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition")):
                return part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                html = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                return re.sub(r"<[^>]+>", " ", html)
        return ""
    payload = msg.get_payload(decode=True) or b""
    return payload.decode(msg.get_content_charset() or "utf-8", "replace")


def strip_quoted(text: str) -> str:
    """Keep only what they wrote, not our quoted email below it."""
    out = []
    for line in text.splitlines():
        if line.startswith(">"):
            continue
        if re.match(r"^\s*On .+wrote:\s*$", line) or re.match(r"^-{2,}\s*Original Message", line, re.I):
            break
        if re.match(r"^\s*(From|Sent|To|Subject):\s", line) and out:
            break
        out.append(line)
    return "\n".join(out).strip()


def classify(msg, text: str) -> str:
    sender = parseaddr(msg.get("From", ""))[1].lower()
    subject = msg.get("Subject", "")
    if BOUNCE_FROM.search(sender):
        return "bounce"
    auto = (msg.get("Auto-Submitted", "no").lower() != "no") or msg.get("X-Autoreply") or msg.get("X-Autorespond")
    if auto or AUTO_SUBJECT.search(subject):
        return "auto"
    first = "\n".join(text.splitlines()[:6])
    if OPT_OUT.search(first):
        return "opt_out"
    return "reply"


def bounced_addresses(msg, raw: str, known: set[str]) -> set[str]:
    hits = set()
    for h in msg.get_all("X-Failed-Recipients", []) or []:
        hits.update(a.strip().lower() for a in h.split(","))
    low = raw.lower()
    hits.update(e for e in known if e in low)
    return hits & known


def draft_reply(lead: dict, their_text: str, cfg: dict) -> str:
    prompt = (ROOT / "prompts" / "reply_draft.md").read_text(encoding="utf-8")
    step = max(int(lead.get("step") or 1), 1)
    ours = compose(lead, step, cfg)["main_body"]
    market = cfg["markets"].get(lead.get("country", ""), {})
    prompt = (prompt.replace("[[PRICE_LINE]]", market.get("price_line", "Plans start at $99 a month"))
              .replace("[[REPLY]]", their_text[:3000]).replace("[[OUR_EMAIL]]", ours))
    return generate(prompt, cfg, max_tokens=400)


def save_draft(imap, cfg: dict, original, text: str) -> None:
    s = cfg["sender"]
    d = EmailMessage()
    d["From"] = formataddr((s["name"], s["email"]))
    d["To"] = original.get("Reply-To") or original.get("From")
    subj = original.get("Subject", "")
    d["Subject"] = subj if subj.lower().startswith("re:") else f"Re: {subj}"
    if original.get("Message-ID"):
        d["In-Reply-To"] = original["Message-ID"]
        d["References"] = ((original.get("References") or "") + " " + original["Message-ID"]).strip()
    d["Message-ID"] = make_msgid(domain=s["email"].split("@", 1)[1])
    d.set_content(text)
    imap.append(s.get("drafts_folder", "[Gmail]/Drafts"), "\\Draft",
                imaplib.Time2Internaldate(time.time()), d.as_bytes())


def run(store: BaseStore, cfg: dict, days: int = 4) -> None:
    leads = store.leads()
    by_email = {l["email"].lower(): l for l in leads if l.get("email") and l["status"] in
                ("in_sequence", "done", "replied", "blocked", "ready")}
    by_domain = {}
    for l in by_email.values():
        d = domain_of(l["email"])
        if d not in ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com"):
            by_domain.setdefault(d, l)
    seen = {r["detail"] for r in store.logs() if r.get("event") in ("reply_seen",)}

    if not (os.environ.get("GMAIL_ADDRESS") and os.environ.get("GMAIL_APP_PASSWORD")):
        print("GMAIL_ADDRESS / GMAIL_APP_PASSWORD not set yet — skipping reply check")
        return
    imap = imaplib.IMAP4_SSL("imap.gmail.com")
    imap.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"].replace(" ", ""))
    try:
        imap.select("INBOX", readonly=True)
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
        _, data = imap.search(None, f'(SINCE "{since}")')
        ids = data[0].split()
        print(f"Checking {len(ids)} inbox messages from the last {days} days")
        changed = False
        for num in ids:
            _, msgdata = imap.fetch(num, "(BODY.PEEK[])")
            raw_bytes = msgdata[0][1]
            msg = email.message_from_bytes(raw_bytes)
            mid = msg.get("Message-ID", "").strip() or f"num-{num.decode()}"
            if mid in seen:
                continue
            sender = parseaddr(msg.get("From", ""))[1].lower()
            text = strip_quoted(body_text(msg))
            kind = classify(msg, text)

            if kind == "bounce":
                raw = raw_bytes.decode("utf-8", "replace")
                for addr in bounced_addresses(msg, raw, set(by_email)):
                    lead = by_email[addr]
                    lead.update(status="bounced", notes="address bounced", updated_at=now_iso())
                    store.add_dnc(addr, "bounced")
                    store.log("bounced", lead, "")
                    changed = True
                store.log("reply_seen", None, mid)
                continue

            lead = by_email.get(sender) or by_domain.get(domain_of(sender))
            if not lead:
                continue  # not one of our leads; leave it alone
            store.log("reply_seen", lead, mid)
            changed = True

            if kind == "auto":
                if lead["status"] == "in_sequence":
                    lead["next_send_at"] = (datetime.now(timezone.utc) + timedelta(days=4)).replace(
                        microsecond=0).isoformat()
                store.log("auto_reply", lead, msg.get("Subject", "")[:120])
            elif kind == "opt_out":
                lead.update(status="opted_out", notes="asked not to be emailed", updated_at=now_iso())
                store.add_dnc(lead["email"], "opted out")
                if domain_of(lead["email"]) not in ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com"):
                    store.add_dnc(domain_of(lead["email"]), "opted out")
                store.log("opted_out", lead, text[:200])
            else:
                lead.update(status="replied", notes=f"replied: {text[:150]}", updated_at=now_iso())
                store.log("replied", lead, text[:300])
                try:
                    draft = draft_reply(lead, text, cfg)
                    save_draft(imap, cfg, msg, draft)
                    store.log("draft_saved", lead, "")
                except (LLMUnavailable, imaplib.IMAP4.error) as e:
                    store.log("draft_failed", lead, str(e))
        if changed:
            store.save_leads(leads)
    finally:
        try:
            imap.logout()
        except Exception:
            pass
