#!/usr/bin/env python3
"""
Live Engine - drops + Pinterest emitter (NOT a planner).

History: this file used to carry a second, divergent build_plan() that ran
after marketing/plan.py in refresh.yml and overwrote marketing/plan.json,
discarding the documented planner's output and scoring the stale crawl
catalogue instead of the sellable one (CODEX-TASKS.md Task 1). That planner
was deleted on 2026-12-27. marketing/plan.py is now the single planner and
absorbs this file's unique-copy vault generation.

What remains here is only what live_engine uniquely emitted:

Reads:
- marketing/plan.json          (the single planner's scored queue)
- data/catalogue-live.json     (the storefront contract - sellable slugs)
- data/trends.json, data/delisted.json

Writes (marketing/ only - never data/, never site/):
- marketing/live_drops.json    (feeds the /drops/ page; src/build.py and
                                src/drops_page.py read it from here since
                                the 2026-12-27 migration, guarded so a
                                missing file degrades /drops/ to empty
                                rather than failing the build)
- marketing/pinterest_feed.csv (Pinterest bulk upload)

Every slug is validated against data/catalogue-live.json before emission.
Rows that fail validation are reported - count, slugs and reason in
live_drops.json under "discarded", and on stdout - never silently dropped.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MARKETING_DIR = Path(__file__).resolve().parent
SRC_DIR = ROOT / "src"
sys.path.insert(0, str(SRC_DIR))
sys.path.insert(0, str(MARKETING_DIR))

from collections_data import COLLECTIONS  # noqa: E402

try:
    from copy_vault import VOICES  # noqa: E402
except Exception:  # pragma: no cover - pinterest desc falls back to "fan"
    VOICES = {}


def read_json(p: Path):
    with p.open(encoding="utf-8") as f:
        return json.load(f)


def utc_today() -> dt.date:
    """UTC date, matching src/build.py's clock (AGENTS.md section 6)."""
    return dt.datetime.now(dt.timezone.utc).date()


# Every product link this emitter publishes (live_drops.json, the Pinterest
# CSV) must land on the storefront's own product page, never on the supplier.
# The domain comes from src/config.json, same as the build.
DOMAIN = read_json(SRC_DIR / "config.json")["domain"].rstrip("/")


def storefront_url(slug: str) -> str:
    """Absolute /shop/<slug>/ URL on the configured storefront domain."""
    return f"{DOMAIN}/shop/{slug}/"


def load_live_slugs(path: Path | None = None) -> set[str]:
    """Publishable slugs from the storefront catalogue contract.

    Fails loudly when the contract is missing: emitting drops against an
    unverified slug set is how /drops/ previously shipped dead links.
    """
    path = path or ROOT / "data" / "catalogue-live.json"
    if not path.exists():
        raise FileNotFoundError(
            f"{path} is missing. live_engine.py validates every emitted slug "
            "against the storefront catalogue contract - run "
            "`python3 src/build.py && python3 src/catalogue_contract.py` "
            "(or wait for the next refresh) instead of emitting unverified drops."
        )
    contract = read_json(path)
    return {
        p["slug"]
        for p in contract.get("products", [])
        if p.get("slug") and p.get("site_published")
    }


def filter_to_catalogue(queue, live_slugs):
    """Split a plan queue into (kept, discarded[{slug, reason}]).

    The planner already scores only contract slugs, so discarded should be
    empty in a healthy run; this guard exists so a stale plan.json (e.g. one
    written against yesterday's contract) can never push an unpublished
    design into the drops page or the Pinterest feed unreported.
    """
    kept, discarded = [], []
    for item in queue:
        slug = item.get("slug")
        if slug in live_slugs:
            kept.append(item)
        else:
            discarded.append({
                "slug": slug,
                "reason": "absent from data/catalogue-live.json "
                          "(no published storefront page)",
            })
    return kept, discarded


def build_live_drops(designs, trends, delisted_slugs=None, discarded=None):
    """Top trending products with live headlines - for the public /drops/ page."""
    if delisted_slugs is None:
        delisted_slugs = set()
    active_designs = [d for d in designs if d["slug"] not in delisted_slugs]
    # Filter top 24 by score, but prioritize those with headline matches
    trending = sorted(active_designs, key=lambda d: (0 if d["score_breakdown"]["headline_name_bonus"] else 1, -d["score"]))[:24]
    drops = []
    for d in trending:
        ckey = d["collection"]
        col = COLLECTIONS.get(ckey, {})
        drops.append({
            "slug": d["slug"],
            "name": d["name"],
            "collection": ckey,
            "collection_label": d["collection_label"],
            "collection_short": col.get("short", ckey),
            "theme": d["theme"],
            "price": d["price_usd"],
            "image": d["image_url"],
            # storefront_url (not a supplier URL): the drops page links to
            # our own product page, which carries the single SHOP NOW hand-off.
            "url": storefront_url(d["slug"]),
            "headline": d.get("live_headline", ""),
            "caption": d["platforms"]["instagram"]["caption"],
            "score": d["score"],
            "reasons": d.get("reasons", []),
            "art": d["design_text"],
        })
    discarded = discarded or []
    return {
        "generated": utc_today().isoformat(),
        "count": len(drops),
        "drops": drops,
        "trends_date": trends.get("generated"),
        "discarded": {
            "count": len(discarded),
            "drops": discarded,
        },
    }


def build_pinterest_feed(designs):
    """CSV rows ready for Pinterest bulk upload - unique titles/descriptions."""
    rows = []
    for d in designs[:60]:  # top 60 for Pinterest
        title = d["platforms"]["pinterest"]["caption"][:100]  # Pinterest title limit 100
        desc = d["platforms"]["pinterest"]["caption"]
        voice = VOICES.get(d["collection"], {})
        city = voice.get("city", "")
        rows.append({
            "title": title,
            "description": desc + f" | {d['collection_label']} fan style | S-3XL, printed on demand, ships worldwide.",
            "link": storefront_url(d["slug"]),
            "image_url": d["image_url"],
            "board": f"{d['collection_label']} Fan Style",
            "tags": ", ".join(d["platforms"]["pinterest"].get("hashtags", [])),
        })
    return rows


def main():
    plan_path = MARKETING_DIR / "plan.json"
    if not plan_path.exists():
        raise SystemExit(
            "marketing/plan.json is missing; run python3 marketing/plan.py first"
        )
    plan = read_json(plan_path)
    queue = plan.get("queue") or []
    if not queue:
        raise SystemExit(
            "marketing/plan.json has an empty queue; run python3 marketing/plan.py first"
        )
    try:
        live_slugs = load_live_slugs()
    except FileNotFoundError as exc:
        raise SystemExit(f"live_engine.py: {exc}") from exc
    trends = read_json(ROOT / "data" / "trends.json")

    kept, discarded = filter_to_catalogue(queue, live_slugs)
    if discarded:
        slugs = ", ".join(str(d["slug"]) for d in discarded)
        print(
            f"WARNING live_engine: discarded {len(discarded)} queue row(s) "
            f"with no published page (reported in live_drops.json): {slugs}"
        )

    # Write live_drops.json (the storefront build reads it from marketing/)
    delisted_info = read_json(ROOT / "data" / "delisted.json") if (ROOT / "data" / "delisted.json").exists() else {}
    delisted_slugs = set(delisted_info.get("slugs", {}).keys())
    drops = build_live_drops(kept, trends, delisted_slugs=delisted_slugs, discarded=discarded)
    drops_path = MARKETING_DIR / "live_drops.json"
    drops_path.write_text(json.dumps(drops, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {drops_path} · {drops['count']} drops")

    # Write pinterest feed CSV
    pinterest_rows = build_pinterest_feed(kept)
    csv_path = MARKETING_DIR / "pinterest_feed.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["title", "description", "link", "image_url", "board", "tags"])
        w.writeheader()
        w.writerows(pinterest_rows)
    print(f"wrote {csv_path} · {len(pinterest_rows)} pins")


if __name__ == "__main__":
    main()
