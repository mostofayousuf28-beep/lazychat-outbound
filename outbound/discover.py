"""Free lead discovery from OpenStreetMap (Overpass API) and import from an existing sheet."""
from __future__ import annotations

import time

import requests

from .store import BaseStore, blank_lead

OVERPASS = "https://overpass-api.de/api/interpreter"


def overpass_query(city: str, tags: list[list[str]], limit: int) -> str:
    clauses = []
    for key, value in tags:
        for site_key in ("website", "contact:website"):
            clauses.append(f'nwr["{key}"="{value}"]["{site_key}"](area.a);')
    return (f'[out:json][timeout:90];\n'
            f'area["name"="{city}"]["boundary"="administrative"]->.a;\n'
            f'(\n  ' + "\n  ".join(clauses) + f'\n);\nout tags {limit};')


def discover(store: BaseStore, cfg: dict) -> int:
    d = cfg["discover"]
    found = []
    for city in d["cities"]:
        for category, tags in d["categories"].items():
            q = overpass_query(city["name"], tags, d.get("per_city_limit", 40))
            try:
                r = requests.post(OVERPASS, data={"data": q}, timeout=120,
                                  headers={"User-Agent": "LazyChatOutbound/1.0"})
                r.raise_for_status()
                elements = r.json().get("elements", [])
            except (requests.RequestException, ValueError) as e:
                print(f"! {city['name']} / {category}: {e}")
                time.sleep(10)
                continue
            for el in elements:
                t = el.get("tags", {})
                site = t.get("website") or t.get("contact:website")
                name = t.get("name:en") or t.get("name")
                if not site or not name:
                    continue
                found.append(blank_lead(
                    company=name, website=site, email=t.get("email") or t.get("contact:email") or "",
                    country=city["country"], city=city["name"], category=category,
                    timezone=city.get("timezone", ""), source="openstreetmap",
                ))
            print(f"{city['name']} / {category}: {len(elements)} places")
            time.sleep(3)  # be polite to the free Overpass server
    added = store.add_leads(found)
    store.log("discovered", None, f"{len(found)} found, {added} new")
    return added
