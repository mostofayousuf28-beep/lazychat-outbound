"""Import the leads that the daily research task commits to leads/leads.csv.

The research task (a Claude scheduled task, see leads/RESEARCH_TASK.md) finds businesses on the web,
checks their website, records only contact details it actually saw, writes a personal opening line,
and appends rows to leads/leads.csv in this repo. Every enrich run imports new rows into the sheet.
"""
from __future__ import annotations

import csv
from pathlib import Path

from .config import ROOT
from .store import BaseStore, blank_lead, domain_of

LEADS_CSV = ROOT / "leads" / "leads.csv"
EXCLUDE_TXT = ROOT / "leads" / "exclude.txt"

# Columns of leads/leads.csv, in order. The research task writes exactly these.
CSV_COLUMNS = [
    "added", "country", "city", "niche", "business", "website", "email", "email_seen_on",
    "contact_person", "instagram", "facebook", "whatsapp", "platform", "ad_proof",
    "template", "personal_line", "why_fit",
]
TEMPLATES = ("message_automation", "dashboard_crm", "services")

COUNTRY_CODES = {
    "bangladesh": "BD", "bd": "BD", "malaysia": "MY", "my": "MY", "qatar": "QA", "qa": "QA",
    "usa": "US", "us": "US", "united states": "US", "united states of america": "US",
    "uk": "GB", "united kingdom": "GB", "uae": "AE", "united arab emirates": "AE",
    "saudi arabia": "SA", "australia": "AU", "canada": "CA",
}
FREE_MAIL = ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "icloud.com", "aol.com",
             "ymail.com", "protonmail.com", "proton.me")
SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu"}


def country_code(value: str) -> str:
    v = (value or "").strip().lower()
    return COUNTRY_CODES.get(v) or COUNTRY_CODES.get(v.split("/")[0].strip()) or v.upper()[:2]


def stem(domain: str) -> str:
    """Brand part of a domain: shop.brand.co.uk -> brand, brand.com.bd -> brand."""
    parts = [p for p in domain.lower().split(".") if p]
    parts = parts[:-2] if len(parts) >= 3 and parts[-2] in SECOND_LEVEL else parts[:-1]
    return parts[-1] if parts else ""


def same_brand(email_domain: str, site_domain: str) -> bool:
    a, b = stem(email_domain), stem(site_domain)
    if not a or not b:
        return False
    return a == b or (len(a) >= 5 and a in b) or (len(b) >= 5 and b in a)


def excluded() -> set[str]:
    """Existing LazyChat merchants and anyone else we must never cold-email (one domain/email per line)."""
    if not EXCLUDE_TXT.exists():
        return set()
    out = set()
    for line in EXCLUDE_TXT.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip().lower()
        if line:
            out.add(domain_of(line) if "@" not in line else line)
    return out


def row_to_lead(row: dict) -> dict | None:
    f = {k: (row.get(k) or "").strip() for k in CSV_COLUMNS}
    email = f["email"].lower().replace("%20", "").strip(" ;,")
    website = f["website"]
    if not (email or website):
        return None
    if email and website:
        e_dom, s_dom = email.split("@", 1)[-1], domain_of(website)
        if e_dom not in FREE_MAIL and not same_brand(e_dom, s_dom):
            email = ""  # someone else's address (agency, app vendor): enrich looks on the site again
    template = f["template"] if f["template"] in TEMPLATES else ""
    why = "; ".join(filter(None, [f["why_fit"], f"platform: {f['platform']}" if f["platform"] else "",
                                  f"ads: {f['ad_proof']}" if f["ad_proof"] else ""]))
    lead = blank_lead(
        company=f["business"], website=website, email=email, country=country_code(f["country"]),
        city=f["city"], category=f["niche"], source="daily research", personal_line=f["personal_line"],
        template=template, contact_person=f["contact_person"], instagram=f["instagram"],
        facebook=f["facebook"], whatsapp=f["whatsapp"], why_fit=why[:400],
    )
    # contact person: keep a first name only when the research found one
    person = f["contact_person"].split("(")[0].strip()
    if person and person.split()[0].isalpha():
        lead["first_name"] = person.split()[0].capitalize()
    return lead


def read_csv(path: Path = LEADS_CSV) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def import_research(store: BaseStore, cfg: dict, path: Path = LEADS_CSV) -> int:
    rows = read_csv(path)
    block = excluded() | store.dnc()
    leads = []
    for row in rows:
        lead = row_to_lead(row)
        if not lead:
            continue
        if domain_of(lead["website"]) in block or lead["email"] in block or domain_of(lead["email"]) in block:
            lead.update(status="skipped", notes="existing LazyChat merchant or do-not-contact")
        leads.append(lead)
    added = store.add_leads(leads)
    store.log("imported", None, f"{len(rows)} research rows, {added} new")
    print(f"Research file: {len(rows)} rows, {added} new leads added to the sheet")
    return added
