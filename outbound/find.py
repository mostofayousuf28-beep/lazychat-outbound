"""Daily lead finder: Gemini (free tier) + Google Search grounding, then a real website check.

Replaces the Claude scheduled research task. Every day it adds up to 15 NEW businesses to
leads/leads.csv (5 Bangladesh, 5 USA, 3 Malaysia, 2 Qatar; about 10 product sellers + 5 service
businesses) and writes leads/daily/<date>.md.

Gemini only *suggests* businesses. A lead is kept only when:
  - its own website loads,
  - a public email is found ON that website (home page or a contact/about page) by our own code,
    and that page URL is stored in email_seen_on,
  - it is not already in leads.csv, not in exclude.txt, and has no LazyChat widget.
Template and opening line are left to the enrich step, which re-reads the site.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import random
import re
import time
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

from .config import ROOT
from .enrich import (CONTACT_HINTS, detect_signals, extract_emails, fetch, normalize_url, page_summary,
                     pick_email)
from .research import CSV_COLUMNS, EXCLUDE_TXT, LEADS_CSV, excluded, name_blocked, norm_name, read_csv
from .store import domain_of

DAILY_DIR = ROOT / "leads" / "daily"

PRODUCT_NICHES = ["Fashion & clothing", "Beauty & skincare", "Food & grocery", "Gadgets & electronics",
                  "Home & furniture", "Jewelry & accessories"]
SERVICE_NICHES = ["Real estate", "Travel & tours", "Education & courses"]

# country -> (cities to rotate, how many product leads, how many service leads)
PLAN = {
    "Bangladesh": (["Dhaka", "Chattogram", "Sylhet", "Dhaka", "Narayanganj"], 3, 2),
    "USA": (["Houston", "Miami", "Atlanta", "Dallas", "Los Angeles", "New York", "Chicago", "Phoenix"], 4, 1),
    "Malaysia": (["Kuala Lumpur", "Petaling Jaya", "Johor Bahru", "Shah Alam", "Penang"], 2, 1),
    "Qatar": (["Doha", "Doha", "Al Wakrah"], 1, 1),
}

# sites that are never a business's own website
NOT_OWN_SITE = ("facebook.com", "instagram.com", "tiktok.com", "daraz.", "amazon.", "etsy.com", "ebay.",
                "linktr.ee", "wa.me", "whatsapp.com", "google.com", "youtube.com", "shopee.", "lazada.",
                "yelp.com", "linkedin.com", "x.com", "twitter.com", "pinterest.", "talabat.", "foodpanda.",
                "bikroy.", "wikipedia.", "tripadvisor.", "reddit.", "quora.", "medium.com", "glassdoor.")

SEARCH_PROMPT = """Use Google Search to find {n} real, currently active, small or mid-size {kind} in {place}
in the niche "{niche}".

They should be good customers for LazyChat, an AI sales agent that answers Facebook Messenger, Instagram DM
and WhatsApp messages, takes orders in chat and books appointments. So prefer businesses that:
{fit}

Rules:
- Each business must have its OWN website domain (not a Facebook/Instagram page, not a marketplace like
  Daraz, Amazon, Shopee, Etsy). Give the real homepage URL you saw in the search results.
- Skip big corporations, household names, chains with many countries, marketplaces, and agencies that sell to
  other businesses.
- Do NOT include any of these (already contacted): {skip}
- Only include facts you saw in search results. Never invent a URL.

Answer with ONLY a JSON array, no other text, like:
[{{"business": "...", "website": "https://...", "city": "...", "instagram": "", "facebook": "",
   "why_fit": "one sentence on what you saw (e.g. takes orders on WhatsApp, runs Meta ads, active in 2026)"}}]"""

FIT_PRODUCT = ("  - sell online through their own store (Shopify, WooCommerce or custom) and/or take orders on\n"
               "    WhatsApp, Messenger or Instagram ('inbox for price', 'order on WhatsApp');\n"
               "  - are visibly active now (recent posts, current collections, ads).")
FIT_SERVICE = ("  - get customer enquiries on WhatsApp, Messenger or a website form (agencies, brokerages,\n"
               "    tour operators, umrah/hajj agencies, coaching centres, course platforms, language schools);\n"
               "  - are visibly active now.")


QUERY_PROMPT = """Write 4 different web search queries (English, plus Bangla or Malay where it helps) that would
find small or mid-size {kind} in {place} in the niche "{niche}" that sell or take enquiries through WhatsApp,
Messenger or their own website. Vary the wording; include words like "order on WhatsApp", "shop online",
"contact us", the city name. Answer with ONLY a JSON array of strings."""

PICK_PROMPT = """Below are real web search results. Pick up to 8 DIFFERENT small or mid-size {kind} in {place}
in the niche "{niche}" that have their OWN website in these results.

Prefer businesses that:
{fit}
Skip: big corporations and household names, nationwide chains, marketplaces and directories (Daraz, Amazon,
Shopee, Bikroy, Yelp, lists of "top 10"), news/blog articles, and agencies selling to other businesses.
Do NOT include any of these (already contacted): {skip}
Use ONLY businesses and URLs that appear in the results below. Never invent a URL.

Results:
{results}

Answer with ONLY a JSON array, no other text, like:
[{{"business": "...", "website": "https://their-own-domain/", "city": "...", "instagram": "", "facebook": "",
   "why_fit": "one sentence from what the result says"}}]"""


_tavily_calls = 0
TAVILY_CAP = 40  # per run; 1,000 free credits a month ~ 32 a day


def web_search(query: str, session: requests.Session, n: int = 10) -> list[dict]:
    """Real web results: Tavily (free 1,000 searches/month, TAVILY_API_KEY) or, without a key,
    DuckDuckGo's HTML page (often blocked on GitHub runners). Returns [{title, url, snippet}]."""
    global _tavily_calls
    key = os.environ.get("TAVILY_API_KEY", "").strip()
    if key:
        if _tavily_calls >= TAVILY_CAP:
            return []
        _tavily_calls += 1
        try:
            r = session.post("https://api.tavily.com/search", timeout=30,
                             headers={"Authorization": f"Bearer {key}"},
                             json={"query": query, "max_results": n, "search_depth": "basic"})
            if r.status_code == 200:
                return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("content", "")}
                        for x in r.json().get("results", [])]
            print(f"  ! Tavily {r.status_code}: {r.text[:150]}")
        except requests.RequestException as e:
            print(f"  ! Tavily: {e}")
        return []
    try:
        r = session.post("https://html.duckduckgo.com/html/", data={"q": query, "kl": ""},
                         headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}, timeout=20)
    except requests.RequestException:
        return []
    if r.status_code != 200:
        return []
    soup = BeautifulSoup(r.text, "html.parser")
    out = []
    for res in soup.select(".result"):
        a = res.select_one("a.result__a")
        if not a:
            continue
        href = a.get("href", "")
        m = re.search(r"uddg=([^&]+)", href)
        if m:
            href = requests.utils.unquote(m.group(1))
        if not href.startswith("http") or "duckduckgo.com" in href:
            continue
        snip = res.select_one(".result__snippet")
        out.append({"title": a.get_text(" ", strip=True), "url": href,
                    "snippet": snip.get_text(" ", strip=True) if snip else ""})
        if len(out) >= n:
            break
    return out


def today_dhaka() -> str:
    return dt.datetime.now(ZoneInfo("Asia/Dhaka")).date().isoformat()


# ---------------------------------------------------------------- Gemini with Google Search

SEARCH_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.5-flash"]


def _call(model: str, prompt: str, key: str, grounded: bool) -> requests.Response:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.9, "maxOutputTokens": 4000}}
    if grounded:
        body["tools"] = [{"google_search": {}}]
    return requests.post(url, json=body, headers={"x-goog-api-key": key}, timeout=120)


_working: list = []  # (model, grounded) that worked last time, tried first


def gemini_search(prompt: str, cfg: dict, plain: bool = False) -> str:
    """Grounded with Google Search when the free tier allows it; otherwise the model's own knowledge.
    Either way every suggested website is opened and checked by check_site(), so nothing unverified
    gets in."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set")
    models = cfg.get("llm", {}).get("search_models") or SEARCH_MODELS
    combos = ([(m, False) for m in models] if plain else
              _working + [(m, g) for g in (True, False) for m in models if (m, g) not in _working])
    errors = []
    for model, grounded in combos:
        for attempt in range(2):
            r = _call(model, prompt, key, grounded)
            if r.status_code == 200:
                if not plain and (model, grounded) not in _working:
                    _working.insert(0, (model, grounded))
                    print(f"  (using {model}, google search {'on' if grounded else 'off'})")
                try:
                    return "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
                except (KeyError, IndexError):
                    return ""
            if r.status_code in (500, 503) or (r.status_code == 429 and attempt == 0
                                                and "free" not in r.text.lower()):
                time.sleep(30)
                continue
            errors.append(f"{model}/{'search' if grounded else 'plain'} {r.status_code}: {r.text[:120]}")
            if (model, grounded) in _working:
                _working.remove((model, grounded))
            break
    raise RuntimeError(" | ".join(errors))


def parse_candidates(text: str) -> list[dict]:
    m = re.search(r"\[.*\]", text or "", re.S)
    if not m:
        return []
    raw = m.group(0)
    for attempt in (raw, re.sub(r",\s*([\]}])", r"\1", raw)):
        try:
            data = json.loads(attempt)
            return [d for d in data if isinstance(d, dict)]
        except json.JSONDecodeError:
            continue
    return []


# ---------------------------------------------------------------- website check

def check_site(website: str, session: requests.Session) -> dict | None:
    """Load the site, look for an email on the home page and up to 4 contact/about pages.
    Returns details, or None if the site is down, has no email, or already uses LazyChat."""
    site = normalize_url(website)
    if not site or any(x in site.lower() for x in NOT_OWN_SITE):
        return None
    r = fetch(site, session)
    if r is None or len(r.text) < 500:
        return None
    site = r.url
    pages = [(site, r.text)]
    soup = BeautifulSoup(r.text, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        href = urljoin(site, a["href"]).split("#")[0]
        if domain_of(href) == domain_of(site) and any(h in href.lower() for h in CONTACT_HINTS) \
                and href not in links:
            links.append(href)
    for guess in ("contact", "contact-us", "pages/contact", "about", "about-us"):
        g = urljoin(site.rstrip("/") + "/", guess)
        if g not in links:
            links.append(g)
    all_html = r.text.lower()
    if "lazychat" in all_html:
        return None
    email, seen_on = "", ""
    for url, html in pages:
        email = pick_email(extract_emails(html), domain_of(site))
        if email:
            seen_on = url
            break
    tried = 0
    for href in links:
        if email or tried >= 4:
            break
        tried += 1
        r2 = fetch(href, session)
        if r2 is None:
            continue
        pages.append((r2.url, r2.text))
        all_html += r2.text.lower()
        email = pick_email(extract_emails(r2.text), domain_of(site))
        if email:
            seen_on = r2.url
    if not email or "lazychat" in all_html:
        return None
    sig = detect_signals("\n".join(h for _, h in pages))
    socials = {"instagram": "", "facebook": "", "whatsapp": ""}
    for a in BeautifulSoup("\n".join(h for _, h in pages[:2]), "html.parser").find_all("a", href=True):
        h = a["href"]
        if "instagram.com/" in h and not socials["instagram"]:
            socials["instagram"] = h.split("?")[0]
        elif "facebook.com/" in h and not socials["facebook"] and "sharer" not in h:
            socials["facebook"] = h.split("?")[0]
        elif ("wa.me/" in h or "api.whatsapp.com" in h) and not socials["whatsapp"]:
            socials["whatsapp"] = h
    return {"website": site, "email": email, "email_seen_on": seen_on, "platform": sig.get("platform", ""),
            "signals": sig, "summary": page_summary(pages[0][1], 600), **socials}


# ---------------------------------------------------------------- main

def known_sets(rows: list[dict]) -> tuple[set[str], set[str], set[str]]:
    domains = {domain_of(r["website"]) for r in rows if r.get("website")}
    emails = {r["email"].lower() for r in rows if r.get("email")}
    names = {norm_name(r["business"]) for r in rows if r.get("business")}
    return domains, emails, names


def build_slots(day: dt.date) -> list[tuple[str, str, str, str]]:
    """(country, city, niche, kind) for today; rotates niches and cities by date."""
    rnd = random.Random(day.toordinal())
    slots = []
    for country, (cities, n_prod, n_serv) in PLAN.items():
        prods = PRODUCT_NICHES[:]
        servs = SERVICE_NICHES[:]
        rnd.shuffle(prods)
        rnd.shuffle(servs)
        for i in range(n_prod):
            slots.append((country, rnd.choice(cities), prods[i % len(prods)], "product"))
        for i in range(n_serv):
            slots.append((country, rnd.choice(cities), servs[i % len(servs)], "service"))
    return slots


def run(cfg: dict, target: int | None = None) -> list[dict]:
    if not os.environ.get("TAVILY_API_KEY") and os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        # without real search results Gemini mostly suggests big, well-known brands: don't auto-add those
        print("TAVILY_API_KEY is not set, so the scheduled run is skipped (run it by hand to test).")
        return []
    day = dt.date.fromisoformat(today_dhaka())
    rows = read_csv(LEADS_CSV)
    domains, emails, names = known_sets(rows)
    ex_addrs, ex_names = excluded()
    session = requests.Session()
    slots = build_slots(day)
    if target:
        slots = slots[:target]
    recent = [r["business"] for r in rows[-120:]]
    new_rows: list[dict] = []
    misses: list[str] = []

    for country, city, niche, kind in slots:
        got = None
        for attempt in range(2 if os.environ.get("TAVILY_API_KEY") else 3):  # searches per slot
            place = f"{city}, {country}" if attempt < 2 else country
            skip = ", ".join(recent[-60:] + [r["business"] for r in new_rows]) or "none"
            kind_txt = "product brands / online shops" if kind == "product" else "service businesses"
            fit = FIT_PRODUCT if kind == "product" else FIT_SERVICE
            cands = []
            try:
                queries = [q for q in json.loads(re.search(r"\[.*\]", gemini_search(
                    QUERY_PROMPT.format(kind=kind_txt, place=place, niche=niche), cfg, plain=True), re.S).group(0))
                           if isinstance(q, str)][:2 if os.environ.get("TAVILY_API_KEY") else 4]
            except (RuntimeError, AttributeError, json.JSONDecodeError):
                queries = [f"{niche} online shop {place} whatsapp order" if kind == "product"
                           else f"{niche} agency {place} contact"]
            results = []
            for q in queries:
                results += web_search(q, session)
                time.sleep(2)
            results = [x for x in results if not any(b in x["url"].lower() for b in NOT_OWN_SITE)]
            if results:
                listing = "\n".join(f"- {x['title']} | {x['url']} | {x['snippet'][:200]}" for x in results[:30])
                try:
                    cands = parse_candidates(gemini_search(PICK_PROMPT.format(
                        kind=kind_txt, place=place, niche=niche, fit=fit, skip=skip, results=listing), cfg, plain=True))
                except RuntimeError as e:
                    print(f"  ! {e}")
            else:
                print("  (web search gave nothing; asking Gemini directly)")
                try:
                    cands = parse_candidates(gemini_search(SEARCH_PROMPT.format(
                        n=8, kind=kind_txt, place=place, niche=niche, fit=fit, skip=skip), cfg))
                except RuntimeError as e:
                    print(f"  ! {e}")
            print(f"[{country} / {niche} / {place}] {len(cands)} candidates")
            for c in cands:
                biz, site = (c.get("business") or "").strip(), (c.get("website") or "").strip()
                if not biz or not site:
                    continue
                dom = domain_of(normalize_url(site))
                if (dom in domains or dom in ex_addrs or norm_name(biz) in names
                        or name_blocked(biz, ex_names) or name_blocked(dom.split(".")[0], ex_names)):
                    continue
                info = check_site(site, session)
                if not info:
                    print(f"   - {biz}: skipped (site down / no email on site / already LazyChat)")
                    continue
                e = info["email"]
                dom = domain_of(info["website"])
                if e in emails or e in ex_addrs or dom in domains or dom in ex_addrs:
                    continue
                got = {
                    "added": day.isoformat(), "country": country, "city": c.get("city") or city,
                    "niche": niche, "business": biz, "website": info["website"], "email": e,
                    "email_seen_on": info["email_seen_on"], "contact_person": "",
                    "instagram": info["instagram"] or (c.get("instagram") or ""),
                    "facebook": info["facebook"] or (c.get("facebook") or ""),
                    "whatsapp": info["whatsapp"], "platform": info["platform"], "ad_proof": "",
                    "template": "services" if kind == "service" else "",
                    "personal_line": "",  # the enrich step writes it from the website
                    "why_fit": (c.get("why_fit") or "").strip()[:300],
                }
                print(f"   + {biz} <{e}> (seen on {info['email_seen_on']})")
                domains.add(dom)
                emails.add(e)
                names.add(norm_name(biz))
                break
            if got:
                break
            time.sleep(5)
        if got:
            new_rows.append(got)
        else:
            misses.append(f"{country} / {niche}")
        time.sleep(4)  # stay well inside the free-tier rate limit

    if new_rows:
        with open(LEADS_CSV, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
            for r in new_rows:
                w.writerow(r)
        write_daily(day.isoformat(), new_rows, misses)
    print(f"Added {len(new_rows)} leads; missed {len(misses)} slots: {misses}")
    return new_rows


def write_daily(date: str, rows: list[dict], misses: list[str]) -> None:
    DAILY_DIR.mkdir(parents=True, exist_ok=True)
    out = [f"# LazyChat leads — {date}", "",
           f"{len(rows)} new leads found by the Gemini lead finder (GitHub Actions). "
           "Every email below was found on the business's own website by the script itself.", ""]
    if misses:
        out += [f"Slots with no qualifying lead today: {', '.join(misses)}", ""]
    for r in rows:
        out += [f"## {r['business']}", "",
                f"- **Country / city:** {r['country']} / {r['city']}",
                f"- **Niche:** {r['niche']}",
                f"- **Website:** {r['website']}  (platform: {r['platform'] or 'unknown'})",
                f"- **Email:** {r['email']} — seen on {r['email_seen_on']}",
                f"- **Socials:** {' · '.join(x for x in (r['instagram'], r['facebook'], r['whatsapp']) if x) or '—'}",
                f"- **Why fit:** {r['why_fit'] or '—'}", ""]
    path = DAILY_DIR / f"{date}.md"
    if path.exists():  # a second run on the same day adds to the file
        out = ["", f"## More leads added later on {date}", ""] + out[4:]
        path.write_text(path.read_text(encoding="utf-8") + "\n".join(out), encoding="utf-8")
    else:
        path.write_text("\n".join(out), encoding="utf-8")
