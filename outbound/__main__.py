"""python -m outbound <command>

  find       find new leads with Gemini + Google Search (adds to leads/leads.csv)
  import     add new rows from leads/leads.csv (written by the daily research task)
  discover   find service businesses on OpenStreetMap
  enrich     read websites, find emails and signals, pick template, write opening line
  send       send due emails (respects DRY_RUN, SENDING_ENABLED, ramp, office hours)
  replies    read Gmail: opt-outs, bounces, replies (+ draft answers)
  digest     daily summary email
  preview    print the emails a lead would get:  python -m outbound preview <lead id or email>
  status     count leads by status
"""
from __future__ import annotations

import sys
from collections import Counter

from . import digest, discover, enrich, find, replies, research, sender
from .compose import compose
from .checks import check
from .config import load_config
from .store import open_store


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, args = argv[0], argv[1:]
    cfg = load_config()
    if cmd == "find":  # works on leads/leads.csv only; no sheet needed
        find.run(cfg, target=int(args[0]) if args else None)
        return 0
    store = open_store()
    try:
        if cmd == "import":
            research.import_research(store, cfg)
        elif cmd == "discover":
            discover.discover(store, cfg)
        elif cmd == "enrich":
            enrich.run(store, cfg, limit=int(args[0]) if args else 40)
        elif cmd == "send":
            sender.run(store, cfg)
        elif cmd == "replies":
            replies.run(store, cfg)
        elif cmd == "digest":
            digest.run(store, cfg)
        elif cmd == "status":
            print(dict(Counter(l["status"] for l in store.leads())))
        elif cmd == "preview":
            key = (args[0] if args else "").lower()
            lead = next((l for l in store.leads() if key in (l["id"], l["email"].lower())), None)
            if not lead or not lead.get("template"):
                print("Lead not found or not enriched yet")
                return 1
            for step in (1, 2, 3):
                e = compose(lead, step, cfg)
                probs = check(lead, e, cfg, store.dnc())
                print(f"===== STEP {step} =====\nTo: {lead['email']}\nSubject: {e['subject']}\n\n{e['body']}")
                print(f"\n[check] {'OK' if not probs else '; '.join(probs)}\n")
        else:
            print(f"Unknown command: {cmd}\n{__doc__}")
            return 2
    finally:
        store.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
