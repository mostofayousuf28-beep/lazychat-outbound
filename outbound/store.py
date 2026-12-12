"""Where leads, the do-not-contact list and the event log live.

SheetStore  -> a Google Sheet with tabs Leads / DNC / Log (production, via GitHub Actions)
CsvStore    -> three CSV files in a folder (local testing and dry runs)
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

LEAD_COLUMNS = [
    "id", "company", "website", "email", "first_name", "country", "city", "category", "source",
    "status", "template", "signals", "personal_line", "step", "subject", "message_ids",
    "last_sent_at", "next_send_at", "timezone",
    "contact_person", "instagram", "facebook", "whatsapp", "why_fit",
    "notes", "updated_at",
]
DNC_COLUMNS = ["value", "reason", "added_at"]
LOG_COLUMNS = ["ts", "lead_id", "email", "event", "detail"]

# Lead status values
#   new         imported or discovered, not checked yet
#   ready       has an email and a template; waiting for step 1
#   in_sequence step 1 (and maybe 2) sent; waiting for the next step
#   done        all 3 steps sent, no reply
#   replied     they wrote back (sequence stops; a draft reply waits in Gmail)
#   opted_out   they said no / unsubscribe
#   bounced     address does not exist
#   no_email    no public email found on their website
#   skipped     no signal that fits a template, or on the DNC list
#   blocked     the pre-send check stopped the email (see notes); fix and set back to ready
#   error       website could not be read
#   later       country is not in active_markets yet (set back to new when you switch it on)


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def domain_of(url_or_email: str) -> str:
    s = (url_or_email or "").strip().lower()
    if "@" in s and "/" not in s:
        return s.split("@", 1)[1]
    if not s.startswith("http"):
        s = "http://" + s
    host = urlparse(s).hostname or ""
    return host[4:] if host.startswith("www.") else host


def make_id(company: str, website: str, email: str) -> str:
    key = domain_of(website) or domain_of(email) or (company or "").strip().lower()
    return hashlib.sha1(key.encode()).hexdigest()[:10]


def blank_lead(**fields) -> dict:
    lead = {c: "" for c in LEAD_COLUMNS}
    lead.update({k: ("" if v is None else str(v)) for k, v in fields.items() if k in LEAD_COLUMNS})
    if not lead["id"]:
        lead["id"] = make_id(lead["company"], lead["website"], lead["email"])
    lead["status"] = lead["status"] or "new"
    lead["step"] = lead["step"] or "0"
    lead["updated_at"] = now_iso()
    return lead


class BaseStore:
    def __init__(self):
        self._log_buffer: list[list[str]] = []

    # --- leads ---
    def leads(self) -> list[dict]:
        raise NotImplementedError

    def save_leads(self, leads: list[dict]) -> None:
        raise NotImplementedError

    def add_leads(self, new: list[dict]) -> int:
        """Append leads we don't already have (same id, domain or email). Returns how many were added."""
        leads = self.leads()
        seen = set()
        for l in leads:
            seen.update(filter(None, [l["id"], domain_of(l["website"]), l["email"].lower()]))
        added = 0
        for l in new:
            keys = list(filter(None, [l["id"], domain_of(l["website"]), l["email"].lower()]))
            if any(k in seen for k in keys):
                continue
            seen.update(keys)
            leads.append(l)
            added += 1
        if added:
            self.save_leads(leads)
        return added

    # --- do-not-contact ---
    def dnc_rows(self) -> list[dict]:
        raise NotImplementedError

    def dnc(self) -> set[str]:
        from .research import excluded  # leads/exclude.txt is never contacted either
        return {r["value"].strip().lower() for r in self.dnc_rows() if r.get("value")} | excluded()[0]

    def add_dnc(self, value: str, reason: str) -> None:
        raise NotImplementedError

    # --- log ---
    def log(self, event: str, lead: dict | None = None, detail: str = "") -> None:
        self._log_buffer.append([now_iso(), (lead or {}).get("id", ""), (lead or {}).get("email", ""),
                                 event, detail[:500]])
        print(f"[{event}] {(lead or {}).get('company', '')} {(lead or {}).get('email', '')} {detail}".strip())

    def logs(self) -> list[dict]:
        raise NotImplementedError

    def flush(self) -> None:
        raise NotImplementedError


class CsvStore(BaseStore):
    def __init__(self, folder: str | Path):
        super().__init__()
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        for name, cols in (("leads", LEAD_COLUMNS), ("dnc", DNC_COLUMNS), ("log", LOG_COLUMNS)):
            p = self.folder / f"{name}.csv"
            if not p.exists():
                with open(p, "w", newline="", encoding="utf-8") as f:
                    csv.writer(f).writerow(cols)

    def _read(self, name: str) -> list[dict]:
        with open(self.folder / f"{name}.csv", newline="", encoding="utf-8") as f:
            return [dict(r) for r in csv.DictReader(f)]

    def leads(self):
        return [{c: r.get(c) or "" for c in LEAD_COLUMNS} for r in self._read("leads")]

    def save_leads(self, leads):
        with open(self.folder / "leads.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=LEAD_COLUMNS, extrasaction="ignore")
            w.writeheader()
            w.writerows(leads)

    def dnc_rows(self):
        return self._read("dnc")

    def add_dnc(self, value, reason):
        if value.strip().lower() in self.dnc():
            return
        with open(self.folder / "dnc.csv", "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([value.strip().lower(), reason, now_iso()])

    def logs(self):
        return self._read("log") + [dict(zip(LOG_COLUMNS, r)) for r in self._log_buffer]

    def flush(self):
        if not self._log_buffer:
            return
        with open(self.folder / "log.csv", "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(self._log_buffer)
        self._log_buffer = []


class SheetStore(BaseStore):
    def __init__(self, sheet_id: str, service_account_json: str):
        super().__init__()
        import gspread
        from google.oauth2.service_account import Credentials

        creds = Credentials.from_service_account_info(
            json.loads(service_account_json),
            scopes=["https://www.googleapis.com/auth/spreadsheets"],
        )
        self.gc = gspread.authorize(creds)
        self.book = self.gc.open_by_key(sheet_id)
        self.ws = {
            "Leads": self._tab("Leads", LEAD_COLUMNS),
            "DNC": self._tab("DNC", DNC_COLUMNS),
            "Log": self._tab("Log", LOG_COLUMNS),
        }

    def _tab(self, title, cols):
        import gspread
        try:
            ws = self.book.worksheet(title)
        except gspread.WorksheetNotFound:
            ws = self.book.add_worksheet(title=title, rows=1000, cols=len(cols))
            ws.update(range_name="A1", values=[cols])
            ws.freeze(rows=1)
        return ws

    def _records(self, title, cols):
        values = self.ws[title].get_all_values()
        if not values:
            return []
        header = values[0]
        out = []
        for row in values[1:]:
            rec = dict(zip(header, row + [""] * (len(header) - len(row))))
            out.append({c: rec.get(c, "") for c in cols})
        return out

    def leads(self):
        return self._records("Leads", LEAD_COLUMNS)

    def save_leads(self, leads):
        values = [LEAD_COLUMNS] + [[l.get(c, "") for c in LEAD_COLUMNS] for l in leads]
        ws = self.ws["Leads"]
        if ws.row_count < len(values):
            ws.resize(rows=len(values) + 200)
        ws.update(range_name="A1", values=values)

    def dnc_rows(self):
        return self._records("DNC", DNC_COLUMNS)

    def add_dnc(self, value, reason):
        if value.strip().lower() in self.dnc():
            return
        self.ws["DNC"].append_row([value.strip().lower(), reason, now_iso()])

    def logs(self):
        return self._records("Log", LOG_COLUMNS) + [dict(zip(LOG_COLUMNS, r)) for r in self._log_buffer]

    def flush(self):
        if self._log_buffer:
            self.ws["Log"].append_rows(self._log_buffer)
            self._log_buffer = []


def open_store() -> BaseStore:
    """SheetStore when SHEET_ID + GOOGLE_SERVICE_ACCOUNT_JSON are set, else CsvStore in ./data."""
    sheet_id = os.environ.get("SHEET_ID", "").strip()
    sa = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if sheet_id and sa:
        return SheetStore(sheet_id, sa)
    return CsvStore(os.environ.get("OUTBOUND_DATA_DIR", "data"))
