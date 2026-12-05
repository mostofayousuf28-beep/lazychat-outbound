"""Rule-based pre-send check (no AI). Any problem means the email is NOT sent."""
from __future__ import annotations

import re

from .store import domain_of

EMAIL_OK = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$")
LINK = re.compile(r"https?://|www\.|\b[a-z0-9\-]+\.(com|net|org|io|co|bd|my|qa)/", re.I)
PLACEHOLDER = re.compile(r"\{[a-z_]*\}|\{\{|\}\}|\[\[|\]\]")

_mx_cache: dict[str, bool] = {}


def has_mail_server(domain: str) -> bool:
    if domain in _mx_cache:
        return _mx_cache[domain]
    try:
        import dns.resolver
        try:
            ok = bool(dns.resolver.resolve(domain, "MX", lifetime=8))
        except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
            ok = False
            try:  # no MX record: mail falls back to the A record
                ok = bool(dns.resolver.resolve(domain, "A", lifetime=8))
            except Exception:
                ok = False
    except Exception:
        ok = True  # DNS itself failed (network); don't block on our own outage
    _mx_cache[domain] = ok
    return ok


def check(lead: dict, email: dict, cfg: dict, dnc: set[str], check_dns: bool = True) -> list[str]:
    problems = []
    to = (lead.get("email") or "").strip().lower()
    subject, body, main = email["subject"], email["body"], email["main_body"]

    if not EMAIL_OK.match(to):
        problems.append(f"invalid address '{to}'")
    elif check_dns and not has_mail_server(domain_of(to)):
        problems.append(f"domain {domain_of(to)} has no mail server")
    if to in dnc or domain_of(to) in dnc:
        problems.append("on do-not-contact list")

    if "todo" in cfg["sender"].get("postal_address", "").lower():
        problems.append("postal address in config.yaml still says TODO")
    if PLACEHOLDER.search(subject + body):
        problems.append(f"unfilled placeholder: {PLACEHOLDER.search(subject + body).group(0)}")
    if LINK.search(body):
        problems.append(f"contains a link: {LINK.search(body).group(0)}")
    if not subject.strip() or len(subject) > 90:
        problems.append("subject empty or too long")

    words = len(main.split())
    if words > cfg["sending"]["max_words"]:
        problems.append(f"too long: {words} words (max {cfg['sending']['max_words']})")
    low = (subject + " " + body).lower()
    for p in cfg["sending"].get("banned_phrases", []):
        if p.lower() in low:
            problems.append(f"banned phrase: '{p}'")

    line = lead.get("personal_line", "")
    if email.get("step", 1) == 1:
        if not line.strip():
            problems.append("personal line is empty")
        elif len(line.split()) > 45:
            problems.append("personal line too long")
    return problems
