"""Read each lead's website (plain HTTP, no AI): find a public email, detect buying signals,
pick a template, then ask the AI for one personal opening line."""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .config import ROOT
from .llm import LLMUnavailable, generate
from .store import BaseStore, domain_of, now_iso

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")
TIMEOUT = 12

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
JUNK_EMAIL_PARTS = ("example.", "sentry", "wixpress", "domain.com", "email.com", "yourname", "yourdomain",
                    "noreply", "no-reply", "donotreply", "@2x", "godaddy", "u003e")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js")
ROLE_ORDER = ["hello", "hi", "info", "contact", "sales", "enquiries", "enquiry", "inquiries", "inquiry",
              "office", "admin", "booking", "bookings", "support", "help", "team", "marketing", "orders"]
ROLE_WORDS = set(ROLE_ORDER) | {"mail", "webmaster", "hr", "jobs", "careers", "billing", "accounts", "service",
                                "customerservice", "care", "shop", "store"}
FREE_MAIL = ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "icloud.com")
CONTACT_HINTS = ("contact", "about", "get-in-touch", "reach-us", "support", "যোগাযোগ")


# ---------------------------------------------------------------- fetching

def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def fetch(url: str, session: requests.Session | None = None) -> requests.Response | None:
    s = session or requests
    try:
        r = s.get(url, headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=TIMEOUT,
                  allow_redirects=True)
        return r if r.status_code < 400 else None
    except requests.RequestException:
        return None


# ---------------------------------------------------------------- emails

def decode_cfemail(hexstr: str) -> str:
    """Cloudflare 'email protection' hides addresses as hex; this reverses it."""
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


def extract_emails(html: str) -> set[str]:
    found: set[str] = set()
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.select("a[href^=mailto]"):
        addr = a["href"][7:].split("?")[0].strip()
        found.add(addr)
    for el in soup.select("[data-cfemail]"):
        found.add(decode_cfemail(el["data-cfemail"]))
    for m in re.finditer(r"/cdn-cgi/l/email-protection#([0-9a-fA-F]+)", html):
        found.add(decode_cfemail(m.group(1)))
    text = soup.get_text(" ")
    text = text.replace("[at]", "@").replace("(at)", "@").replace(" [dot] ", ".").replace("(dot)", ".")
    found.update(EMAIL_RE.findall(text))
    clean = set()
    for e in found:
        e = e.strip().strip(".").lower()
        if not EMAIL_RE.fullmatch(e):
            continue
        if e.endswith(IMAGE_EXT) or any(j in e for j in JUNK_EMAIL_PARTS):
            continue
        clean.add(e)
    return clean


def pick_email(emails: set[str], site_domain: str) -> str:
    """Prefer an address on the company's own domain; a person's address over a role inbox;
    among role inboxes prefer hello/info/contact/sales. Fall back to a free-mail address."""
    if not emails:
        return ""

    def score(e: str) -> tuple:
        local, dom = e.split("@", 1)
        own = dom == site_domain or dom.endswith("." + site_domain) or site_domain.endswith("." + dom)
        free = dom in FREE_MAIL
        is_role = local in ROLE_WORDS or any(local.startswith(r) for r in ROLE_WORDS)
        role_rank = ROLE_ORDER.index(local) if local in ROLE_ORDER else len(ROLE_ORDER)
        return (0 if own else (1 if free else 2), 1 if is_role else 0, role_rank, len(e))

    best = sorted(emails, key=score)[0]
    dom = best.split("@", 1)[1]
    own = dom == site_domain or dom.endswith("." + site_domain) or site_domain.endswith("." + dom)
    if not own and dom not in FREE_MAIL:
        return ""  # an address at some other company (their web agency etc.) — not theirs
    return best


def first_name_from_email(email: str) -> str:
    local = email.split("@", 1)[0]
    part = re.split(r"[._\-+]", local)[0]
    if part in ROLE_WORDS or not part.isalpha() or not 3 <= len(part) <= 12:
        return ""
    if email.split("@", 1)[1] in FREE_MAIL:
        return ""  # shopname123@gmail.com is rarely a first name
    return part.capitalize()


# ---------------------------------------------------------------- signals

CHAT_WIDGETS = ("tawk.to", "intercom", "crisp.chat", "tidio", "livechatinc", "zendesk", "freshchat",
                "manychat", "getbutton.io", "elfsight")


# markers that a site sells products itself, whatever it is built with
STORE_MARKERS = [
    r"add[ _-]?to[ _-]?cart", r"addtocart", r"buy[ _-]?now", r"href=[\"'][^\"']*/cart\b", r"/checkout\b",
    r"\"@type\"\s*:\s*\"product\"", r"og:type[\"']\s+content=[\"']product", r"data-product-id",
    r"product[-_](card|item|grid|price)", r"কার্টে যোগ", r"অর্ডার করুন", r"এখনই কিনুন", r"tambah ke troli",
]
PLATFORMS = {
    "shopify": ("cdn.shopify.com", "shopify.theme"),
    "woocommerce": ("woocommerce", "wc-ajax"),
    "magento": ("mage/cookies", "magento"),
    "bigcommerce": ("bigcommerce.com",),
    "wix_stores": ("wix-stores", "stores.wixstatic", "wixstores"),
    "squarespace": ("squarespace-commerce", "static1.squarespace.com"),
    "opencart": ("route=product", "catalog/view/theme"),
    "prestashop": ("prestashop",),
    "ecwid": ("ecwid",),
}


def detect_signals(html: str) -> dict:
    h = html.lower()
    platform = next((name for name, marks in PLATFORMS.items() if any(m in h for m in marks)), "")
    store_hits = sum(1 for pat in STORE_MARKERS if re.search(pat, h))
    return {
        "meta_pixel": ("connect.facebook.net" in h and "fbevents.js" in h) or "fbq('init'" in h
                      or 'fbq("init"' in h,
        "shopify": platform == "shopify",
        "woocommerce": platform == "woocommerce",
        "platform": platform or ("custom" if store_hits >= 2 else ""),
        # any site that sells products online: a known platform, or a custom-built shop
        # Squarespace also hosts plain brochure sites, so it needs at least one shop marker
        "online_store": (bool(platform) and platform != "squarespace") or store_hits >= 2
                        or (platform == "squarespace" and store_hits >= 1),
        "whatsapp": "wa.me/" in h or "api.whatsapp.com" in h or "whatsapp://" in h,
        "messenger": "m.me/" in h or "facebook.com/plugins/customerchat" in h or "fb-customerchat" in h,
        "instagram": "instagram.com/" in h,
        "chat_widget": any(w in h for w in CHAT_WIDGETS),
    }


PRODUCT_URL = re.compile(r"/(product|products|item|items|p|dp|shop/[^/]+)/[^/?#]+", re.I)
LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.I)


def count_from_sitemap(base: str, session=None, cap: int = 2000) -> int:
    """Works for custom sites too: count product URLs listed in the sitemap."""
    sitemaps = []
    robots = fetch(urljoin(base, "/robots.txt"), session)
    if robots:
        sitemaps += re.findall(r"(?im)^sitemap:\s*(\S+)", robots.text)
    sitemaps = sitemaps or [urljoin(base, "/sitemap.xml"), urljoin(base, "/sitemap_index.xml")]
    seen_maps, products = set(), set()
    queue = list(dict.fromkeys(sitemaps))
    while queue and len(seen_maps) < 8 and len(products) < cap:
        url = queue.pop(0)
        if url in seen_maps:
            continue
        seen_maps.add(url)
        r = fetch(url, session)
        if not r:
            continue
        locs = LOC.findall(r.text)
        if "<sitemapindex" in r.text.lower():
            children = sorted(locs, key=lambda u: 0 if "product" in u.lower() else 1)
            queue += [c for c in children if "product" in c.lower()] or children[:3]
            continue
        product_map = "product" in url.lower()
        for loc in locs:
            if product_map or PRODUCT_URL.search(loc):
                products.add(loc)
    return len(products)


def count_from_links(html: str, base: str) -> int:
    """Lower bound: distinct product links on the page itself."""
    soup = BeautifulSoup(html, "html.parser")
    links = {urljoin(base, a["href"]).split("?")[0] for a in soup.find_all("a", href=True)
             if PRODUCT_URL.search(a["href"])}
    return len(links)


def count_products(base: str, signals: dict, session=None, html: str = "") -> int:
    """Shopify /products.json, WooCommerce Store API, else the sitemap (any platform or custom)."""
    try:
        if signals.get("shopify"):
            total = 0
            for page in range(1, 5):  # up to 1,000 products is enough to call it "big"
                r = fetch(urljoin(base, f"/products.json?limit=250&page={page}"), session)
                if not r:
                    break
                n = len(r.json().get("products", []))
                total += n
                if n < 250:
                    break
            if total:
                return total
        if signals.get("woocommerce"):
            r = fetch(urljoin(base, "/wp-json/wc/store/v1/products?per_page=1"), session)
            if r and r.headers.get("X-WP-Total", "").isdigit():
                return int(r.headers["X-WP-Total"])
    except ValueError:
        pass
    if signals.get("online_store"):
        return max(count_from_sitemap(base, session), count_from_links(html, base))
    return 0


def page_summary(html: str, limit: int = 1500) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "svg"]):
        t.decompose()
    title = (soup.title.string or "").strip() if soup.title and soup.title.string else ""
    desc = ""
    m = soup.find("meta", attrs={"name": "description"}) or soup.find("meta", attrs={"property": "og:description"})
    if m and m.get("content"):
        desc = m["content"].strip()
    heads = " | ".join(h.get_text(" ", strip=True) for h in soup.find_all(["h1", "h2"])[:8])
    body = re.sub(r"\s+", " ", soup.get_text(" ")).strip()
    return f"Title: {title}\nDescription: {desc}\nHeadings: {heads}\nText: {body}"[:limit]


# ---------------------------------------------------------------- routing

def _has_kw(text: str, words: list[str]) -> bool:
    t = f" {text.lower()} "
    return any(re.search(r"(?<![a-z])" + re.escape(w.lower()) + r"(?![a-z])", t) for w in words)


def route(lead: dict, signals: dict, product_count: int, cfg: dict, page_text: str = "") -> str:
    """Return the template name, or '' when nothing fits.
    Shopify, WooCommerce, other platforms and custom-built shops are all treated as online stores."""
    r = cfg["routing"]
    category = lead.get("category", "")
    if _has_kw(category, r["service_keywords"]):
        return "services"
    store = signals.get("online_store") or signals.get("shopify") or signals.get("woocommerce")
    if store and product_count >= r.get("big_catalog_products", 200):
        return "dashboard_crm"
    if store or signals.get("meta_pixel") or signals.get("whatsapp") or signals.get("messenger"):
        return "message_automation"
    if _has_kw(category, r["ecommerce_keywords"]):
        return "message_automation"
    # nothing clear yet: let the website's own words decide
    if page_text:
        if _has_kw(page_text[:1000], r["service_keywords"]):
            return "services"
        if _has_kw(page_text[:1000], r["ecommerce_keywords"]):
            return "message_automation"
    return ""


# ---------------------------------------------------------------- personal line

PROMPT_FILE = ROOT / "prompts" / "personal_line.md"
GENERIC_LINES = {
    "message_automation": "I came across {company} while looking at brands that sell through chat and social media.",
    "dashboard_crm": "I came across {company} and had a look through your online store.",
    "services": "I came across {company} while looking at {category} businesses in {place}.",
}


def clean_line(text: str) -> str:
    line = text.strip().strip('"').strip("'").strip()
    line = line.splitlines()[0].strip() if line else ""
    bad = ("{", "}", "http", "www.", "as an ai", "i cannot", "personal line", "sentence:", "skip")
    if not line or any(b in line.lower() for b in bad) or len(line.split()) > 40 or len(line.split()) < 6:
        return ""
    if not line.endswith((".", "!", "?")):
        line += "."
    return line


def personal_line(lead: dict, template: str, signals: dict, summary: str, cfg: dict,
                  use_ai: bool = True) -> tuple[str, str]:
    """Returns (line, source) where source is 'ai' or 'generic'."""
    if use_ai and summary:
        prompt = PROMPT_FILE.read_text(encoding="utf-8")
        sig = ", ".join((f"{k}={v}" if isinstance(v, str) else k) for k, v in signals.items()
                        if v and k != "product_count") or "none"
        if signals.get("product_count"):
            sig += f", about {signals['product_count']} products"
        prompt = (prompt.replace("[[COMPANY]]", lead.get("company") or domain_of(lead.get("website", "")))
                  .replace("[[CATEGORY]]", lead.get("category") or "unknown")
                  .replace("[[PLACE]]", ", ".join(filter(None, [lead.get("city"), lead.get("country")])) or "unknown")
                  .replace("[[TEMPLATE]]", template)
                  .replace("[[SIGNALS]]", sig)
                  .replace("[[WEBSITE]]", summary))
        try:
            line = clean_line(generate(prompt, cfg, max_tokens=120))
            if line:
                return line, "ai"
        except LLMUnavailable as e:
            print(f"  ! AI unavailable, using generic line: {e}")
    place = lead.get("city") or {"BD": "Bangladesh", "MY": "Malaysia", "QA": "Qatar", "US": "the US"}.get(
        lead.get("country", ""), "your area")
    generic = GENERIC_LINES[template].format(company=lead.get("company") or "your business",
                                             category=(lead.get("category") or "service").lower(),
                                             place=place)
    return generic, "generic"


# ---------------------------------------------------------------- main step

def enrich_lead(lead: dict, cfg: dict, dnc: set[str], session=None, use_ai: bool = True) -> dict:
    active = cfg.get("active_markets", list(cfg["markets"]))
    if lead.get("country") not in active:
        lead.update(status="later", notes=f"market {lead.get('country') or '?'} not active yet")
        return lead
    site = normalize_url(lead.get("website", ""))
    dom = domain_of(site) if site else domain_of(lead.get("email", ""))
    if dom in dnc or lead.get("email", "").lower() in dnc:
        lead.update(status="skipped", notes="on do-not-contact list")
        return lead

    html, pages, summary = "", [], ""
    if site:
        r = fetch(site, session)
        if r is None:
            if not lead.get("email"):
                lead.update(status="error", notes="website did not load")
                return lead
        else:
            site = r.url
            html = r.text
            pages.append(html)
            soup = BeautifulSoup(html, "html.parser")
            links = []
            for a in soup.find_all("a", href=True):
                href = urljoin(site, a["href"])
                if domain_of(href) == domain_of(site) and any(h in href.lower() for h in CONTACT_HINTS):
                    if href not in links:
                        links.append(href)
            for href in links[:3]:
                r2 = fetch(href, session)
                if r2 is not None:
                    pages.append(r2.text)
            summary = page_summary(html)

    signals = detect_signals("\n".join(pages)) if pages else {}
    products = count_products(site, signals, session, "\n".join(pages)) if site else 0
    signals["product_count"] = products

    email = lead.get("email", "").strip().lower()
    if not email:
        found = set()
        for p in pages:
            found |= extract_emails(p)
        email = pick_email(found, domain_of(site))
    if not email:
        lead.update(status="no_email", signals=json.dumps(signals), notes="no public email on website")
        return lead
    if email in dnc or domain_of(email) in dnc:
        lead.update(status="skipped", email=email, notes="on do-not-contact list")
        return lead

    hint = lead.get("template", "")
    template = route(lead, signals, products, cfg, summary)
    store_found = signals.get("online_store") or signals.get("shopify") or signals.get("woocommerce")
    if hint and (not template or (hint == "services" and not store_found)):
        template = hint  # the researcher saw the business; trust its call when the site check is unsure
    if not template:
        lead.update(status="skipped", email=email, signals=json.dumps(signals),
                    notes="no signal matching a template")
        return lead

    if lead.get("personal_line", "").strip() and clean_line(lead["personal_line"]):
        line, src = clean_line(lead["personal_line"]), "research"
    else:
        line, src = personal_line(lead, template, signals, summary, cfg, use_ai=use_ai)
    lead.update(
        email=email,
        first_name=lead.get("first_name") or first_name_from_email(email),
        website=site or lead.get("website", ""),
        signals=json.dumps(signals),
        template=template,
        personal_line=line,
        status="ready",
        notes=f"opening line: {src}",
        updated_at=now_iso(),
    )
    return lead


def run(store: BaseStore, cfg: dict, limit: int = 40) -> None:
    leads = store.leads()
    dnc = store.dnc()
    active = cfg.get("active_markets", list(cfg["markets"]))
    # "later" leads come back by themselves once their country is added to active_markets
    waiting = [l for l in leads if l["status"] in ("new", "")
               or (l["status"] == "later" and l.get("country") in active)]
    # active markets first, so the free AI quota is spent on leads we can email now
    waiting.sort(key=lambda l: l.get("country") not in active)
    todo = waiting[:limit]
    print(f"Enriching {len(todo)} of {len(waiting)} waiting leads")
    session = requests.Session()
    for i, lead in enumerate(todo, 1):
        print(f"({i}/{len(todo)}) {lead['company']} {lead['website']}")
        try:
            enrich_lead(lead, cfg, dnc, session)
        except Exception as e:  # one broken site must not stop the run
            lead.update(status="error", notes=f"enrich failed: {e}"[:200])
        lead["updated_at"] = now_iso()
        store.log("enriched", lead, f"{lead['status']} {lead.get('template', '')}")
        if i % 10 == 0:
            store.save_leads(leads)  # save progress in case the run is cut short
    store.save_leads(leads)
