"""Turn a lead + template step into a ready email (subject, body)."""
from __future__ import annotations

import re

from .config import ROOT

TEMPLATES = ROOT / "templates"
FOOTER = ("\n\n--\nIf this isn't relevant, just reply \"no\" and I won't email again.\n"
          "{company} · {postal_address}")


class _Keep(dict):
    def __missing__(self, key):  # leave unknown {placeholders} in place so the check catches them
        return "{" + key + "}"


def load_step(template: str, step: int) -> tuple[str, str]:
    text = (TEMPLATES / template / f"step{step}.md").read_text(encoding="utf-8")
    subject = ""
    if text.startswith("subject:"):
        head, _, text = text.partition("\n---\n")
        subject = head[len("subject:"):].strip()
    return subject, text.strip()


def greeting(lead: dict) -> str:
    name = (lead.get("first_name") or "").strip()
    if name:
        return f"Hi {name.split()[0]},"
    company = (lead.get("company") or "").strip()
    return f"Hi {company} team," if company and len(company) <= 40 else "Hi there,"


def possessive(name: str) -> str:
    return name + ("'" if name.endswith(("s", "S")) else "'s")


def compose(lead: dict, step: int, cfg: dict) -> dict:
    """step is 1, 2 or 3. Returns dict(subject, body, main_body)."""
    subj_t, body_t = load_step(lead["template"], step)
    market = cfg["markets"].get(lead.get("country", ""), {})
    values = _Keep(
        greeting=greeting(lead),
        first_name=(lead.get("first_name") or "").strip(),
        company=(lead.get("company") or "your business").strip(),
        company_s=possessive((lead.get("company") or "your business").strip()),
        personal_line=(lead.get("personal_line") or "").strip(),
        price_line=market.get("price_line", "Plans start at $99 a month"),
    )
    main = body_t.format_map(values)
    main = re.sub(r"\n{3,}", "\n\n", main).strip()
    if step == 1:
        subject = subj_t.format_map(values)
    else:
        original = lead.get("subject") or load_step(lead["template"], 1)[0].format_map(values)
        subject = original if original.lower().startswith("re:") else f"Re: {original}"
    s = cfg["sender"]
    body = main + FOOTER.format(company=s["company"], postal_address=s["postal_address"])
    return {"subject": subject, "body": body, "main_body": main, "step": step}
