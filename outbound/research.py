"""Import the leads that the daily research task commits to leads/leads.csv.

The research task (a Claude scheduled task, see leads/RESEARCH_TASK.md) finds businesses on the web,
checks their website, records only contact details it actually saw, writes a personal opening line,
and appends rows to leads/leads.csv in this repo. Every enrich run imports new rows into the sheet.
"""
from __future__ import annotations

import csv
import re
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


NAME_NOISE = {"ltd", "limited", "inc", "llc", "co", "company", "bd", "bangladesh", "official", "the",
              "shop", "store", "online", "sdn", "bhd", "www", "com"}


def norm_name(name: str) -> str:
    """'Dazzline Ltd.' -> 'dazzline', 'The Veyla Fragrance' -> 'veylafragrance'."""
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return "".join(w for w in words if w not in NAME_NOISE)


def excluded() -> tuple[set[str], set[str]]:
    """Existing LazyChat merchants and anyone we must never cold-email.
    Each line of leads/exclude.txt can be a website domain, an email, or just the business name.
    Returns (domains_and_emails, normalized_names)."""
    if not EXCLUDE_TXT.exists():
        return set(), set()
    addrs, names = set(), set()
    for line in EXCLUDE_TXT.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if "@" in line:
            addrs.add(line.lower())
        elif "." in line and " " not in line:
            addrs.add(domain_of(line))
        else:
            n = norm_name(line)
            if len(n) >= 3:
                names.add(n)
    return addrs, names


def name_blocked(company: str, names: set[str]) -> bool:
    n = norm_name(company)
    if not n:
        return False
    # exact match always; "contains" only for longer names, so "Express" or "Fiora" don't block others
    return any(n == x or (len(x) >= 8 and (x in n or n in x)) for x in names)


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
    addrs, names = excluded()
    block = addrs | store.dnc()
    leads = []
    for row in rows:
        lead = row_to_lead(row)
        if not lead:
            continue
        site_dom = domain_of(lead["website"]) if lead["website"] else ""
        if (site_dom and site_dom in block) or (lead["email"] and (lead["email"] in block
                or domain_of(lead["email"]) in block)) or name_blocked(lead["company"], names) \
                or (site_dom and name_blocked(site_dom.split(".")[0], names)):
            lead.update(status="skipped", notes="existing LazyChat merchant or do-not-contact")
        leads.append(lead)
    added = store.add_leads(leads)
    store.log("imported", None, f"{len(rows)} research rows, {added} new")
    print(f"Research file: {len(rows)} rows, {added} new leads added to the sheet")
    return added
