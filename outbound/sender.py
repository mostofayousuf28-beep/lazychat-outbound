"""Send due emails from Gmail (SMTP + app password), respecting the ramp, daily cap,
recipient office hours, and the kill switch."""
from __future__ import annotations

import os
import random
import smtplib
import time
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from zoneinfo import ZoneInfo

from .checks import check
from .compose import compose
from .config import env_flag
from .store import BaseStore, now_iso

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


# ---------------------------------------------------------------- limits & timing

def daily_cap(cfg: dict, today: date) -> int:
    s = cfg["sending"]
    start = s["start_date"]
    if isinstance(start, str):
        start = date.fromisoformat(start)
    if today < start:
        return 0
    week = (today - start).days // 7
    ramp = s["ramp"]
    return ramp[min(week, len(ramp) - 1)]


def sent_today(store: BaseStore, cfg: dict, now: datetime) -> int:
    tz = ZoneInfo(cfg["sender"]["timezone"])
    today = now.astimezone(tz).date()
    n = 0
    for row in store.logs():
        if row.get("event") != "sent":
            continue
        try:
            ts = datetime.fromisoformat(row["ts"])
        except (ValueError, KeyError):
            continue
        if ts.astimezone(tz).date() == today:
            n += 1
    return n


def lead_tz(lead: dict, cfg: dict) -> ZoneInfo:
    name = (lead.get("timezone") or "").strip() or cfg["markets"].get(lead.get("country", ""), {}).get(
        "timezone", "UTC")
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


def in_window(lead: dict, cfg: dict, now: datetime) -> bool:
    local = now.astimezone(lead_tz(lead, cfg))
    market = cfg["markets"].get(lead.get("country", ""), {})
    workdays = market.get("workdays", ["mon", "tue", "wed", "thu", "fri"])
    if DAYS[local.weekday()] not in workdays:
        return False
    start, end = cfg["sending"]["window"]
    hhmm = local.strftime("%H:%M")
    return start <= hhmm < end


def due_leads(leads: list[dict], cfg: dict, now: datetime) -> list[dict]:
    followups, fresh = [], []
    for l in leads:
        if l.get("country") not in cfg.get("active_markets", cfg["markets"]):
            continue
        if l["status"] == "ready" and l.get("step", "0") in ("0", ""):
            fresh.append(l)
        elif l["status"] == "in_sequence":
            try:
                due = datetime.fromisoformat(l["next_send_at"]) <= now
            except (ValueError, KeyError):
                due = False
            if due:
                followups.append(l)
    # follow-ups first: they are time-sensitive and keep threads alive
    return [l for l in followups + fresh if in_window(l, cfg, now)]


# ---------------------------------------------------------------- SMTP

class GmailSender:
    def __init__(self, address: str, app_password: str):
        self.address = address
        self.smtp = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60)
        self.smtp.login(address, app_password.replace(" ", ""))

    def send(self, msg: EmailMessage) -> None:
        self.smtp.send_message(msg)

    def close(self):
        try:
            self.smtp.quit()
        except Exception:
            pass


def build_message(lead: dict, email: dict, cfg: dict) -> EmailMessage:
    s = cfg["sender"]
    msg = EmailMessage()
    msg["From"] = formataddr((s["name"], s["email"]))
    msg["To"] = lead["email"]
    msg["Subject"] = email["subject"]
    msg["Message-ID"] = make_msgid(domain=s["email"].split("@", 1)[1])
    msg["List-Unsubscribe"] = f"<mailto:{s['email']}?subject=unsubscribe>"
    refs = (lead.get("message_ids") or "").split()
    if refs:
        msg["In-Reply-To"] = refs[-1]
        msg["References"] = " ".join(refs)
    msg.set_content(email["body"])
    return msg


# ---------------------------------------------------------------- main step

def run(store: BaseStore, cfg: dict, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    dry = env_flag("DRY_RUN", default=True)
    enabled = env_flag("SENDING_ENABLED", default=False)
    if not enabled and not dry:
        print("SENDING_ENABLED is not 'true' — kill switch is on, nothing sent.")
        return

    today = now.astimezone(ZoneInfo(cfg["sender"]["timezone"])).date()
    cap = daily_cap(cfg, today)
    already = sent_today(store, cfg, now)
    room = min(cap - already, cfg["sending"]["per_run_cap"])
    print(f"Daily cap {cap}, sent today {already}, this run may send {max(room, 0)}"
          f"{' (DRY RUN)' if dry else ''}")
    if room <= 0:
        return

    leads = store.leads()
    dnc = store.dnc()
    queue = due_leads(leads, cfg, now)
    print(f"{len(queue)} leads due and inside their office hours")
    if not queue:
        return

    sender = None
    if not dry and not (os.environ.get("GMAIL_ADDRESS") and os.environ.get("GMAIL_APP_PASSWORD")):
        print("GMAIL_ADDRESS / GMAIL_APP_PASSWORD not set — nothing sent")
        return
    if not dry:
        sender = GmailSender(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
    sent = 0
    try:
        for lead in queue:
            if sent >= room:
                break
            step = int(lead.get("step") or 0) + 1
            email = compose(lead, step, cfg)
            problems = check(lead, email, cfg, dnc)
            if problems:
                lead.update(status="blocked", notes="; ".join(problems)[:300], updated_at=now_iso())
                store.log("blocked", lead, "; ".join(problems))
                continue
            msg = build_message(lead, email, cfg)
            if dry:
                store.log("dry_run", lead, f"step {step}: {email['subject']}")
                print("-" * 60 + f"\nTo: {lead['email']}\nSubject: {email['subject']}\n\n{email['body']}\n")
                sent += 1
                continue
            try:
                sender.send(msg)
            except smtplib.SMTPException as e:
                store.log("send_error", lead, str(e))
                if isinstance(e, (smtplib.SMTPAuthenticationError, smtplib.SMTPSenderRefused)):
                    break  # account-level problem: stop the run
                continue
            followups = cfg["sending"]["followup_days"]
            refs = ((lead.get("message_ids") or "") + " " + msg["Message-ID"]).strip()
            lead.update(
                step=str(step),
                message_ids=refs,
                subject=lead.get("subject") or email["subject"],
                last_sent_at=now_iso(),
                status="in_sequence" if step < 3 else "done",
                next_send_at=(now + timedelta(days=followups[step - 1])).replace(microsecond=0).isoformat()
                if step < 3 else "",
                updated_at=now_iso(),
            )
            store.log("sent", lead, f"step {step}: {email['subject']}")
            sent += 1
            store.save_leads(leads)  # save after every send so a crash never causes a double send
            store.flush()
            if sent < room:
                lo, hi = cfg["sending"]["min_gap_seconds"]
                time.sleep(random.uniform(lo, hi))
    finally:
        if sender:
            sender.close()
        store.save_leads(leads)
