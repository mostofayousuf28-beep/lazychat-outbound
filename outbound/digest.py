"""Daily summary email to Mostofa."""
from __future__ import annotations

import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr

from .config import env_flag
from .sender import GmailSender
from .store import BaseStore


def build(store: BaseStore, cfg: dict, now: datetime | None = None) -> tuple[str, str]:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=24)
    recent = []
    for r in store.logs():
        try:
            if datetime.fromisoformat(r["ts"]) >= since:
                recent.append(r)
        except (ValueError, KeyError):
            pass
    ev = Counter(r["event"] for r in recent)
    leads = store.leads()
    by_id = {l["id"]: l for l in leads}
    status = Counter(l["status"] for l in leads)

    def lines(event, fmt):
        out = []
        for r in recent:
            if r["event"] == event:
                l = by_id.get(r["lead_id"], {})
                out.append(fmt(l, r))
        return out or ["  (none)"]

    body = [f"Last 24 hours", "",
            f"Sent: {ev['sent']}   Replies: {ev['replied']}   Opt-outs: {ev['opted_out']}   "
            f"Bounces: {ev['bounced']}   Blocked by checks: {ev['blocked']}   Send errors: {ev['send_error']}", "",
            "REPLIES (a draft answer is waiting in Gmail Drafts):"]
    body += lines("replied", lambda l, r: f"  • {l.get('company')} <{r['email']}>: {r['detail'][:160]}")
    body += ["", "SENT:"]
    body += lines("sent", lambda l, r: f"  • {l.get('company')} ({l.get('country')}, {l.get('template')}) "
                                       f"<{r['email']}> {r['detail']}")
    body += ["", "BLOCKED (fix in the sheet, then set status back to ready):"]
    body += lines("blocked", lambda l, r: f"  • {l.get('company')} <{r['email']}>: {r['detail']}")
    body += ["", "PIPELINE:", "  " + ", ".join(f"{k}: {v}" for k, v in sorted(status.items()))]
    if not env_flag("SENDING_ENABLED"):
        body += ["", "Note: SENDING_ENABLED is off (kill switch) — nothing is being sent."]
    subject = f"LazyChat outbound — {ev['sent']} sent, {ev['replied']} replies"
    return subject, "\n".join(body)


def run(store: BaseStore, cfg: dict) -> None:
    subject, body = build(store, cfg)
    print(subject + "\n\n" + body)
    if env_flag("DRY_RUN", default=True) or not os.environ.get("GMAIL_APP_PASSWORD"):
        return
    s = cfg["sender"]
    msg = EmailMessage()
    msg["From"] = formataddr((f"{s['name']} (outbound bot)", s["email"]))
    msg["To"] = s["email"]
    msg["Subject"] = subject
    msg.set_content(body)
    g = GmailSender(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
    try:
        g.send(msg)
    finally:
        g.close()
