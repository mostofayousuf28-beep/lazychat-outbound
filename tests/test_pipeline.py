from datetime import date, datetime, timezone

import pytest

from outbound import enrich, sender
from outbound.checks import check
from outbound.compose import compose
from outbound.config import load_config
from outbound.replies import classify, strip_quoted
from outbound.store import CsvStore, blank_lead

CFG = load_config()
CFG["sender"]["postal_address"] = "1 Test St, Wilmington, DE"


def lead(**kw):
    base = dict(company="Rongdhonu Fashion", website="https://rongdhonu.test", email="hello@rongdhonu.test",
                country="BD", category="fashion", template="message_automation",
                personal_line="Your new winter shawl collection with the hand-block prints caught my eye.")
    base.update(kw)
    return blank_lead(**base)


# ---------------- enrich: emails

HTML = """
<html><head><title>Rongdhonu</title>
<script>!function(f,b,e,v){}(window,document,'script','https://connect.facebook.net/en_US/fbevents.js');
fbq('init', '123');</script></head>
<body><h1>Winter shawls</h1>
<a href="mailto:info@rongdhonu.test?subject=hi">Email</a>
<a href="https://wa.me/8801700000000">WhatsApp</a>
<span class="__cf_email__" data-cfemail="2c4145424d6c5e43424b48444342590258495f58">x</span>
<p>Agency: hi@webagency.test  logo@2x.png  sentry@sentry.io</p>
<script src="https://cdn.shopify.com/s/x.js"></script>
</body></html>
"""


def test_extract_and_pick_email():
    emails = enrich.extract_emails(HTML)
    assert "info@rongdhonu.test" in emails
    assert "mina@rongdhonu.test" in emails  # decoded from Cloudflare protection
    assert not any("sentry" in e or "@2x" in e for e in emails)
    # a person at their own domain beats info@; another company's address is never picked
    assert enrich.pick_email(emails, "rongdhonu.test") == "mina@rongdhonu.test"
    assert enrich.pick_email({"hi@webagency.test"}, "rongdhonu.test") == ""
    assert enrich.pick_email({"rongdhonushop@gmail.com"}, "rongdhonu.test") == "rongdhonushop@gmail.com"


def test_first_name():
    assert enrich.first_name_from_email("mina@rongdhonu.test") == "Mina"
    assert enrich.first_name_from_email("info@rongdhonu.test") == ""
    assert enrich.first_name_from_email("rongdhonu@gmail.com") == ""


def test_signals_and_routing():
    s = enrich.detect_signals(HTML)
    assert s["meta_pixel"] and s["whatsapp"] and s["shopify"]
    assert enrich.route(lead(), s, 50, CFG) == "message_automation"
    assert enrich.route(lead(), s, 700, CFG) == "dashboard_crm"
    assert enrich.route(lead(category="Real Estate Agency"), s, 700, CFG) == "services"
    assert enrich.route(lead(category="travel agency"), {}, 0, CFG) == "services"
    assert enrich.route(lead(category="plumber"), {}, 0, CFG) == ""
    # "tour" must not match inside "tourmaline"
    assert enrich.route(lead(category="tourmaline jewelry"), {}, 0, CFG) == "message_automation"


def test_clean_line():
    assert enrich.clean_line('"Your Cox\'s Bazar family packages look perfect for the winter holidays"').endswith(".")
    assert enrich.clean_line("SKIP") == ""
    assert enrich.clean_line("Visit https://x.com now for more great details today") == ""


# ---------------- compose + checks

@pytest.mark.parametrize("template", ["message_automation", "dashboard_crm", "services"])
@pytest.mark.parametrize("step", [1, 2, 3])
def test_all_templates_pass_checks(template, step):
    l = lead(template=template, first_name="Mina", subject="a little help")
    e = compose(l, step, CFG)
    assert check(l, e, CFG, set(), check_dns=False) == [], e["body"]
    assert "{" not in e["body"]
    assert e["body"].startswith("Hi Mina,")
    if step > 1:
        assert e["subject"].startswith("Re: ")


def test_price_line_by_market():
    assert "BDT 12,500" in compose(lead(country="BD"), 2, CFG)["body"]
    assert "$99" in compose(lead(country="US"), 2, CFG)["body"]
    assert "$99" not in compose(lead(country="US"), 1, CFG)["body"]  # no price in the first email


def test_checks_block_bad_emails():
    cfg = load_config()
    cfg["sender"]["postal_address"] = "TODO: address"
    l = lead(personal_line="")
    e = compose(l, 1, cfg)
    e["body"] += "\nSee https://lazychat.io"
    probs = " | ".join(check(l, e, cfg, {"rongdhonu.test"}, check_dns=False))
    for needle in ("TODO", "link", "do-not-contact", "personal line"):
        assert needle in probs


def test_followup_subject_and_possessive():
    l = lead(company="Skyline Tours", subject="")
    assert compose(l, 2, CFG)["subject"] == "Re: replying to Skyline Tours' customers, even at midnight"
    assert "Rongdhonu Fashion's customers" in compose(lead(), 1, CFG)["subject"]


def test_greeting_fallbacks():
    assert compose(lead(first_name=""), 1, CFG)["body"].startswith("Hi Rongdhonu Fashion team,")
    assert compose(lead(first_name="", company=""), 1, CFG)["body"].startswith("Hi there,")


# ---------------- sending rules

def test_ramp():
    CFG["sending"]["start_date"] = "2026-12-14"
    assert sender.daily_cap(CFG, date(2026, 12, 13)) == 0
    assert sender.daily_cap(CFG, date(2026, 12, 14)) == 10
    assert sender.daily_cap(CFG, date(2026, 12, 22)) == 20
    assert sender.daily_cap(CFG, date(2027, 1, 30)) == 30


def test_windows():
    bd = lead(country="BD")
    # Sunday 2026-12-20 04:00 UTC = 10:00 Dhaka (a BD workday)
    assert sender.in_window(bd, CFG, datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc))
    # Friday in Dhaka = weekend
    assert not sender.in_window(bd, CFG, datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc))
    us = lead(country="US", timezone="America/Los_Angeles")
    # Monday 2026-12-21 18:00 UTC = 10:00 Los Angeles
    assert sender.in_window(us, CFG, datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc))
    assert not sender.in_window(us, CFG, datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc))


def test_dry_run_sends_nothing_and_counts(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DRY_RUN", "true")
    store = CsvStore(tmp_path)
    store.add_leads([lead(status="ready")])
    monkeypatch.setattr(sender, "check", lambda *a, **k: [])
    sender.run(store, CFG, now=datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc))
    store.flush()
    out = capsys.readouterr().out
    assert "Subject: replying to Rongdhonu Fashion's customers, even at midnight" in out
    assert store.leads()[0]["status"] == "ready"  # dry run does not advance the lead
    assert sender.sent_today(store, CFG, datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc)) == 0


def test_kill_switch(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.delenv("SENDING_ENABLED", raising=False)
    store = CsvStore(tmp_path)
    store.add_leads([lead(status="ready")])
    sender.run(store, CFG, now=datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc))
    assert "kill switch" in capsys.readouterr().out


# ---------------- replies

class Msg(dict):
    def get(self, k, d=None):
        return super().get(k, d)


@pytest.mark.parametrize("text,kind", [
    ("No thanks", "opt_out"),
    ("No, thank you.", "opt_out"),
    ("no", "opt_out"),
    ("Hi Mostofa,\n\nPlease take me off your list.", "opt_out"),
    ("Please unsubscribe me", "opt_out"),
    ("not interested at the moment", "opt_out"),
    ("Sounds interesting! What does it cost for 3 pages?", "reply"),
    ("No problem, can you call me tomorrow?", "reply"),
])
def test_classify(text, kind):
    m = Msg({"From": "Mina <mina@rongdhonu.test>", "Subject": "Re: hi"})
    assert classify(m, text) == kind


def test_classify_auto_and_bounce():
    assert classify(Msg({"From": "x@y.test", "Subject": "Out of Office: back Monday"}), "away") == "auto"
    assert classify(Msg({"From": "Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Subject": "x"}),
                    "") == "bounce"


def test_strip_quoted():
    t = "Yes, let's talk.\n\nOn Mon, 21 Dec 2026, Mostofa wrote:\n> Hi Mina,\n> blah"
    assert strip_quoted(t) == "Yes, let's talk."


def test_enrich_lead_end_to_end(monkeypatch):
    class R:
        def __init__(self, text, url="https://rongdhonu.test/"):
            self.text, self.url, self.status_code, self.headers = text, url, 200, {}
        def json(self):
            return {"products": [{}] * 30}
    pages = {"https://rongdhonu.test": R(HTML + '<a href="/contact-us">Contact</a>'),
             "https://rongdhonu.test/contact-us": R("<p>Write to owner: mina@rongdhonu.test</p>")}
    monkeypatch.setattr(enrich, "fetch", lambda url, s=None: pages.get(url.rstrip("/"), R("{}", url)))
    l = blank_lead(company="Rongdhonu Fashion", website="rongdhonu.test", country="BD", category="")
    enrich.enrich_lead(l, CFG, set(), use_ai=False)
    assert l["status"] == "ready"
    assert l["email"] == "mina@rongdhonu.test" and l["first_name"] == "Mina"
    assert l["template"] == "message_automation"
    assert "Rongdhonu Fashion" in l["personal_line"]
    e = compose(l, 1, CFG)
    assert check(l, e, CFG, set(), check_dns=False) == []


CUSTOM_SHOP = """
<html><head><script type="application/ld+json">{"@type": "Product", "name": "Jamdani Saree"}</script></head>
<body><div class="product-card"><a href="/product/jamdani-saree-red">Jamdani</a>
<span>৳ 4,500</span><button class="btn">কার্টে যোগ করুন</button></div>
<a href="/cart">Cart</a></body></html>
"""
TRAVEL_SITE = "<html><body><h1>Cox's Bazar tour packages</h1><p>From ৳ 12,000. Call us.</p></body></html>"


def test_custom_store_is_an_online_store():
    s = enrich.detect_signals(CUSTOM_SHOP)
    assert s["online_store"] and s["platform"] == "custom"
    assert not s["shopify"] and not s["woocommerce"]
    # custom store with a small catalog -> message automation, big catalog -> dashboard
    assert enrich.route(lead(category=""), s, 40, CFG) == "message_automation"
    assert enrich.route(lead(category=""), s, 850, CFG) == "dashboard_crm"
    # a travel site that shows prices is not a shop
    t = enrich.detect_signals(TRAVEL_SITE)
    assert not t["online_store"]
    assert enrich.route(lead(category=""), t, 0, CFG, enrich.page_summary(TRAVEL_SITE)) == "services"


def test_other_platforms_detected():
    assert enrich.detect_signals('<script src="https://x.ecwid.com/script.js"></script>')["online_store"]
    assert enrich.detect_signals('<div id="wix-stores-root"></div>')["platform"] == "wix_stores"


def test_count_from_sitemap(monkeypatch):
    class R:
        def __init__(self, text):
            self.text, self.status_code, self.headers, self.url = text, 200, {}, ""
    index = ("<sitemapindex><sitemap><loc>https://shop.test/sitemap-pages.xml</loc></sitemap>"
             "<sitemap><loc>https://shop.test/sitemap-products-1.xml</loc></sitemap></sitemapindex>")
    products = "<urlset>" + "".join(f"<url><loc>https://shop.test/saree-{i}</loc></url>" for i in range(320)) + "</urlset>"
    pages = {"https://shop.test/robots.txt": R("User-agent: *\nSitemap: https://shop.test/sitemap.xml"),
             "https://shop.test/sitemap.xml": R(index),
             "https://shop.test/sitemap-products-1.xml": R(products)}
    monkeypatch.setattr(enrich, "fetch", lambda url, s=None: pages.get(url))
    assert enrich.count_from_sitemap("https://shop.test/") == 320
    s = enrich.detect_signals(CUSTOM_SHOP)
    assert enrich.count_products("https://shop.test/", s, html=CUSTOM_SHOP) == 320


# ---------------- daily research import

from outbound import research


def test_country_codes():
    for raw, code in [("Bangladesh", "BD"), ("USA", "US"), ("Malaysia", "MY"), ("Qatar", "QA"), ("MY", "MY")]:
        assert research.country_code(raw) == code


@pytest.mark.parametrize("email_dom,site,keep", [
    ("thehandmadesoapcompany.ie", "thehandmadesoapcompany.com", True),
    ("rawcoffee.ae", "rawcoffeecompany.com", True),
    ("starapps.studio", "timelessha.com", False),
    ("mystore.com", "lakotamade.com", False),
])
def test_same_brand(email_dom, site, keep):
    assert research.same_brand(email_dom, site) == keep


def _write_csv(path, rows):
    import csv as _csv
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = _csv.DictWriter(f, fieldnames=research.CSV_COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in research.CSV_COLUMNS})


def test_import_research(tmp_path, monkeypatch):
    rows = [
        dict(added="2026-12-06", country="Bangladesh", city="Dhaka", niche="Fashion & clothing", business="Rongdhonu",
             website="https://rongdhonu.test", email="hello@rongdhonu.test", contact_person="Mina Rahman (founder)",
             template="message_automation", why_fit="Takes orders in Messenger; 40k followers",
             personal_line="Your hand-block printed winter shawls look lovely in the new lookbook."),
        dict(added="2026-12-06", country="USA", niche="Real estate", business="Agency Mail",
             website="https://agencymail.test", email="dev@starapps.studio", template="services"),
        dict(added="2026-12-06", country="Malaysia", niche="Beauty", business="Existing Client",
             website="https://client.test", email="hi@client.test"),
        dict(added="2026-12-06", country="Qatar", niche="Travel", business="No Contact"),
    ]
    csv_path = tmp_path / "leads.csv"
    _write_csv(csv_path, rows)
    excl = tmp_path / "exclude.txt"
    excl.write_text("client.test  # already a LazyChat merchant\nRongdhonu Fashion Ltd\n")
    monkeypatch.setattr(research, "EXCLUDE_TXT", excl)
    store = CsvStore(tmp_path / "store")
    assert research.import_research(store, CFG, csv_path) == 3
    leads = {l["company"]: l for l in store.leads()}
    r = leads["Rongdhonu"]
    assert r["country"] == "BD" and r["first_name"] == "Mina" and r["template"] == "message_automation"
    assert r["status"] == "skipped"  # listed by name only in exclude.txt
    assert leads["Agency Mail"]["email"] == ""
    assert leads["Existing Client"]["status"] == "skipped"
    # running again adds nothing
    assert research.import_research(store, CFG, csv_path) == 0


def test_research_line_and_hint_are_kept(monkeypatch):
    class R:
        def __init__(self, text):
            self.text, self.url, self.status_code, self.headers = text, "https://skyline.test/", 200, {}
    monkeypatch.setattr(enrich, "fetch", lambda url, s=None: R("<h1>Holiday packages</h1><a href='mailto:info@skyline.test'>x</a>"))
    l = blank_lead(company="Skyline", website="skyline.test", country="BD", category="",
                   template="services", personal_line="Your Sajek valley family packages look perfect for the winter break.")
    enrich.enrich_lead(l, CFG, set(), use_ai=False)
    assert l["status"] == "ready" and l["template"] == "services"
    assert l["personal_line"].startswith("Your Sajek") and "research" in l["notes"]


def test_inactive_market_waits():
    l = lead(country="GB")
    enrich.enrich_lead(l, CFG, set(), use_ai=False)
    assert l["status"] == "later"


def test_exclude_by_name():
    names = {research.norm_name("Dazzline"), research.norm_name("Veyla Fragrance")}
    assert research.name_blocked("Dazzline Ltd.", names)
    assert research.name_blocked("The Veyla Fragrance", names)
    assert research.name_blocked("dazzline", names)            # from website dazzline.com
    assert not research.name_blocked("Dazz Shoes", names)
    assert not research.name_blocked("Rongdhonu", names)
