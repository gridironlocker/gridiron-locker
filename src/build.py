#!/usr/bin/env python3
"""Static site generator for the fan-apparel storefront."""
import json, os, re, shutil, html, sys, datetime, hashlib
sys.path.insert(0, os.path.dirname(__file__))
from collections import OrderedDict
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from collections_data import (COLLECTIONS, ORDER, SEASON, NEXT_GAME, partner_of,
                             PRIORITY_TEAMS, merch_order)
from collections_data import season_recap_long, season_recap_short, season_slate_sentence
from collections_data import week1_dates_line
import seocopy as _c
import landing as _l
from catalog import CATALOG
import auto_copy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = os.path.join(ROOT, "site")


def read_json(*parts):
    """Read a JSON file from the repo root, closed and UTF-8-decoded.

    This replaces the ``json.load(open(...))`` idiom that this module used in
    eleven places. That form leaks the file object until the garbage collector
    happens to reclaim it, which CPython reports as a ResourceWarning - the test
    suite ran with two of them in the CI log - and it leaves the decode encoding
    up to the platform default (cp1252 on Windows), which would corrupt the
    em-dashes and curly quotes this catalogue is full of.

    Joins onto ROOT so call sites stay short: read_json("data", "facts.json").
    """
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return json.load(fh)


CFG = read_json("src", "config.json")
import base64 as _base64
# The storefront's real contact address. It is base64-carried in config.json so
# the value is not greppable as plaintext, but /contact/ and /privacy/ publish
# it in full: a storefront that says "we answer every email" without giving an
# address leaves customers (and GDPR requests) with no route but a JS form.
CONTACT_EMAIL = _base64.b64decode(CFG["email_b64"]).decode()
DOMAIN = CFG["domain"].rstrip("/")

# Pinterest Business. Both values are public by nature (they ship in page
# source) and both are read from config so a change is one edit, not a hunt
# through the generator.
#   pinterest_verify  - the domain-claim token, emitted on every page as
#                       <meta name="p:domain_verify">. Claiming the domain is
#                       a hard prerequisite for a catalogue and for the
#                       Verified Merchant Program.
#   pinterest_tag_id  - the conversion Tag ID. Leave "" until a Tag exists in
#                       Ads Manager: with no ID, no Pinterest script is
#                       emitted anywhere. With one, head() emits a loader
#                       that runs ONLY behind the same opt-in as GA4 (the
#                       gl-analytics cookie / consent banner in app.js) and
#                       /privacy/ describes it.
PINTEREST_VERIFY = (CFG.get("pinterest_verify") or "").strip()
PINTEREST_TAG = (CFG.get("pinterest_tag_id") or "").strip()

# Sitemap dates are content metadata, not build timestamps.  The old generator
# stamped every URL with TODAY, which told crawlers that every page changed on
# every rebuild.  Keep the small, hand-maintained date manifest in data/ so a
# verified source date survives a crawl/build cycle; source records can also
# provide their own date fields as the crawlers learn to capture them.
try:
    SITEMAP_DATES = read_json("data", "content_dates.json")
except Exception:
    SITEMAP_DATES = {}
SITEMAP_DATE_FALLBACK = SITEMAP_DATES.get("fallback", "2026-09-01")


def valid_content_date(value):
    """Return a normalised ISO date or ``None`` for untrusted metadata.

    Source crawlers may eventually record either ``YYYY-MM-DD`` or an ISO
    timestamp.  Sitemaps use the date form so equivalent timestamps remain
    deterministic across timezone/format changes.
    """
    if not isinstance(value, str):
        return None
    try:
        return datetime.date.fromisoformat(value).isoformat()
    except ValueError:
        pass
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return None


def record_content_date(record):
    """Use a source record's meaningful date when one is available.

    Crawlers do not currently capture a per-campaign timestamp consistently,
    so this is deliberately conservative.  It never consults filesystem mtimes
    or the current clock: both vary between checkout machines and would make
    identical source data produce different sitemap output.
    """
    if not isinstance(record, dict):
        return None
    for key in ("lastmod", "last_modified", "dateModified", "modified",
                "updated", "updated_at", "published", "published_at",
                "created", "created_at", "captured", "generated"):
        date_value = valid_content_date(record.get(key))
        if date_value:
            return date_value
    return None


def url_safe(path):
    """Percent-encode the spaces in a site path so it is a valid URL.

    Exactly one asset in the repository has a human-readable filename: Bella's
    hero banner, ``/michigan/bella/Smiling Michigan Campus Portrait.png``
    (referenced by data/creators.json). A raw space is not a legal URL
    character - browsers, social unfurlers and the W3C validator all dislike it
    - so every place the build emits that path *as a URL* (og:image,
    twitter:image and the <img src>) encodes it. A no-op for every other path
    in the repo, none of which contains a space.
    """
    return str(path).replace(" ", "%20")


def abs_url(path):
    """Return an absolute URL for a site path on the configured domain.

    Idempotent for full URLs: a freshly added campaign can hot-link its
    Viralstyle mockups while dl.py has not downloaded them locally yet, and
    those must pass through untouched instead of becoming domain+URL.
    """
    if not path:
        return path
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return DOMAIN + url_safe(path)


def img_srcset(path):
    """srcset/sizes markup for a hero image with offline-generated variants.

    make_hero_variants.py writes <name>-960.jpg / <name>-1440.jpg siblings for
    the big masters; when they exist a phone fetches the 960w file (~70-130 KB)
    instead of the 2048w master (370-430 KB). The master URL always stays in
    src, so nothing that pins hero URLs changes, and a missing variant simply
    falls back to the single master. Same ?v= cache-buster as the master.
    """
    if not path:
        return ""
    base, _sep, ver = path.partition("?")
    q = f"?{ver}" if _sep else ""
    stem, dot, ext = base.rpartition(".")
    if not stem:
        return ""
    cands = []
    for w in (960, 1440):
        rel = f"{stem}-{w}{dot}{ext}"
        if os.path.isfile(os.path.join(SITE, rel.lstrip("/"))):
            cands.append(f"{rel}{q} {w}w")
    if not cands:
        return ""
    return f' srcset="{", ".join(cands)}" sizes="100vw"'


BRAND = CFG["site_name"]


def utc_today():
    """The build's single definition of "today", pinned to UTC.

    Dynamic display/schema dates this generator stamps - Offer ``validFrom``,
    ``datePublished``/``dateModified`` and the footer copyright year - come
    from the UTC clock. Sitemap ``lastmod`` is intentionally separate and uses
    source metadata, so it does not move merely because the build clock moves.

    Before the sitemap fix, ``lastmod`` also came from
    ``datetime.date.today()``, which is the *local* date of
    whatever machine ran the build. That made the output depend on the
    operator's timezone:

      * ``refresh.yml`` runs on GitHub-hosted runners (UTC) on a UTC cron
        (``15 6 * * *`` / ``15 15 * * *``), and its freshness gate compares
        ``data/trends.json:generated`` against ``datetime.date.today()`` - also
        UTC there.
      * the same build run locally in Africa/Casablanca (UTC+1, the operator's
        timezone per BLUEPRINT.md) stamps *tomorrow's* date for the last hour of
        each UTC day, so a local rebuild produced a diff against CI's output and
        the date-coupled tests disagreed with the committed artefact.

    Pinning to UTC makes the build reproducible on any machine and keeps it in
    step with the cron and the freshness gate. It is deliberately NOT the
    audience timezone (America/New_York): the refresh schedule is UTC, so a
    UTC build date is the one that can never be ahead of the pipeline that
    produced it.
    """
    return datetime.datetime.now(datetime.timezone.utc).date()


TODAY = utc_today().isoformat()
YEAR = utc_today().year
STYLE_PATH = os.path.join(ROOT, "src/style.css")
with open(STYLE_PATH, "rb") as _style_fh:
    STYLE_VERSION = hashlib.sha256(_style_fh.read()).hexdigest()[:8]

#: app.js keeps a fixed path, and GitHub Pages answers /assets/* with
#: ``cache-control: max-age=600`` - so for ten minutes after a deploy a
#: returning visitor still runs the PREVIOUS build's JavaScript against the NEW
#: HTML. That is the "the buttons are there but clicking them does nothing"
#: report: the filter markup ships, the behaviour behind it does not. Version
#: the script URL exactly like style.css above. The literal only changes when
#: this file changes, which is the only way app.js can change.
with open(os.path.abspath(__file__), "rb") as _self_fh:
    APP_JS_VERSION = hashlib.sha256(_self_fh.read()).hexdigest()[:8]
CTA = "#49a59c"
CTA_HOVER = "#3a847d"

# ---------------------------------------------------------- merchant schema
# Gridiron Locker hands checkout to TWO fulfillment partners, and their buyer
# policies are not the same. Everything below is scoped per partner because a
# rate or a delivery window that is only true for one of them must never be
# shown on a product the other one prints. Nothing here is inferred: a fact is
# published only where the partner publishes it.
#
# VIRALSTYLE (Green Bay, Dallas). Taken from its published buyer policies
# (viralstyle.com/terms, viralstyle.zendesk.com "Printing and Shipping" /
# "When will I receive my item(s)?"): standard US shipping from $4.95, 3-5
# business days of production (up to 7-14 at peak) then 2-3 business days of
# domestic transit, and a 30-day replacement window for misprinted / damaged /
# defective items. If Viralstyle changes a policy, change it here and every
# Viralstyle product page follows.
#
# MAYZING (Cleveland/Browns, Michigan). Its product pages publish no shipping
# rate, no delivery window and no return window - the only delivery statement
# on a Mayzing product page is "Product delivery times will vary depending on
# your location", and the live rate is calculated in its cart. So Mayzing
# products publish no rate or return window. Their structured data therefore
# uses a broad, non-price delivery window and an explicit no-returns category;
# exact checkout terms remain authoritative.
VIRALSTYLE_SHIP = {
    "@type": "OfferShippingDetails",
    "shippingRate": {"@type": "MonetaryAmount", "value": "4.95", "currency": "USD"},
    "shippingDestination": {"@type": "DefinedRegion", "addressCountry": "US"},
    "deliveryTime": {
        "@type": "ShippingDeliveryTime",
        "handlingTime": {"@type": "QuantitativeValue", "minValue": 3, "maxValue": 7,
                         "unitCode": "DAY"},
        "transitTime": {"@type": "QuantitativeValue", "minValue": 2, "maxValue": 5,
                        "unitCode": "DAY"},
    },
}
# Human-readable twin of VIRALSTYLE_SHIP["deliveryTime"]: production + transit, US.
VIRALSTYLE_DELIVERY_TIME = "5-12 business days"
VIRALSTYLE_RETURN = {
    "@type": "MerchantReturnPolicy",
    "applicableCountry": "US",
    "returnPolicyCategory": "https://schema.org/MerchantReturnFiniteReturnWindow",
    "merchantReturnDays": 30,
    "returnMethod": "https://schema.org/ReturnByMail",
    "returnFees": "https://schema.org/FreeReturn",
    "refundType": "https://schema.org/ExchangeRefund",
    "itemCondition": "https://schema.org/DamagedCondition",
}
# Partner-neutral fallback, safe on any page that mixes collections.
NEUTRAL_PRODUCTION = "Printed on demand. No warehouse stock."
NEUTRAL_DELIVERY = ("Production and delivery times vary by product and fulfillment "
                    "partner. Current shipping details are shown at checkout.")


# Google accepts these properties on every Offer.  Mayzing does not publish a
# rate or a returns window, so we deliberately use the non-committal schema
# values below rather than copying Viralstyle's commercial terms onto it.
# The destination and broad delivery window are still useful to Merchant
# listings, while the checkout partner remains authoritative for the exact
# amount and applicable policy.
MAYZING_SHIP = {
    "@type": "OfferShippingDetails",
    "shippingDestination": {"@type": "DefinedRegion", "addressCountry": "US"},
    "deliveryTime": {
        "@type": "ShippingDeliveryTime",
        "handlingTime": {"@type": "QuantitativeValue", "minValue": 1, "maxValue": 14,
                         "unitCode": "DAY"},
        "transitTime": {"@type": "QuantitativeValue", "minValue": 1, "maxValue": 14,
                        "unitCode": "DAY"},
    },
}
MAYZING_RETURN = {
    "@type": "MerchantReturnPolicy",
    "applicableCountry": "US",
    "returnPolicyCategory": "https://schema.org/MerchantReturnNotPermitted",
}


def partner_offer_terms(partner):
    """Offer-level merchant terms, scoped to the checkout partner."""
    if partner == "Viralstyle":
        return {"shippingDetails": VIRALSTYLE_SHIP,
                "hasMerchantReturnPolicy": VIRALSTYLE_RETURN}
    return {"shippingDetails": MAYZING_SHIP,
            "hasMerchantReturnPolicy": MAYZING_RETURN}


def merchant_sku(slug):
    """Return a stable, unique SKU within Google's 1–50 character limit."""
    if len(slug) <= 50:
        return slug
    # Keep the readable prefix and append a digest so truncation cannot make
    # two catalogue slugs collide.
    return slug[:41].rstrip("-") + "-" + hashlib.sha1(slug.encode()).hexdigest()[:8]


def partner_ship_badges(partner):
    """Trust-strip badges, scoped to the partner that prints this product."""
    badges = ["Fan-made, unofficial design", "Printed on demand", "No warehouse stock"]
    if partner == "Viralstyle":
        badges.append(f"US shipping from ${VIRALSTYLE_SHIP['shippingRate']['value']}")
        badges.append("30-day misprint replacement")
    else:
        badges.append("Delivery times shown at checkout")
        badges.append("Returns &amp; misprints via the fulfilment partner")
    badges.append("Worldwide delivery")
    ship = '<a class="badge badge-link" href="/shipping/">Shipping &amp; returns policy</a>'
    return "".join(f'<span class="badge">{b}</span>' for b in badges) + ship

# ------------------------------------------------------------------- socials
# Every live brand profile, verified 2026-09-05. The footer used to link a
# single X account (@gridironlocker, 4 followers) while the 94-follower
# @gridironlocker1 - plus Instagram, Threads, Facebook, Pinterest and YouTube -
# got nothing, and the Organization/WebSite sameAs arrays pointed at four
# Viralstyle supplier storefronts instead of our own profiles. One list now
# feeds both, so a profile can never be linked in one place and forgotten in
# the other. TikTok is deliberately absent: the handle is unconfirmed.
SOCIALS = [
    ("X (@gridironlocker)",  "https://x.com/gridironlocker"),
    ("X (@gridironlocker1)", "https://x.com/gridironlocker1"),
    ("Instagram", "https://www.instagram.com/gridironlocker1"),
    ("Threads",   "https://www.threads.net/@gridironlocker1"),
    ("Facebook",  "https://www.facebook.com/GridironLocker/"),
    ("Pinterest", "https://www.pinterest.com/gridironlockergear/"),
    ("YouTube",   "https://www.youtube.com/@Gridironlocker"),
]
# Attribution tag for footer clicks only - never appended to sameAs, which must
# stay canonical for search engines.
SOCIAL_UTM = "?utm_source=site&utm_medium=social"

P = read_json("data", "products_live.json")
COLS = read_json("data", "collections.json")

# Retired designs (players/coaches who left the team). A re-crawl must never
# resurrect a page for one of these slugs, so build_model() skips them outright.
try:
    DELISTED = read_json("data", "delisted.json").get("slugs", {})
except Exception:
    DELISTED = {}

# Cleveland/Browns fulfillment migration (Viralstyle -> Mayzing). The whole
# migration lives in data/ so it survives a re-crawl: dl.py rewrites
# data/products_live.json from the Viralstyle storefront, so anything pinned
# there would be silently reverted on the next refresh.
#   data/mayzing_products.json - the Cleveland catalogue itself: every product
#     live on the Mayzing Browns storefront (title, price, colour, sizes,
#     mockup URLs, checkout URL). build_model() sources the collection from
#     this file instead of data/collections.json, so a Viralstyle re-crawl
#     can never resurrect a Cleveland page.
#   data/fulfillment.json - partner naming plus 'hold': Cleveland designs with
#     no Mayzing equivalent yet, withheld so no page can hand a customer to
#     Viralstyle. As designs are uploaded to Mayzing they leave 'hold'.
# Every other collection is untouched and keeps its crawled Viralstyle URL.
try:
    _FUL = read_json("data", "fulfillment.json")
except Exception:
    _FUL = {}
FUL_DEST = _FUL.get("destinations", {})
FUL_HOLD = set(_FUL.get("hold", []))
FUL_COLLECTION = _FUL.get("collection", "")
FUL_PARTNER = _FUL.get("partner", "Mayzing")

# Every product URL this repository has EVER served, live page or redirect
# stub (slug -> collection key). main() rewrites the file on each build, so it
# only ever grows when new designs launch. retired_slugs() treats it as a
# third source of retired URLs next to delisted.json and the fulfillment hold
# list, which are curated by hand. Why that matters: a Viralstyle re-crawl or
# a fulfilment migration can drop a campaign from the catalogue without
# anybody editing those two files - the page silently disappeared and GitHub
# Pages answered 404 on an indexed, externally linked URL (Google Search
# Console "Not found (404)" wave, 2026-09-20, 27 URLs). With the manifest, a
# once-published slug either keeps its live page or automatically gets a
# redirect stub at the same path, forever.
try:
    PUBLISHED = read_json("data", "published.json").get("slugs", {})
except Exception:
    PUBLISHED = {}

# One-time tombstones for the garment-variant URL scheme
# (/shop/<slug>/<style>/): one page per garment style, live for a few hours on
# 2026-09-05 and reverted the same day (PR #32 + #31). The variant URLs were
# in the sitemap while the scheme was live, so crawlers fetched some of them
# and they have answered 404 ever since - the same never-a-404 invariant
# applies. Hand-maintained like delisted.json (the paths exist in no crawl or
# catalogue file), read on every build so nothing can lose them.
try:
    RETIRED_VARIANTS = read_json("data", "retired-variants.json").get("variants", {})
except Exception:
    RETIRED_VARIANTS = {}

# Mayzing-sourced collections: collection key -> OrderedDict(slug -> product).
# Cleveland already lives in data/mayzing_products.json; Michigan (and any
# future team) is captured the same way so a Viralstyle re-crawl can never
# resurrect a page for that collection. Each file's "products" are the live
# catalogue on that team's Mayzing storefront; build_model() sources the
# collection from the file instead of data/collections.json.
MAYZING_FILES = [
    ("cleveland-browns", "mayzing_products.json"),
    ("michigan", "mayzing_michigan.json"),
]
MAYZING_SOURCES = {}
MAYZING_SOURCE_DATES = {}
for _ckey, _fname in MAYZING_FILES:
    try:
        _mj = read_json("data", _fname)
    except Exception:
        continue
    _prods = _mj.get("products", [])
    if _prods:
        MAYZING_SOURCES[_ckey] = OrderedDict((m["slug"], m) for m in _prods)
        # The Mayzing exports contain a verified collection capture date.  It
        # is a source-data date, not the date on which this repository rebuilds.
        MAYZING_SOURCE_DATES[_ckey] = (
            record_content_date(_mj) or SITEMAP_DATE_FALLBACK
        )

# Prices are set in Mayzing admin, not in this repo, so
# src/scrape_mayzing_prices.py captures the live price of every Browns and
# Michigan product from its own checkout page. The curated product files keep
# the price they were hand-verified at; a captured price wins because it is the
# one the customer is actually charged. Missing file / missing design falls
# back to the record, so an offline build still prices everything.
try:
    _MAYZING_PRICES = read_json("data", "mayzing_prices.json")
    MAYZING_PRICES = _MAYZING_PRICES.get("collections") or {}
    MAYZING_PRICES_CAPTURED = str(_MAYZING_PRICES.get("captured") or "")
except Exception:
    MAYZING_PRICES = {}
    MAYZING_PRICES_CAPTURED = ""


def mayzing_price(ckey, slug, fallback):
    """The live storefront price for one design, or the curated fallback.

    Only a positive USD figure is accepted: a zero/blank capture is a parser
    miss, not a free shirt."""
    rec = (MAYZING_PRICES.get(ckey) or {}).get(slug) or {}
    try:
        value = float(str(rec.get("price_usd") or "").replace(",", ""))
    except (TypeError, ValueError):
        value = 0.0
    if 0 < value < 1000:
        return value
    try:
        return float(fallback)
    except (TypeError, ValueError):
        return 0.0


def product_content_date(ckey, slug, record):
    """Resolve the stable source date for one published product URL.

    Priority is: a date captured on the product record, a verified per-slug
    date in data/content_dates.json, the source catalogue capture date, then
    the documented stable fallback.  The fallback is intentionally not TODAY:
    the Viralstyle crawl has no reliable per-campaign modification timestamp.
    """
    return (record_content_date(record)
            or valid_content_date((SITEMAP_DATES.get("products") or {}).get(slug))
            or MAYZING_SOURCE_DATES.get(ckey)
            or SITEMAP_DATE_FALLBACK)


def collection_content_date(ckey):
    """Resolve a collection's source date without using product build time."""
    return (valid_content_date((SITEMAP_DATES.get("collections") or {}).get(ckey))
            or MAYZING_SOURCE_DATES.get(ckey)
            or SITEMAP_DATE_FALLBACK)


def fulfill_buy(col, slug, default):
    """Checkout URL for one design: the Mayzing override when one exists."""
    entry = FUL_DEST.get(slug) if col == FUL_COLLECTION else None
    return entry["url"] if entry else default

# Effective per-design copy. Hand-written copy lives in src/catalog.py and wins
# over data/facts.json. For any crawled slug with no hand-written entry,
# src/auto_copy.py derives name / art / kw / theme from the campaign's own store
# title plus live trend topics, so a re-crawl can never crash the build.
_FACTS_RAW = read_json("data", "facts.json")
FACTS = dict(_FACTS_RAW)
for ckey in ORDER:
    for entry in COLS.get(ckey, {}).get("products", []):
        slug = entry["slug"]
        if slug in CATALOG or slug in FACTS:
            continue
        FACTS[slug] = auto_copy.derive(slug, P.get(slug) or {}, ckey)
FACTS.update(CATALOG)  # hand-written copy wins

# Unknown themes must never crash the build - fall back to "classic".
_KNOWN_THEMES = {"player", "funny", "playoff", "classic", "retro", "city", "family", "halloween"}
for _f in FACTS.values():
    if isinstance(_f, dict) and _f.get("theme") not in _KNOWN_THEMES:
        _f["theme"] = "classic"

# live trend data produced by src/trends.py (optional - site builds fine without it)
try:
    TRENDS = read_json("data", "trends.json")
except Exception:
    TRENDS = {"generated": None, "collections": {}}
try:
    OVERRIDES = read_json("data", "trend_overrides.json")
except Exception:
    OVERRIDES = {}
try:
    from trends import DESIGN_TOKENS, HOT_MIN, OTHER_TEAMS, enrich, FTI_FORMULA
except ImportError:
    DESIGN_TOKENS = {}
    HOT_MIN = 3
    OTHER_TEAMS = set()
    FTI_FORMULA = "round(100 * entity_mentions / peak_mentions_in_window)"
    def enrich(data):
        return data
DATA_DATE = TRENDS.get("generated") or TODAY
enrich(TRENDS)

# Creator collaborations (data/creators.json). A creator gets a dedicated,
# permanently-addressable collection page (e.g. /michigan/joe/) whose every
# internal link carries ?creator=<ID> and whose visitors are tagged with a
# persistent attribution cookie, so the Viralstyle hand-off on ANY product
# page stays attributable to the creator (see the attribution block in
# assets/app.js). Commission terms live in the same record but are INTERNAL:
# commission.customer_facing=false means the rate never renders on public
# pages - customers see the collaboration, not the affiliate math.
try:
    _CREATORS_DATA = read_json("data", "creators.json")
    CREATORS = _CREATORS_DATA.get("creators", {})
    CREATOR_SOURCE_DATE = (record_content_date(_CREATORS_DATA)
                           or SITEMAP_DATE_FALLBACK)
except Exception:
    CREATORS = {}
    CREATOR_SOURCE_DATE = SITEMAP_DATE_FALLBACK


def creator_items(cre):
    """Resolve a creator's ordered picks from its declared catalogue source.

    Most creator lockers curate the live Gridiron Locker model. A locker may
    instead declare a small, source-backed ``store_catalogue`` when its
    products live on the creator's own partner storefront; those records stay
    creator-scoped and never leak into the public catalogue. A creator can also
    declare ``creator_additions``: a listing-scoped extra that reuses the
    metadata of a live model item but carries its own supplier URL, slug and
    product ID. Those additions appear only in that creator's locker. A locker
    can likewise declare ``exclude_slugs`` to drop a live design from its own
    grid; the design stays in the catalogue, keeps its page and still shows on
    its collection page and in every other locker. Missing or imageless records
    are skipped, and stale picks can never crash a build.

    ``picks`` decide what a visitor sees first; ``order: newest`` drops that
    and shows the catalogue in the collection page's own order instead (the
    Mayzing capture is newest -> oldest). Either way a design that is no longer
    live - delisted on request, retired with its player - simply is not there.
    """
    catalog = cre.get("store_catalogue")
    if isinstance(catalog, dict):
        by_slug = {}
        collection_key = cre.get("collection_key", "michigan")
        for p in catalog.get("products", []):
            slug, image, source_url = p.get("slug"), p.get("image"), p.get("source_url")
            if not (slug and isinstance(image, str) and image.startswith("https://")
                    and isinstance(source_url, str)
                    and source_url.startswith(("https://", "http://"))):
                continue
            try:
                price = float(p["price_usd"])
            except (KeyError, TypeError, ValueError):
                continue
            back = p.get("back")
            if not (isinstance(back, str) and back.startswith("https://")):
                back = image
            by_slug[slug] = dict(
                slug=slug, name=p.get("name") or slug.replace("-", " ").title(),
                art=p.get("art") or p.get("name") or slug,
                theme=p.get("theme", "classic"),
                garment=p.get("garment") or "Apparel", price=price,
                colours=1, styles=[p.get("garment") or "Apparel"],
                sizes_avail=list(p.get("sizes") or []),
                url=source_url, source_url=source_url, buy=source_url,
                gallery=[image] + ([back] if back != image else []),
                front=image, back=back,
                partner=catalog.get("partner", "Mayzing"),
                colour=p.get("colour"), colour_code=p.get("colour_code"),
                kw=[], col=collection_key, external_store=True,
                source_store=catalog.get("url", ""),
                product_id=p.get("product_id", ""),
            )
        out, seen = [], set()
        for slug in cre.get("picks", []):
            if slug in by_slug and slug not in seen:
                seen.add(slug)
                out.append(by_slug[slug])
        return _locker_list(cre, out, by_slug)

    by_slug = {x["slug"]: x for x in MODEL.get(cre.get("collection_key"), [])}
    picks = [s for s in cre.get("picks", []) if s in by_slug]
    # ``order: newest`` makes the locker read like the collection page: the
    # catalogue order it is built in (newest capture first), not picks-first.
    # A locker that is not the whole collection keeps only its picks, still in
    # that catalogue order.
    if str(cre.get("order") or "").strip().lower() == "newest":
        keep = None if cre.get("include_collection") else set(picks)
        out = [item for slug, item in by_slug.items()
               if keep is None or slug in keep]
        return _locker_list(cre, out, by_slug)
    out, seen = [], set()
    for slug in picks:
        if slug in by_slug and slug not in seen:
            seen.add(slug)
            out.append(by_slug[slug])
    # ``include_collection`` appends the rest of the collection after the
    # curated picks, in catalogue order. A locker that says it holds the whole
    # team collection then keeps doing so as designs are added or retired - the
    # picks only decide what a visitor sees first, never what exists.
    if cre.get("include_collection"):
        for slug, item in by_slug.items():
            if slug not in seen:
                seen.add(slug)
                out.append(item)
    return _locker_list(cre, out, by_slug)


def _locker_list(cre, items, by_slug):
    """A locker's final card list: its own listings in, excluded designs out.

    The order of those two steps is the point. ``creator_additions`` are placed
    beside the design each one clones FIRST and ``exclude_slugs`` is applied to
    the result, so a listing that clones a design this locker no longer shows
    inherits the slot the exclusion frees: the show's Victory Monday listing
    renders exactly where the original Victory Monday card sat, rather than
    falling to the end of the grid.
    """
    return _without_excluded(cre, _with_creator_additions(cre, items, by_slug))


def _without_excluded(cre, items):
    """Drop the live designs a locker declares it does not show.

    ``exclude_slugs`` is locker-scoped in exactly the same way
    ``creator_additions`` is: it changes what THIS creator's page renders and
    nothing else. An excluded design stays in ``build.ALL``, keeps its own
    ``/shop/<slug>/`` page, its sitemap entry and its collection-page card, and
    still appears in every other creator's locker. Two cards for one artwork in
    one locker is a merchandising choice rather than a catalogue fact, so the
    choice belongs in that locker's own record.
    """
    excluded = {str(s).strip() for s in cre.get("exclude_slugs", []) or []}
    excluded.discard("")
    if not excluded:
        return items
    return [item for item in items
            if str(item.get("slug") or "") not in excluded]


def _with_creator_additions(cre, items, by_slug):
    """Insert creator-scoped supplier listings beside their source design.

    ``creator_additions`` does not add a product to the shared catalogue: a
    row clones display details from a live item and can override listing
    metadata and apparel variants. A source item must exist and the URL must
    stay on the same supplier, so stale or malformed entries are ignored.

    Supplier URLs are listing-scoped by default: the path must match the row's
    slug and carry the row's ``product_id`` as ``productId``. A row can declare
    ``url_path`` when its supplier link uses a different path or intentionally
    omits ``productId``; that path is matched exactly, while the product ID
    remains in the row's metadata. An undeclared or misspelt path is rejected.
    """
    additions = {}
    used = {str(item.get("slug") or "") for item in items}
    for row in cre.get("creator_additions", []) or []:
        if not isinstance(row, dict):
            continue
        slug = str(row.get("slug") or "").strip()
        source_slug = str(row.get("source_slug") or "").strip()
        product_id = str(row.get("product_id") or "").strip()
        buy_url = str(row.get("buy_url") or "").strip()
        source = by_slug.get(source_slug)
        if not slug or slug in used or not source or not product_id or not buy_url:
            continue
        parsed = urlsplit(buy_url)
        source_url = str(source.get("buy") or source.get("source_url") or "")
        source_host = urlsplit(source_url).netloc
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        # Listing-scoped by default: the URL path is this row's own slug and it
        # carries the row's product ID. An explicit ``url_path`` opts out of that
        # default for a supplier storefront route or a product link that omits
        # productId; the path is still matched exactly, so the declaration cannot
        # let an undeclared or misspelt URL through.
        declared_url_path = str(row.get("url_path") or "").strip()
        url_path = declared_url_path or slug
        listing_scoped = not bool(declared_url_path)
        if (parsed.scheme != "https" or not source_host or parsed.netloc != source_host
                or parsed.path.rstrip("/").rsplit("/", 1)[-1] != url_path
                or (listing_scoped and query.get("productId") != product_id)):
            continue
        item = dict(source)
        overrides = row.get("item")
        if isinstance(overrides, dict):
            for key in ("name", "art", "theme", "garment", "price", "colours",
                        "styles", "sizes_avail", "colour", "colour_code", "front",
                        "back", "gallery", "kw", "features", "trend"):
                if key in overrides:
                    item[key] = overrides[key]
        item.update(slug=slug, url=f"/shop/{slug}/", buy=buy_url,
                    source_url=buy_url, product_id=product_id)
        apparel = row.get("apparel")
        if isinstance(apparel, dict):
            item["creator_apparel"] = apparel
        after_slug = str(row.get("after_slug") or source_slug)
        additions.setdefault(after_slug, []).append(item)
        used.add(slug)

    if not additions:
        return items
    out = []
    for item in items:
        out.append(item)
        out.extend(additions.pop(str(item.get("slug") or ""), []))
    for remaining in additions.values():
        out.extend(remaining)
    return out


def supplier_host(items):
    """The shop host a locker's cards hand off to (the Mayzing storefront)."""
    for it in items:
        source = it.get("buy") or it.get("source_url") or ""
        if isinstance(source, str) and source.startswith(("http://", "https://")):
            return urlsplit(source).netloc
    return ""


def store_href(it, track="", medium="product_card"):
    """Where a product card opens: the shop that actually takes the order.

    A card is a shop window, not a detour. A tap goes straight to the product
    page that sells the piece - the Mayzing storefront for the Browns and
    Michigan campaigns, the partner shop for the older ones - carrying the
    attribution so the visit is counted. The local ``/shop/<slug>/`` record
    stays online as the design's reference page (structured data, sitemap,
    links that already point at it), but no grid, rail, guide or search result
    routes a shopper through it any more.

    Falls back to the local record only when a design carries no supplier link
    at all: a card is never a dead end.
    """
    src = str(it.get("buy") or it.get("source_url") or "")
    if not src.startswith(("http://", "https://")):
        return it.get("url") or ""
    parsed = urlsplit(src)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.setdefault("utm_medium", medium)
    if track:
        query.setdefault("creator", track)
        query.setdefault("utm_source", "creator")
        query.setdefault("utm_campaign", f"creator-{track}")
    else:
        query.setdefault("utm_source", "site")
        if it.get("col"):
            query.setdefault("utm_campaign", str(it["col"]))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path,
                       urlencode(query), parsed.fragment))


def creator_item_href(it, track):
    """Where a creator's card opens: the shop's product page, creator-tagged.

    A creator locker never hands the visitor to this site's own /shop/ page.
    It goes straight to the product page of the shop that prints and ships the
    order - the Mayzing storefront, the same destination the local product
    page's own Shop Now button uses - so choosing a design is one tap from the
    size chart, the colour and the checkout.

    The link carries ?creator=<ID> + UTM so the order stays attributed to the
    creator, and the card opens it in a new tab so the locker stays behind it.
    Falls back to the record's own supplier URL, and to the local PDP only when
    a record carries no supplier link at all: a card is never a dead end.
    """
    if not (it.get("buy") or it.get("source_url")):
        return f"/shop/{it['slug']}/?creator={track}"
    return store_href(it, track, medium="referral")


def creators_by_collection(ckey):
    """Every creator whose page belongs to this collection (cross-links).

    A collection can host more than one collaboration (the Browns collection
    carries Crystal Marie's locker and Amber's), so the collection page links
    all of them - not just whichever happens to sit first in the data file.
    """
    return [cre for cre in CREATORS.values() if cre.get("collection_key") == ckey]


def creator_by_collection(ckey):
    """First creator whose page belongs to this collection (single-link cases)."""
    found = creators_by_collection(ckey)
    return found[0] if found else None


def creator_page_meta(cre):
    """One-line public description of a creator page (feed / llms.txt)."""
    c = COLLECTIONS[cre.get("collection_key", "michigan")]
    catalog = cre.get("store_catalogue") or {}
    if catalog:
        count = len(catalog.get("products", []))
        return (f"A {c['short']} apparel collection selected with {cre['display_name']} - "
                f"{count} designs with product options on {catalog.get('name', 'the creator store')}.")
    return (f"A {c['short']} collection selected with {cre['display_name']} - "
            f"hand-picked designs, printed on demand and shipped worldwide.")


def auto_trend(ckey, slug, blob):
    """Trending decided from live headline volume, with manual override."""
    if slug in OVERRIDES:
        return OVERRIDES[slug]
    ent = None
    for tok in sorted(DESIGN_TOKENS.get(ckey, {}), key=len, reverse=True):
        if tok in blob:
            ent = DESIGN_TOKENS[ckey][tok]
            break
    if not ent:
        return ""
    counts = TRENDS.get("collections", {}).get(ckey, {}).get("entity_mentions", {})
    if ent not in counts:
        return ""
    n = counts[ent]
    if n >= HOT_MIN:
        return "hot"
    if n <= 0:
        return "throwback"
    return ""


def headline_block(ckey, limit=5):
    c = TRENDS.get("collections", {}).get(ckey)
    if not c or not c.get("headlines"):
        return ""
    lis = ""
    for h in c["headlines"][:limit]:
        src = f' <span class="muted">({esc(h["source"])})</span>' if h.get("source") else ""
        lis += (f'<li><a href="{esc(h["url"])}" target="_blank" rel="nofollow noopener">'
                f'{esc(clean_headline(h["title"]))}</a>{src}</li>')
    return (f'<div class="newsbox"><h3>Latest {esc(COLLECTIONS[ckey]["short"])} headlines</h3>'
            f'<ul class="news">{lis}</ul>'
            f'<p class="muted" style="font-size:.76rem;margin:10px 0 0">Headlines updated '
            f'{esc(DATA_DATE)} from public news feeds. Linked stories belong to their publishers; '
            f'we are not affiliated with them.</p></div>')

_NICE_NAMES = {
    "jj mccarthy": "J.J. McCarthy",
    "ceedee lamb": "CeeDee Lamb",
    "dak prescott": "Dak Prescott",
    "shedeur sanders": "Shedeur Sanders",
    "deshaun watson": "Deshaun Watson",
    "bryce underwood": "Bryce Underwood",
    "kyle whittingham": "Kyle Whittingham",
    "jordan love": "Jordan Love",
    "josh jacobs": "Josh Jacobs",
    "matt lafleur": "Matt LaFleur",
    "micah parsons": "Micah Parsons",
}


def pretty_name(name):
    key = str(name or "").strip().lower()
    if key in _NICE_NAMES:
        return _NICE_NAMES[key]
    return " ".join(w.upper() if w in ("jj", "qb", "qb1") else w.title()
                    for w in key.replace("-", " ").split())


def clean_headline(t):
    """Trim a news headline to its first complete sentence.

    Google News occasionally appends a truncated snippet to a title
    (e.g. "...to QB Taylen Green? The surprise of camp re-signed to the
    practic..."). Keep the first sentence so the page never shows a mid-word
    cut; fall back to a word-boundary cut for over-long titles. Common title
    abbreviations such as ``vs.`` and ``No.`` are not sentence endings.
    """
    t = (t or "").strip()
    if not t:
        return t
    abbreviations = re.compile(
        r"(?:\bvs|\bv|\bno|\bmr|\bmrs|\bms|\bdr|\bprof|\bst|\bjr|\bsr|\bu\.s|\be\.g|\bi\.e)\.$",
        re.IGNORECASE,
    )
    for m in re.finditer(r"[.!?]\s", t):
        head = t[:m.start() + 1].strip()
        if abbreviations.search(head):
            continue
        if len(head) >= 24:
            return head
        break
    if len(t) > 110:
        cut = t[:110].rsplit(" ", 1)[0].rstrip(" ,-")
        return cut + "\u2026"
    return t


def entity_for_product(ckey, slug, blob):
    for tok in sorted(DESIGN_TOKENS.get(ckey, {}), key=len, reverse=True):
        if tok in blob:
            return DESIGN_TOKENS[ckey][tok]
    return None


def products_for_entity(ckey, entity, limit=3):
    toks = [t for t, e in DESIGN_TOKENS.get(ckey, {}).items() if e == entity]
    if not toks:
        return []
    out = []
    for it in MODEL.get(ckey, []):
        blob = (it["name"] + " " + it["art"]).lower()
        if any(tok in blob for tok in toks):
            out.append(it)
        if len(out) >= limit:
            break
    return out


def _retired_people():
    """Names data/people.json has flagged throwback (traded, released, replaced).

    Its rule is that they must not be promoted or mentioned; a scored row on a
    public leaderboard is a mention. They score 0 in the window anyway, so
    filtering loses no signal - the retirement itself is still explained in each
    collection's legacy_note prose."""
    try:
        d = read_json("data", "people.json")
    except Exception:
        return set()
    return {p["name"].lower() for p in d.get("people", [])
            if p.get("status") != "current"}


def fti_rows(ckey=None):
    rows = (TRENDS.get("fan_trend_index") or {}).get("rows") or []
    retired = _retired_people()
    rows = [r for r in rows if (r.get("name") or "").lower() not in retired]
    if ckey:
        rows = [r for r in rows if r.get("collection") == ckey]
    return rows


def fti_block(ckey=None, limit=8, heading=None, level=3):
    """Compact Fan Trend Index leaderboard used on collection / season pages.

    ``level`` exists because heading order is an accessibility contract (WCAG
    1.3.1): on /2026-season/ and /fan-trend-index/ this block is the FIRST
    heading after the h1, so it must be an h2 - the old hard-coded h3 produced
    an h1->h3 jump on both pages."""
    rows = fti_rows(ckey)[:limit]
    if not rows:
        return ""
    peak = (TRENDS.get("fan_trend_index") or {}).get("peak_mentions") or 0
    lis = ""
    for r in rows:
        name = pretty_name(r["name"])
        shop = products_for_entity(r.get("collection") or ckey, r["name"], 1)
        href = shop[0]["url"] if shop else "/fan-trend-index/"
        gap = ' <span class="fti-gap">no design yet</span>' if r.get("gap") else ""
        st = esc(r.get("status") or "")
        lis += (f'<a class="fti-row" href="{href}">'
                f'<span class="fti-name">{esc(name)}</span>'
                f'<span class="fti-bar"><i style="width:{int(r["index"])}%"></i></span>'
                f'<span class="fti-score">{int(r["index"])}</span>'
                f'<span class="fti-meta">{int(r["mentions"])} mentions · {st}{gap}</span>'
                f'</a>')
    title = heading or ("Fan Trend Index" if not ckey else
                        f'{esc(COLLECTIONS[ckey]["short"])} Fan Trend Index')
    return (f'<div class="ftibox"><div class="ftibox-head">'
            f'<h{level}>{title}</h{level}>'
            f'<a class="link" href="/fan-trend-index/">Full index &rarr;</a></div>'
            f'<p class="muted" style="font-size:.76rem;margin:0 0 12px">0-100 vs the hottest '
            f'name in the last {(TRENDS.get("fan_trend_index") or {}).get("window_days", 10)}-day '
            f'headline window (peak {peak} mentions).</p>'
            f'<div class="fti-board">{lis}</div></div>')


def moments_block(ckey=None, entity=None, limit=5):
    """Headlines that name a tracked player/coach, with shop chips."""
    if ckey:
        moments = (TRENDS.get("collections", {}).get(ckey, {}) or {}).get("moments") or []
    else:
        moments = TRENDS.get("moments") or []
    if entity:
        moments = [m for m in moments if entity in (m.get("entities") or [])]
    moments = moments[:limit]
    if not moments:
        return ""
    lis = ""
    for m in moments:
        who = "".join(
            f'<span class="who">{esc(pretty_name(e))}</span>' for e in (m.get("entities") or []))
        src = f'<span class="muted">{esc(m["source"])}</span>' if m.get("source") else ""
        shop_html = ""
        seen = set()
        for e in (m.get("entities") or [])[:2]:
            if e in seen:
                continue
            seen.add(e)
            picks = products_for_entity(m.get("collection") or ckey, e, 1)
            if picks:
                shop_html += (f'<a class="moment-shop" href="{esc(store_href(picks[0]))}">Shop '
                              f'{esc(pretty_name(e))} &rarr;</a>')
            elif e:
                shop_html += '<span class="fti-gap">no design in the locker yet</span>'
        lis += (f'<li class="moment"><div class="moment-who">{who}</div>'
                f'<a href="{esc(m.get("url") or "#")}" target="_blank" rel="nofollow noopener">'
                f'{esc(clean_headline(m.get("title") or ""))}</a> {src}{shop_html}</li>')
    label = "Live player moments"
    if entity:
        label = f'Live {esc(pretty_name(entity))} moments'
    elif ckey:
        label = f'Live {esc(COLLECTIONS[ckey]["short"])} player moments'
    return (f'<div class="newsbox momentsbox"><h3>{label}</h3>'
            f'<ul class="moments">{lis}</ul>'
            f'<p class="muted" style="font-size:.76rem;margin:10px 0 0">Moments are public headlines '
            f'that name a player or coach we follow. Updated {esc(DATA_DATE)}. '
            f'Stories belong to their publishers; we are not affiliated with them.</p></div>')


FTI_STRIP_LIMIT = 4      # homepage strip: one compact row of four names
FTI_COLLECTION_LIMIT = 3  # per-collection panel: at most three rows


def fti_strip(limit=FTI_STRIP_LIMIT):
    """Homepage teaser: a compact strip of the top names on the Fan Trend Index.

    Four entries only - the full leaderboard lives on /fan-trend-index/.
    """
    rows = fti_rows()[:limit]
    if not rows:
        return ""
    cells = ""
    for i, r in enumerate(rows, 1):
        ckey = r.get("collection")
        tv = theme_vars(ckey) if ckey in COLLECTIONS else ""
        shop = products_for_entity(ckey, r["name"], 1)
        href = shop[0]["url"] if shop else "/fan-trend-index/"
        team = esc(COLLECTIONS[ckey]["short"]) if ckey in COLLECTIONS else ""
        cells += (f'<a class="fti-chip" style="{tv}" href="{href}">'
                  f'<b>#{i} · {int(r["index"])}</b>'
                  f'<span>{esc(pretty_name(r["name"]))}</span>'
                  f'<em>{team}</em></a>')
    return (f'<section class="ftisec"><div class="wrap">'
            f'<div class="sechead reveal"><div>'
            f'<span class="eyebrow"><span class="dot"></span> Live · updated {esc(DATA_DATE)}</span>'
            f'<h2>Fan <span class="accentword">Trend Index</span></h2>'
            f'<p>Who the headlines are actually about, scored 0-100 against the hottest name '
            f'in our four fanbases.</p></div>'
            f'<a class="link" href="/fan-trend-index/">Full index &rarr;</a></div>'
            f'<div class="fti-chips">{cells}</div>'
            f'</div></section>')



SIZES = ["S", "M", "L", "XL", "2XL", "3XL"]

# Shopper-facing style filters: the design themes that actually map to a
# purchase intent. "classic" is the catch-all for the untagged majority, so
# it is not offered as a filter - choosing no style filter means all styles.
SHOP_STYLE_CHIPS = [("player", "Player designs"), ("funny", "Funny"),
                    ("retro", "Vintage"), ("family", "Gift")]
URLS = []  # (loc, priority, changefreq)


def esc(s):
    # 2026-12-02: visible copy never carries em/en dashes (user style rule) -
    # normalize here so every escaped string is covered, including headlines
    # and sources pulled from external feeds.
    s = str(s).replace("\u2014", " - ").replace("\u2013", "-")
    return html.escape(s, quote=True)


def write(path, content):
    full = os.path.join(SITE, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    # 2026-12-02: user style rule: no em/en dashes on the site. En-dashes
    # become bare hyphens (ranges keep their shape, 0-100); em-dashes and
    # their &mdash; entity become " - ". This must NOT match an ordinary
    # " - " or copied sources (style.css comments) stop being byte-identical.
    content = content.replace("\u2013", "-")
    content = re.sub(r"\s*(?:&mdash;|\u2014)\s*", " - ", content)
    # Every page the build emits goes through here, so this one leaked a handle
    # per page (206 per build) until GC collected it.
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(content)


def slugify(s):
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return re.sub(r"-+", "-", s)


# ---------------------------------------------------------------- build model
def mayzing_item(m, ckey):
    """One catalogue item from a data/mayzing_products.json entry.

    Mirrors the Viralstyle item dict built in build_model() so every renderer
    (cards, collection grid, product pages, search, schema, sitemap) stays
    source-agnostic. The variant story is intentionally different from the old
    Viralstyle pages: a Mayzing product is sold in ONE garment style and ONE
    colourway at a fixed price, so styles/colours carry exactly that - pages
    must never advertise a choice the checkout cannot make. Mockups stay
    hot-linked from the Mayzing CDN as a temporary fallback until dl.py learns
    to localise them, same as a freshly added Viralstyle campaign.
    """
    f = FACTS[m["slug"]]
    col = COLLECTIONS[ckey]
    img = OrderedDict(
        (t, u) for t, u in (m.get("img") or {}).items()
        if isinstance(u, str) and u.startswith("https://"))
    if not img:
        return None
    if "front" not in img:
        img["front"] = next(iter(img.values()))
    styles = [s for s in [m.get("garment")] if s]
    name = f["name"]
    garment = _c.garment_of(f, name, styles)
    # The Mayzing file is a hand-verified source of truth, so its size run is
    # passed through as-is (Gildan 5000 genuinely sells S-5XL). Non-apparel
    # products do not have apparel sizes; keep their option text garment-aware.
    raw_sizes = [s for s in (m.get("sizes") or SIZES)] or list(SIZES)
    sizes_avail = [] if garment in ("Mug", "Phone Case", "Beanie") else raw_sizes
    colours = max(1, sum(1 for k in img if k.startswith("c")))
    price = mayzing_price(ckey, m["slug"], m["price_usd"])
    gal = [img["front"]] + ([img["back"]] if "back" in img else [])
    gal += [v for k, v in img.items() if k.startswith("c")]
    blob = (name + " " + f["art"]).lower()
    trend = auto_trend(ckey, m["slug"], blob)
    return dict(trend=trend,
        slug=m["slug"], name=name, art=f["art"], theme=f.get("theme", "classic"),
        garment=garment, price=price, colours=colours,
        styles=styles, sizes_avail=sizes_avail, url=f"/shop/{m['slug']}/",
        gallery=gal, front=img["front"],
        back=img.get("back", img["front"]),
        buy=m["checkout_url"],
        partner=partner_of(ckey),
        colour=m.get("colour_name"),
        kw=_l.keywords(f, col, _c.garment_of(f, name, styles), name), col=ckey,
        features=m.get("features") or "",
        # Keep this on the model so product HTML, sitemap.xml and the image
        # sitemap all use the same source-date decision.
        lastmod=product_content_date(ckey, m["slug"], m),
    )


def build_model():
    items = OrderedDict()
    for ckey in ORDER:
        col = COLLECTIONS[ckey]
        col["key"] = ckey
        lst = []
        if ckey in MAYZING_SOURCES:
            # Cleveland/Browns + Michigan: the catalogue IS the Mayzing
            # storefront file. data/collections.json no longer lists these
            # products, so a re-crawl cannot resurrect a Viralstyle page for
            # this collection.
            for slug, m in MAYZING_SOURCES[ckey].items():
                if slug in DELISTED:
                    continue
                it = mayzing_item(m, ckey)
                if it:
                    lst.append(it)
            items[ckey] = lst
            continue
        for entry in COLS[ckey]["products"]:
            slug = entry["slug"]
            if slug in DELISTED or slug in FUL_HOLD:
                continue
            if slug not in P:
                continue
            p, f = P[slug], FACTS[slug]
            # A crawled product with no images is skipped - there is nothing to show.
            # Keep only images that actually ship in site/ - a failed dl.py pass
            # must never put broken <img> tags (gallery thumbs, colourway swatches,
            # style-chip previews) on a product page. When dl.py later downloads
            # the real swatches they automatically rejoin the gallery on the next
            # build, so this guard is self-healing in the refresh workflow.
            img = p.get("img") or {}
            img = OrderedDict(
                (t, f) for t, f in img.items()
                if isinstance(f, str) and (
                    (f.startswith("/") and os.path.isfile(os.path.join(SITE, f.lstrip("/"))))
                    # A newly added campaign may have valid Viralstyle assets
                    # before the local image downloader has run successfully.
                    # Keep those remote assets as a temporary fallback.
                    or f.startswith("https://assets.viralstyle.com/")
                ))
            if not img:
                continue
            if "front" not in img:
                # front never downloaded but another mockup exists - feature it
                img["front"] = next(iter(img.values()))
            styles = [s for s in p.get("styles", []) if s]
            name = f["name"]
            garment = _c.garment_of(f, name, styles)
            # Sizes actually offered by the campaign (captured by the scraper /
            # replay); fall back to the store-wide S-3XL range. A campaign that
            # stops at 2XL must not offer 3XL on the product page. Mugs, phone
            # cases and beanies have no apparel size run.
            raw_sizes = [s for s in (p.get("sizes") or SIZES) if s in SIZES] or list(SIZES)
            sizes_avail = [] if garment in ("Mug", "Phone Case", "Beanie") else raw_sizes
            colours = max(1, sum(1 for k in img if k.startswith("c")))
            price = float(p["price_usd"])
            url = f"/shop/{slug}/"
            gal = [img["front"]] + ([img["back"]] if "back" in img else [])
            gal += [v for k, v in img.items() if k.startswith("c")]
            blob = (name + " " + f["art"]).lower()
            trend = auto_trend(ckey, slug, blob)
            lst.append(dict(trend=trend,
                slug=slug, name=name, art=f["art"], theme=f.get("theme", "classic"),
                garment=garment, price=price, colours=colours,
                styles=styles, sizes_avail=sizes_avail, url=url, gallery=gal, front=img["front"],
                back=img.get("back", img["front"]),
                buy=fulfill_buy(ckey, slug, p["url"]),
                partner=partner_of(ckey),
                kw=_l.keywords(f, col, garment, name), col=ckey,
                features=p.get("features") or "",
                # The crawl record has no reliable per-campaign timestamp in
                # most cases; product_content_date() therefore uses the
                # verified manifest or stable fallback rather than TODAY.
                lastmod=product_content_date(ckey, slug, p),
            ))
        items[ckey] = lst
    return items


MODEL = build_model()

# ── keyword-era naming (client brief 2026-10-29) ────────────────────────────
# The SEO keyword map carries researched, keyword-led listing titles. Fold
# them into the model BEFORE the duplicate-name handling below so PDP names,
# title tags and search-index entries ship the rewrite. Keep every raw
# `name` identical to the store listing name.
try:
    import json as _kwjson
    _kw_path = __import__("pathlib").Path(__file__).resolve().parent.parent / "data" / "seo" / "product_keywords.json"
    _KW_MAP = _kwjson.loads(_kw_path.read_text(encoding="utf-8")) if _kw_path.exists() else {}
except Exception:  # first-run before seo_engine.keywords generates the map
    _KW_MAP = {}

for _items in MODEL.values():
    if not isinstance(_items, list):
        continue
    for _it in _items:
        if not isinstance(_it, dict) or "slug" not in _it:
            continue
        _e = _KW_MAP.get(_it["slug"])
        if _e and _e.get("listing_title"):
            _it["name"] = _e["listing_title"]


# 2026-10-29 SEO rewrite (KEYWORD-RESEARCH-2026-10-29.md): every live product
# takes its researched listing title from data/seo/product_keywords.json so
# cards, H1s, feeds and schema all agree. Raw data files keep partner-verbatim
# names; this map is the storefront naming layer.
for _items in MODEL.values():
    for _it in _items:
        _it["name"] = _l.listing_title(_it["slug"], _it["name"],
                                       _it.get("col"), _it.get("garment"))
ALL = [x for v in MODEL.values() for x in v]
# Every design carries the address its CARDS use (the store's product page)
# next to the address its own record uses (``url``, the /shop/ page that stays
# online for search and structured data). Two addresses, one decision point.
for _list in MODEL.values():
    for _it in _list:
        _it["card_url"] = store_href(_it)
# Canonical product-path -> source date.  This map is deliberately independent
# of URLS: it lets the sitemap writer emit the exact same value for a product
# even when page generation order changes.
PRODUCT_LASTMODS = {it["url"]: it["lastmod"] for it in ALL}

# ----------------------------------------------------- catalogue facts
# ONE SOURCE OF TRUTH for every number the site prints. Homepage count,
# collection counts, nav counts, footer statements, SEO copy, llms.txt, the
# season hub and the trending rails all read these; nothing downstream may
# type a catalogue number by hand. Add or retire a product in data/ and every
# page moves on the next build - there is no page left to forget.
N_DESIGNS = len(ALL)
N_COLLECTIONS = len(ORDER)
COLLECTION_COUNTS = OrderedDict((k, len(v)) for k, v in MODEL.items())

# Size range, likewise derived: the Mayzing Gildan 5000 blanks sell S-5XL
# while the crawled Viralstyle campaigns stop at 3XL, so a hard-coded
# "S-3XL" sitewide understates what a third of the catalogue actually offers.
_SIZE_ORDER = ["XS", "S", "M", "L", "XL", "2XL", "3XL", "4XL", "5XL", "6XL"]
_offered = [s for it in ALL for s in it["sizes_avail"]]
SIZE_RUN = [s for s in _SIZE_ORDER if s in set(_offered)] or list(SIZES)
SIZE_RANGE = f"{SIZE_RUN[0]}-{SIZE_RUN[-1]}"          # "S-5XL"
SIZE_RANGE_TO = f"{SIZE_RUN[0]} to {SIZE_RUN[-1]}"    # "S to 5XL"
SIZE_RANGE_EN = SIZE_RANGE.replace("-", "-")    # typographic form
SIZE_COUNT = len(SIZE_RUN)

# Flat garment measurements, in inches: (chest width, body length, neck,
# sleeve). One table feeds the per-product chart on every product page AND
# the /size-guide/ tables, so a page can never promise a size the chart does
# not show. The S-3XL block is the Gildan heavy-cotton run this store has
# always published; 4XL and 5XL extend it on the same +2" chest / +1" body
# progression because the Mayzing Gildan 5000 blanks genuinely sell up to 5XL.
SIZE_CHART = OrderedDict([
    ("S",   (18, 28, '17"',   '8"')),
    ("M",   (20, 29, '17.5"', '8.2"')),
    ("L",   (22, 30, '18"',   '9"')),
    ("XL",  (24, 31, '19"',   '9.5"')),
    ("2XL", (26, 32, '20"',   '10"')),
    ("3XL", (28, 33, '21"',   '10.5"')),
    ("4XL", (30, 34, '22"',   '11"')),
    ("5XL", (32, 35, '23"',   '11.5"')),
])
# Sizes the catalogue actually offers, in table order.
CHART_SIZES = [s for s in SIZE_CHART if s in SIZE_RUN] or list(SIZE_CHART)
# "18, 20, 22, 24, 26, 28, 30, 32" - the chest progression, written out.
CHEST_RUN = ", ".join(str(SIZE_CHART[s][0]) for s in CHART_SIZES)

# Duplicate H1s (e.g. two distinct products both titled "Cle Browns") must
# keep their verbatim H1s but have unique SERP titles / meta descriptions.
# _DUP_NAMES is the set of names that appear more than once across the live
# catalogue; when a product's name is in that set we qualify its SEO title
# and meta description with " - <colour>" so
# test_titles_and_metas_are_unique_per_product stays green while H1s stay
# verbatim per the Mayzing storefront.
from collections import Counter as _Counter
_name_counts = _Counter(it["name"] for it in ALL)
_DUP_NAMES = {name for name, c in _name_counts.items() if c > 1}

# Homepage per-team section order ONLY: the priority teams (Cleveland, then
# Michigan) lead every homepage rail - Shop The Locker's round-robin lanes and
# the per-team sections both read this. The remaining collections follow by
# next kickoff (NEXT_GAME, computed at import), ORDER breaking ties. Everything
# else - hero slider, "Shop By Team" grid, schema, nav, footer, /collections/
# index, sitemap, data files, product cross-links - follows the fixed ORDER in
# collections_data.py.
HOMEPAGE_ORDER = [k for k in ORDER if k in PRIORITY_TEAMS] + sorted(
    (k for k in ORDER if k not in PRIORITY_TEAMS),
    key=lambda k: (NEXT_GAME.get(k) or "9999", ORDER.index(k)))

# ---------------------------------------------------------------- SEO Engine overrides
# data/seo/overrides.json is written by `python3 -m seo_engine apply --commit`.
# Keys are URL paths ("/shop/slug/", "/michigan-wolverines-shirts/"). Supported
# fields: title, meta_description, og_title, og_description. Empty/missing file
# is a no-op — the generated defaults win. Never hand-edit site/; change the
# override and rebuild. See seo_engine/README.md.
try:
    _SEO_OVERRIDES_DOC = read_json("data", "seo", "overrides.json")
except Exception:
    _SEO_OVERRIDES_DOC = {}
_SEO_OVERRIDES = dict(_SEO_OVERRIDES_DOC.get("pages") or {})


def seo_overrides_for(path):
    """Return the SEO Engine override dict for a URL path, or {}."""
    if not path:
        return {}
    if not path.startswith("/"):
        path = "/" + path
    if not path.endswith("/") and not path.endswith(".html"):
        path = path + "/"
    return dict(_SEO_OVERRIDES.get(path) or {})


# ---------------------------------------------------------------- chrome
def theme_vars(ckey):
    """Collection accent tokens with shared CTA colors.

    Returned as a bare `--x:y;...` string so the same tokens can be dropped
    either at :root (a page that belongs to exactly one collection) or inline
    on a single element (a shared page listing several collections). Team
    identity stays in the accent tokens; CTA colors are the same everywhere.
    """
    c = COLLECTIONS[ckey]
    return (f"--ca:{c['accent']};--ca-ink:{c['accent_ink']};"
            f"--ca-tint:{c['accent_tint']};--ca-2:{c['accent2']};"
            f"--btn:{CTA};--btn-h:{CTA_HOVER};--accent:{c['accent']}")


def head(title, desc, path, image=None, schema=None, keywords=None, col=None,
         noindex=False, body_attrs="", extra_head=""):
    """<head> for one page. ``extra_head`` is raw markup for the ONE page that
    asked for it (currently the Google Fonts <link> on a ``theme == "girly"``
    creator page) and defaults to "" so every other page's head is unchanged.
    Fonts arrive here rather than as an @import in src/style.css: that file is
    one stylesheet, an @import is only honoured before any other rule, and the
    girly block is appended mid-file - so a browser would silently drop it.
    """
    canon = abs_url(path)
    # SEO Engine overrides (data/seo/overrides.json) win over generated defaults
    # for title / description / og_* only. Canonical, robots, schema and H1 are
    # intentionally not overridable here — those need a PR / human decision.
    _ovr = seo_overrides_for(path)
    if _ovr.get("title"):
        title = _ovr["title"]
    if _ovr.get("meta_description"):
        desc = _ovr["meta_description"]
    og_title = _ovr.get("og_title") or title
    og_desc = _ovr.get("og_description") or desc
    # The 404 page is served (with a 200 on GitHub Pages) for every mistyped or
    # stale URL under the domain, so an "index,follow" 404 invites Google to
    # index unlimited not-found URLs as duplicates of one another. It is the
    # one page that must stay out of the index.
    robots = ("noindex,follow" if noindex
              else "index,follow,max-image-preview:large,max-snippet:-1")
    img = abs_url(image or "/img/hero-home.jpg?v=5")
    kw = f'<meta name="keywords" content="{esc(", ".join(keywords[:14]))}">' if keywords else ""
    # A page that belongs to one collection wears that collection's tokens at
    # :root, so its chips and rules are team-coloured while CTAs stay teal.
    # Shared pages keep neutral accents and colour individual elements.
    acc = f"<style>:root{{{theme_vars(col)}}}</style>" if col else ""

    rendered_title = html.unescape(title)
    if len(rendered_title) > 60 and title.endswith(f" | {BRAND}"):
        candidate = title[:-len(f" | {BRAND}")]
        if len(html.unescape(candidate)) <= 60:
            title = candidate
            # Keep og/twitter in lockstep when we only shortened the SERP title
            # and the override did not supply a dedicated og_title.
            if not _ovr.get("og_title"):
                og_title = title

    schemas = list(schema or [])
    has_org = any(isinstance(s, dict) and s.get("@type") == "Organization" for s in schemas)
    has_site = any(isinstance(s, dict) and s.get("@type") == "WebSite" for s in schemas)
    if not has_org:
        schemas.append({
            "@context": "https://schema.org",
            "@type": "Organization",
            "name": BRAND,
            "url": DOMAIN,
            "logo": DOMAIN + "/img/favicon.svg",
            "sameAs": [u for _, u in SOCIALS],
        })
    if not has_site:
        schemas.append({
            "@context": "https://schema.org",
            "@type": "WebSite",
            "name": BRAND,
            "url": DOMAIN,
            "potentialAction": {
                "@type": "SearchAction",
                # Real endpoint: the /search/ catalogue page pre-applies ?q=
                # (see page_search + the app.js filter). Every page of the
                # site carries this, so the advertised search must work
                # sitewide and never 404.
                "target": DOMAIN + "/search/?q={search_term_string}",
                "query-input": "required name=search_term_string",
            },
        })

    sc = ""
    for s in schemas:
        sc += '<script type="application/ld+json">' + json.dumps(s, separators=(",", ":")) + "</script>"
    # data-root: the site-root prefix for THIS page's depth ("./", "../",
    # "../../"). The global search dropdown and /search/ deep links are built
    # at runtime from the JSON index with root-absolute paths, so the browser
    # needs the same prefix relativise() uses for static links. This is what
    # keeps search working on a GitHub Pages project URL, not just the custom
    # domain.
    #
    # 404.html is the exception: the host serves it for ANY missing path, at
    # ANY depth, so a relative prefix would resolve the search index and every
    # suggestion against the missing URL ("/shop/<dead>/assets/..."). It keeps
    # the absolute root, matching the root-absolute links relativise() leaves
    # in place for the same reason.
    if path.endswith("404.html"):
        root_prefix = "/"
    elif path.endswith(".html"):
        root_prefix = "./"
    else:
        depth = len([seg for seg in path.split("/") if seg])
        root_prefix = "./" if depth == 0 else "../" * depth
    # Pinterest domain claim: a static meta tag, sends nothing, on every page
    # (Pinterest re-verifies against the homepage and product URLs it crawls).
    pin_verify = (f'<meta name="p:domain_verify" content="{esc(PINTEREST_VERIFY)}">\n'
                  if PINTEREST_VERIFY else "")
    # Noindex pages carry NO canonical - the redirect-stub doctrine
    # (page_redirects docstring): canonical + noindex feed Google two
    # contradictory signals, and it resolves them by honouring the
    # canonical, so the "Alternate page with proper canonical tag" status
    # never clears. Applies to /search/ and the 404 as well as stubs.
    canon_line = ("" if noindex
                  else f'<link rel="canonical" href="{canon}">')
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(desc)}">
{kw}
{canon_line}
<meta name="robots" content="{robots}">
{pin_verify}<meta property="og:type" content="{'product' if path.startswith('/shop/') else 'website'}">
<meta property="og:site_name" content="{esc(BRAND)}">
<meta property="og:title" content="{esc(og_title)}">
<meta property="og:description" content="{esc(og_desc)}">
<meta property="og:url" content="{canon}">
<meta property="og:image" content="{img}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:site" content="{esc(CFG['twitter'])}">
<meta name="twitter:title" content="{esc(og_title)}">
<meta name="twitter:description" content="{esc(og_desc)}">
<meta name="twitter:image" content="{img}">
<meta name="theme-color" content="#ffffff">
<link rel="icon" href="/img/favicon.svg" type="image/svg+xml">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bebas+Neue&amp;family=Permanent+Marker&amp;family=Inter:wght@400;600;700;800&amp;display=swap">
<link rel="stylesheet" href="/assets/style.css?v={STYLE_VERSION}">
{extra_head}<script>document.documentElement.className+=" js"</script>
{acc}
{sc}
<!-- Google tag (gtag.js) - consent-gated. The tag is NOT loaded until the
     visitor opts in via the banner in app.js; the gl-analytics cookie records
     the choice. /privacy/ describes this exactly. -->
<script>
  window.dataLayer = window.dataLayer || [];
  function gtag(){{dataLayer.push(arguments);}}
  window.glLoadAnalytics = function(){{
    if (window.__glLoaded) return;
    window.__glLoaded = true;
    var s = document.createElement('script');
    s.async = true;
    s.src = 'https://www.googletagmanager.com/gtag/js?id=G-5RHGJSLZNG';
    document.head.appendChild(s);
    gtag('js', new Date());
    gtag('config', 'G-5RHGJSLZNG');
  }};
  (function(){{
    var m = document.cookie.match(/(?:^|; )gl-analytics=1(?:;|$)/);
    if (m) window.glLoadAnalytics();
  }})();
</script>
{pinterest_tag_snippet()}</head>
<body data-root="{root_prefix}"{body_attrs}>
"""


def pinterest_tag_snippet():
    """Consent-gated Pinterest Tag loader, or "" when no Tag ID is configured.

    Same contract as the GA4 block above: nothing Pinterest-related is fetched
    until window.glLoadPinterest() runs, and that only happens (a) when the
    gl-analytics=1 cookie is already present on page load or (b) when the
    banner in app.js records an "Allow" click. The official base code's
    <noscript> pixel is deliberately omitted - it would fire without consent.
    Event calls (pagevisit / viewcategory / checkout) live in app.js and are
    wrapped in try/catch, so with no consent (no pintrk) they are no-ops.
    """
    if not PINTEREST_TAG:
        return ""
    tag = json.dumps(PINTEREST_TAG)   # a JS string literal, safely quoted
    return f"""<!-- Pinterest Tag - consent-gated, same opt-in as GA4 (gl-analytics=1).
     Not loaded until the visitor allows analytics; /privacy/ describes this. -->
<script>
  window.glLoadPinterest = function(){{
    if (window.__glPinLoaded) return;
    window.__glPinLoaded = true;
    if (!window.pintrk) {{
      window.pintrk = function(){{ window.pintrk.queue.push(Array.prototype.slice.call(arguments)); }};
      window.pintrk.queue = []; window.pintrk.version = "3.0";
      var s = document.createElement('script');
      s.async = true;
      s.src = 'https://s.pinimg.com/ct/core.js';
      document.head.appendChild(s);
    }}
    pintrk('load', {tag});
    pintrk('page');
  }};
  (function(){{
    var m = document.cookie.match(/(?:^|; )gl-analytics=1(?:;|$)/);
    if (m) window.glLoadPinterest();
  }})();
</script>
"""


def header(active="", hide_nav=False, logo="", social=""):
    """Site header, shared by every page.

    Two rows: the logo row (logo + search), then a FULL-WIDTH menu bar that
    stays visible at every viewport. The bar is the nine shopping
    destinations - All Collections, the four teams, Trending (/drops/, the
    store-wide headline-scored entry point for visitors with no team
    preference), Guides, Shop The Locker and Custom Design - centred, and it
    scrolls sideways when they no longer fit instead of collapsing into a
    hamburger.
    Phones previously buried the store's main entrances behind a burger tap;
    the bar keeps them one glance away. Secondary destinations (Home, 2026
    Season Hub, Fan Trend Index, Buying Guides, Size Guide, Shipping, About)
    live in the footer, so removing the toggle hides nothing.

    "Shop The Locker" anchors the homepage's full-catalogue rail
    (#shop-the-locker); from any other page it lands on the homepage and
    scrolls down to that rail.

    There is deliberately NO account or cart control. Checkout happens on the
    fulfilment partner, so an account icon led to an explainer popover and a
    cart icon to a favourites hint - two pieces of storefront furniture that
    promised state this site does not own, in the two slots a visitor's eye
    goes to first. The header's only job is product discovery.

    ``logo`` is raw markup for the ONE page that carries its own masthead in
    the logo row instead of the storefront wordmark (a girly creator page).
    It defaults to "" so every other page's header - Joe's included - renders
    byte-identically.

    ``social`` is the same kind of opt-in: a creator locker that lists her own
    accounts puts them in the logo row, immediately BEFORE the search, because
    that is the one strip of the page a visitor's eye crosses first - under the
    hero the pills sat below the fold on a phone. Defaults to "" so no other
    page changes.

    Still the only sane way to make a nav change: edit it here, never in the
    built site/*.html files, because the daily refresh workflow re-runs this
    generator.
    """
    links = "".join(
        f'<a href="/{COLLECTIONS[k]["slug"]}/"{" aria-current=page" if active == k else ""}>'
        f'{esc(COLLECTIONS[k].get("menu", COLLECTIONS[k]["short"]))}</a>'
        for k in ORDER)
    search_ico = '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><circle cx="11" cy="11" r="6.2"/><path d="M20 20l-4.3-4.3"/></svg>'
    # There is deliberately NO sitewide announcement bar above the header. It
    # used to read "2026 season is live · Printed on demand by <partner>" and
    # sat on every page that kept the storefront chrome, which meant the one
    # strip a visitor read first was a production fact about a supplier they
    # had never heard of - and it repeated itself on all 600-odd pages while
    # saying nothing about the design they came for. The partner that prints
    # an item is still named where it matters: on the product page beside the
    # buy button and in the offer schema. Do not re-add a bar here; if a
    # seasonal announcement is ever needed it belongs in the page body of the
    # pages it is true for, not in shared chrome.
    # A locker page that curates its own picks (e.g. a girly creator page) can
    # drop the nine-destination menu bar - it only cross-sells away from the
    # collection. The logo row and search stay; the sitewide footer is page
    # chrome the caller assembles (see page_creator), and a girly page ends on
    # its own sign-off instead.
    menubar = "" if hide_nav else f"""
 <nav class="menubar" aria-label="Shop">
  <div class="mb-track">
   <a href="/collections/">All Collections</a>
   {links}
   <a href="/drops/">Trending</a>
   <a href="/guides/">Guides</a>
   <a href="/funny-football-shirts/">Funny Shirts</a>
   <a href="/vintage-football-shirts/">Vintage</a>
   <a href="/#shop-the-locker">Shop The Locker</a>
   <a class="custom-link" data-placement="nav" href="/custom-t-shirts/">Custom Design</a>
  </div>
 </nav>"""
    logo_html = logo or (
        '<a class="logo" href="/"><span class="mark">GL</span>'
        f'<span class="wordmark">{esc(BRAND)}</span></a>')
    return f"""\
<a class="skip" href="#main">Skip to content</a>
<header>
 <div class="wrap nav">
  {logo_html}
  <div class="navtools">{social}
   <span class="navsearch" role="search">
    <input class="gsearch" type="search" placeholder="Search designs..." aria-label="Search all designs" autocomplete="off">
    <span class="gs-ico" aria-hidden="true">{search_ico}</span>
   </span>
   <button class="searchbtn" aria-label="Search designs"
    onclick="var m=document.getElementById('ms');m.classList.toggle('open');var i=m.querySelector('input');if(m.classList.contains('open')&&i)i.focus()">{search_ico}</button>
  </div>
 </div>{menubar}
 <div class="mobsearch" id="ms"><span class="gs"><input class="gsearch" type="search"
  placeholder="Search all {len(ALL)} designs..." aria-label="Search all designs" autocomplete="off"></span></div>
</header>"""



def audience_gender(it):
    """schema.org suggestedGender for a design, read from its campaign styles.

    Viralstyle campaigns list every cut they are sold in ("Women's V-Neck",
    "Mens V-Neck", ...). A design offered in both men's and women's cuts is
    unisex; one offered only in women's cuts is female. Mugs, beanies and
    phone cases have no cut, so they are unisex too.
    """
    styles = " ".join(it.get("styles") or []).lower()
    women = "women" in styles or "ladies" in styles
    men = re.search(r"\bmen'?s\b|unisex", styles) is not None
    if women and not men:
        return "female"
    return "unisex"



# Evergreen ticker terms, keyed by collection so a team page never scrolls
# another team's slogans. The store-wide terms are appended on every page.
TEAM_TICKER_TERMS = {
    "cleveland-browns": [("Shedeur Sanders fan shirts", 1), ("Dawg Pound apparel", 0),
                         ("Here We Go Brownies", 0), ("Cleveland skyline tees", 0)],
    "green-bay-packers": [("Green Bay Packers gear", 0), ("Go Pack Go tees", 0),
                          ("Jordan Love 10 shirts", 1),
                          ("Cheesehead Nation", 0), ("Lambeau game-day gear", 0)],
    "dallas-cowboys": [("Dallas vintage tees", 0), ("Texas pride shirts", 0),
                       ("Doomsday Defense tees", 1), ("Star-city lettering", 0)],
    "michigan": [("Michigan vs Everybody", 0), ("Bryce Underwood era", 1),
                 ("Go Blue tees", 0), ("Maize and navy tees", 0)],
}
STORE_TICKER_TERMS = [
    (f"Week 1 game day fits", 1), (f"Sizes {SIZE_RANGE}", 0),
    ("Printed on demand", 0), ("Worldwide shipping", 0),
]
# All-team list for shared pages (season hub): the teams' terms interleaved
# round-robin so every collection is represented before the 16-term cap.
TICKER_TERMS = [t for row in zip(*(TEAM_TICKER_TERMS[k] for k in ORDER)) for t in row] \
    + STORE_TICKER_TERMS


# Headline words that are never a shirt anyone searches for. The live
# top_terms feed is raw word frequency from the news pipeline, so without
# this list the Cleveland ticker scrolled "Roster Cleveland shirts" and the
# Michigan one "Western Michigan shirts" - an opponent's name on our own
# team page. Generic football vocabulary + newsroom filler.
TICKER_STOPWORDS = set("""
roster practice squad depth chart trade rumors rumor injury injuries report
update updates news preview recap watch stream free live opener game games
season week schedule odds pick picks prediction predictions score scores
final highlights highlight controversial second first football team players
player coach quarterback offense defense kickoff sunday saturday monday
thursday friday tonight today yesterday tomorrow week1 vs versus against
""".split())
# Multi-word opponent / other-programme names that OTHER_TEAMS (single words)
# cannot catch, e.g. Michigan's opener "Western Michigan".
TICKER_OPPONENTS = {
    "michigan": {"western", "central", "eastern", "ohio", "state", "buckeyes", "spartans",
                 "irish", "nebraska", "wisconsin", "penn", "usc", "oregon"},
    "cleveland-browns": {"jacksonville"},
    "green-bay-packers": {"minnesota"},
    "dallas-cowboys": {"giants", "york"},
}


# ---- Moving bars: the speed of both ticker strips -------------------------
# The duration is derived from the text each strip has to carry, so a short
# keyword list does not sprint across the screen while a wall of headlines
# crawls. The estimates differ per strip because the two render at different
# sizes (see .ticker i / .newsticker i in style.css); they only have to be
# close - any duration loops seamlessly, because the track is exactly two
# copies of the same items and translates -50%.
MARQUEE_SPEED = {
    # label: (px per character, px per item for padding + separator dot, px/s)
    "ticker": (8.3, 32, 58),
    "newsticker": (7.3, 38, 42),
}
MARQUEE_MIN_SECONDS = 12.0
MARQUEE_MAX_SECONDS = 240.0


def _marquee(cls, run, clone, terms):
    """One scrolling strip: the real items followed by an aria-hidden clone.

    `clone` has to be the same items with the same text metrics (it may drop
    links - anchors add no width), because the -50% loop is only seamless
    while both halves are exactly equal. Callers keep the readable/crawlable
    copy in `run` alone.
    """
    cpi, pad, px_per_sec = MARQUEE_SPEED[cls]
    width = sum(len(t) * cpi + pad for t in terms)
    dur = min(MARQUEE_MAX_SECONDS, max(MARQUEE_MIN_SECONDS, width / px_per_sec))
    return (f'<div class="{cls}"><div class="track" style="--dur:{dur:.1f}s">{run}'
            f'<span class="tk-clone" aria-hidden="true">{clone}</span></div></div>')


def ticker_live_terms(ckey, limit=3):
    """Team-safe live ticker terms for one collection.

    A live term only qualifies if it is a tracked entity's surname or a
    non-generic word that is not another team, not an opponent, not a
    stopword and not part of the collection's own name. Everything that
    survives is rendered as "<Word> <Team> shirts" - never another team's
    name on this team's page.
    """
    c = COLLECTIONS[ckey]
    own = set(re.findall(r"[a-z]+", f"{c['short']} {c['team']} {c['name']} {c['city']}".lower()))
    blocked = OTHER_TEAMS | TICKER_STOPWORDS | TICKER_OPPONENTS.get(ckey, set()) | own
    mentions = (TRENDS.get("collections", {}).get(ckey, {}) or {}).get("entity_mentions") or {}
    tracked_words = {w for e, n in mentions.items() if n > 0 for w in e.split()}
    out = []
    for t in (TRENDS.get("collections", {}).get(ckey, {}) or {}).get("top_terms", []):
        w = t.lower().strip()
        if len(w) <= 3 or not w.isalpha() or w in blocked:
            continue
        # generic words only get through when they are a tracked player/coach
        if w not in tracked_words and w not in {x for row in TEAM_TICKER_TERMS[ckey]
                                                for x in row[0].lower().split()}:
            continue
        term = f"{pretty_name(w)} {c['short']} shirts"
        if term not in [x for x, _ in out]:
            out.append((term, 1))
        if len(out) >= limit:
            break
    return out


def ticker(ckey=None):
    """Keyword strip under the collection hero. With a collection key it is
    strictly that team's terms (team-safe live news terms + that team's
    evergreen slogans + store terms); shared pages interleave all four teams.

    The strip is a seamless marquee: the real run is followed by an
    aria-hidden clone of itself, and the track translates exactly -50%, so the
    loop has no visible seam and no jump. The clone is presentational only -
    assistive tech reads each term once, and it carries no links (see
    newsticker(), where the clone drops the anchors).
    """
    live = []
    for k in ([ckey] if ckey else ORDER):
        live += ticker_live_terms(k)
    evergreen = (TEAM_TICKER_TERMS[ckey] + STORE_TICKER_TERMS) if ckey else TICKER_TERMS
    terms = (live + list(evergreen))[:16]
    run = "".join(f'<i class="{"hot" if h else ""}">{esc(t)}</i>' for t, h in terms)
    return _marquee("ticker", run, run, [t for t, _ in terms])


def newsticker():
    """Strip of LIVE news headlines (not product cards) pulled from trends.json,
    shown once each at the bottom of the homepage, scrolling as a marquee."""
    items = []
    for k in ORDER:
        short = COLLECTIONS[k]["short"]
        for h in TRENDS.get("collections", {}).get(k, {}).get("headlines", [])[:3]:
            t = clean_headline(h.get("title", ""))
            if len(t) > 3:
                items.append((f"[{short}] {t}", h.get("url", "")))
    if not items:
        return ""
    run = "".join(
        f'<a href="{esc(u)}" target="_blank" rel="nofollow noopener"><i class="hot">{esc(t)}</i></a>'
        for t, u in items) or ""
    # The clone repeats the same labels with no anchors: same widths, so the
    # -50% loop stays seamless, but nothing is duplicated in the tab order or
    # in the outbound links.
    clone = "".join(f'<i class="hot">{esc(t)}</i>' for t, _u in items)
    return _marquee("newsticker", run, clone, [t for t, _u in items])


def season_section():
    """Homepage 2026 Season block: the editorial beat, placed AFTER shopping.

    Everything on it is read from SEASON (src/collections_data.py) - opener,
    kickoff timestamp and the one-line status per team - so nothing here can
    drift into invented scores, stats or news. The headline itself is derived:
    once the earliest opener has passed, the season is live.
    """
    first = min(SEASON[k]["kickoff"][:10] for k in ORDER)
    live = first <= TODAY
    title = ("The Season Is <span class=\"accentword\">Live.</span>" if live
             else "The Season Is <span class=\"accentword\">Almost Here.</span>")
    rows = ""
    for k in ORDER:
        c, se = COLLECTIONS[k], SEASON[k]
        rows += f"""<a class="wk reveal" style="{theme_vars(k)}" href="/{c['slug']}/">
 <b class="wk-name">{esc(c['short'])}</b>
 <span class="wk-game">{se['opener']}</span>
 <span class="wk-note">{esc(se['headline'])}</span>
 <span class="wk-go">Shop {esc(c['short'])} &rarr;</span>
</a>"""
    return f"""<section class="wksec" id="season"><div class="wrap">
 <div class="wkhead reveal">
  <span class="eyebrow"><span class="dot"></span> 2026 season</span>
  <h2>{title}</h2>
  <p>Current football culture, fan energy and designs for game day. Here is the Week 1 slate and
  current status for every team we cover. Delivery timing is an estimate, and arrival before a
  specific game is not guaranteed.</p>
 </div>
</div>
<div class="wrap">
 <div class="wkgrid">{rows}</div>
 <div class="wkcta"><a class="btn" href="/2026-season/">Explore The Season &rarr;</a>
  <a class="link" href="/drops/">Trending drops &rarr;</a></div>
</div></section>"""


def team_portrait(k, size=96, cls="tportrait"):
    """Circular team thumbnail showing the collection's own crest.

    The crest is an ORIGINAL type-only lockup generated by lockup_svg() -
    city name, geographic abbreviation and founding year in the collection's
    palette. Until 2026-09-18 this slot held downloaded reproductions of the
    official team marks, which DESIGN-BLUEPRINT.md §2 forbids outright. The
    image is rendered with object-fit:contain so the badge is never cropped,
    and carries a real alt (the old icons were alt="").
    """
    c = COLLECTIONS[k]
    return (f'<span class="{cls}"><img src="{c["logo"]}" '
            f'alt="{esc(c["short"])} collection crest - original fan-made badge, '
            f'{esc(c.get("abbr", ""))} est {esc(c.get("est", ""))}" loading="lazy" '
            f'decoding="async" width="{size}" height="{size}"></span>')


def team_nav_card(k, cls="teamnav reveal"):
    """Homepage 'Shop By Team' entry: rounded horizontal card, circle thumb,
    name, live design count and an arrow."""
    c = COLLECTIONS[k]
    return (f'<a class="{cls}" style="{theme_vars(k)}" href="/{c["slug"]}/">'
            f'{team_portrait(k, 72)}'
            f'<span class="tn-body"><span class="cnt">{len(MODEL[k])} designs</span>'
            f'<b class="tn-name">{esc(c["name"])}</b>'
            f'<span class="tn-sub">{esc(c["city"])} &middot; {esc(c["chant"])}</span></span>'
            f'<span class="go" aria-hidden="true">&rarr;</span></a>')


def team_circle_card(k):
    """/collections/ entry: circular portrait with a team-colour outline, the
    collection name, the live design count and an arrow."""
    c = COLLECTIONS[k]
    return (f'<a class="teamcircle reveal" style="{theme_vars(k)}" href="/{c["slug"]}/">'
            f'{team_portrait(k, 160)}'
            f'<b class="tc-name">{esc(c["name"])}</b>'
            f'<span class="tc-count">{len(MODEL[k])} designs</span>'
            f'<span class="tc-go">Shop {esc(c["short"])} <span aria-hidden="true">&rarr;</span></span></a>')


def team_section(k, limit=4, exclude=()):
    """One per-team product block: heading, blurb, four cards, collection CTA.

    Deeper browsing for a visitor who already knows their side, so it sits
    below the store-wide product surfaces. The card count is deliberately
    small (4) - this is a door into the collection, not the collection.
    """
    c = COLLECTIONS[k]
    # Prefer designs this page has not shown yet, then top up from the front
    # of the collection so the block is always full.
    picks = [x for x in MODEL[k] if x["slug"] not in exclude][:limit]
    have = {x["slug"] for x in picks}
    if len(picks) < limit:
        picks += [x for x in MODEL[k] if x["slug"] not in have][:limit - len(picks)]
    tcards = "".join(product_card(i) for i in picks)
    # The blurb is the team's one-line positioning (collections_data
    # `position`), not a slice of the long banner - the old banner[:150]
    # cut sentences mid-word on two of the four teams.
    return f"""<section class="teamsec" style="{theme_vars(k)}"><div class="wrap">
 <div class="sechead reveal">
  <div><span class="eyebrow"><span class="dot"></span> {len(MODEL[k])} designs</span>
   <h2><span class="accentword">{esc(c['short'])}</span> Collection</h2>
   <p>{esc(c['position'])}</p></div>
  <a class="link" href="/{c['slug']}/">Explore {esc(c['short'])} &rarr;</a>
 </div>
 <div class="pgrid four">{tcards}</div>
</div></section>"""


def trust(heading=False):
    """Purchase-confidence strip: four factual cells, no invented claims.

    This renders on the homepage and above every collection grid, so every
    cell must be true site-wide. It previously hard-coded "S - 3XL" (the
    Mayzing blanks sell S-5XL, so that understated a third of the catalogue)
    and claimed "Premium Fan Art" (an unsupported quality superlative).
    Sizes are stated data-driven where they belong (hero facts, collection
    prose, product pages); here the strip answers "why trust this store" in
    the brand's own supported language: fan-made, made to order, worldwide
    shipping, secure checkout.

    `heading` adds the "Why Gridiron Locker" label - homepage only, where
    the strip stands alone between the custom section and the season band.
    On collection pages it stays the compact strip under the filter bar."""
    label = '<p class="trust-label">Why Gridiron Locker</p>' if heading else ""
    return f"""{label}<div class="trust">
 <div><b>Fan-Made Designs</b>Original artwork</div>
 <div><b>Made To Order</b>Printed after you order</div>
 <div><b>Worldwide Shipping</b>Tracked to your door</div>
 <div><b>Secure Checkout</b>Card &amp; PayPal</div>
</div>
<p class="trust-more muted small">New here? <a href="/how-ordering-works/">How ordering works</a> - who prints your order, who charges you, how returns work.</p>"""


def holiday_band():
    """Seasonal gift nudge. True statements only: every design really is
    printed after the order is placed, so "shop early" is honest advice, not
    invented scarcity. No countdowns, no cut-off dates we cannot verify
    (NoCountdownAnywhere tests forbid them anyway)."""
    return f"""<section class="customband"><div class="wrap">
 <div class="customband-in">
  <span class="eyebrow"><span class="dot"></span> Holiday gift shopping</span>
  <h2>Gifts For The Football Fan On Your List</h2>
  <p>Every design here is printed after you order, so the earlier you shop,
  the smoother the surprise. Not sure where to start? The gift guide sorts
  ideas by team, budget and fan type.</p>
 </div>
 <div class="customband-act">
  <a class="btn" href="/football-gifts/" data-placement="holiday_band">Open The Gift Guide &rarr;</a>
  <a class="link custom-link" data-placement="holiday_band" href="/custom-t-shirts/">Or design something personal &rarr;</a>
 </div>
</div></section>"""


#: The sitewide behaviour script (search, filters, favourite toasts, consent
#: banner, analytics, Bella's apparel-style buttons) plus the document close.
#: It normally rides at the end of the footer - but a girly creator page drops
#: the sitewide footer entirely, and with it every script the shell emits: the
#: page shipped no JavaScript at all, so its style buttons, custom form and
#: consent banner were inert, and the document never even closed. The girly
#: branch in page_creator() therefore appends this same constant, so app.js
#: loads exactly once on every page and </body></html> is always written.
APP_JS_TAG = (f'\n<script src="/assets/app.js?v={APP_JS_VERSION}"'
              ' defer></script>\n</body></html>')


def footer(popup=True, collection=None):
    """Sitewide footer: Shop / Help / Brand / Compliance, then the fan-made
    disclaimer. The columns mirror the header's shopping destinations so the
    bottom of any page is a second, complete route back into the catalogue.

    `popup` renders the once-per-session custom-design offer. The homepage
    passes False: it already carries the full custom-design section, and a
    floating card there would fight the mobile shopping bar for the same
    corner of a phone screen.

    `collection` scopes the creator-collab Shop links to that collection's
    own creators: a Browns, Green Bay or Dallas page never cross-sells a
    Michigan locker. Site-wide pages (home, collections index, search, the
    static pages) pass nothing and keep every creator locker.
    """
    cl = "".join(
        f'<a href="/{COLLECTIONS[k]["slug"]}/">'
        f'{esc(COLLECTIONS[k].get("menu", COLLECTIONS[k]["short"]))}</a>'
        for k in ORDER)
    # Creator collab pages are a permanent Shop destination (one link each,
    # e.g. Joe's locker at /michigan/joe/). Collection pages surface only the
    # creators who belong to that collection; site-wide pages list them all.
    if collection is None:
        _creators = list(CREATORS.values())
    else:
        _creators = [v for v in CREATORS.values()
                     if v.get("collection_key") == collection]
    cl_creators = "".join(
        f'<a href="/{v["page_slug"]}/">{esc(v["page_name"])}</a>' for v in _creators)
    soc = "".join(f'<a href="{u}{SOCIAL_UTM}" target="_blank" rel="noopener">{esc(n)}</a>' for n, u in SOCIALS)
    cspop = """
<div class="cs-pop" id="csPop" role="dialog" aria-modal="true" aria-label="Custom design offer" hidden>
 <button class="cs-pop-close" id="csPopClose" aria-label="Close">&#10005;</button>
 <img src="/img/custom-tee-pop.jpg" alt="Custom t-shirt design" loading="lazy" width="780" height="1302">
 <div class="cs-pop-body">
  <span class="cs-pop-kicker">Made to order</span>
  <h3>Want a <span class="accentword">Custom Design</span>?</h3>
  <p>Your nickname, catchphrase or team slogan - printed on tees, hoodies, mugs &amp; more. No minimum order.</p>
  <button class="btn lg" id="csPopGo">Tell Us Your Idea &rarr;</button>
 </div>
</div>""" if popup else ""
    return f"""
<footer>
 <div class="wrap">
  <div class="fgrid">
   <div>
    <div class="logo" style="margin-bottom:12px"><span class="mark">GL</span> {esc(BRAND)}</div>
    <p>{esc(CFG['tagline'])}. Independent, fan-made football graphics printed on demand and
    shipped worldwide. {len(ALL)} designs across {len(ORDER)} collections.</p>
   </div>
   <div><h2>Shop</h2><a href="/collections/">All Collections</a>{cl}{cl_creators}
    <a href="/drops/">Trending</a><a href="/search/">All Designs</a></div>
   <div><h2>Help</h2><a href="/faq/">FAQ</a><a href="/shipping/">Shipping</a>
    <a href="/shipping/">Returns</a><a href="/how-ordering-works/">How It Works</a><a href="/size-guide/">Size Guide</a>
    <a href="/contact/">Contact</a></div>
   <div><h2>Brand</h2><a href="/about/">About</a><a class="custom-link" data-placement="footer" href="/custom-t-shirts/">Custom Design</a>
    <a href="/guides/">Buying Guides</a><a href="/2026-season/">2026 Season</a>
    <a href="/funny-football-shirts/">Funny Shirts</a><a href="/vintage-football-shirts/">Vintage Shirts</a>
    <a href="/football-gifts/">Gifts</a>
    <a href="/fan-trend-index/">Fan Trend Index</a></div>
   <div><h2>Compliance</h2><a href="/trademark-notice/">Trademark Notice</a>
    <a href="/privacy/">Privacy Policy</a>
    <h2 style="margin-top:16px">Follow</h2>{soc}</div>
  </div>
  <div class="disclaim"><strong>Independent fan store.</strong> {esc(BRAND)} is not affiliated with,
   endorsed by, sponsored by or licensed by the National Football League, any NFL club, the NCAA,
   any university or any player. All team names, city names and player names are used descriptively
   to identify the fan community a design is made for. All trademarks are the property of their
   respective owners. Artwork is original, fan-created work.</div>
  <div class="legal">&copy; {YEAR} {esc(BRAND)}. All rights reserved.
   Prices on this site are listed in USD and set by the fulfilment partner that prints the design.
   Final product price, shipping and applicable taxes are confirmed at checkout, where the
   partner's own currency, colour and size options apply.</div>
 </div>
</footer>{cspop}
<button class="totop" id="totop" aria-label="Back to top">&uarr;</button>
<div class="toast" id="favMsg" aria-live="polite" hidden></div>{APP_JS_TAG}"""


def crumbs(pairs, current=None):
    out, sch = [], []
    for i, (label, href) in enumerate(pairs):
        if href:
            out.append(f'<a href="{href}">{esc(label)}</a>')
        else:
            out.append(f"<span style='opacity:1;margin:0'>{esc(label)}</span>")
        loc = href if href else (current or "/")
        sch.append({"@type": "ListItem", "position": i + 1, "name": label,
                    "item": DOMAIN + loc})
    return ('<div class="wrap"><nav class="crumbs" aria-label="Breadcrumb">'
            + "<span>/</span>".join(out) + "</nav></div>",
            {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": sch})


def card(it, eager=False):
    lazy = hint(eager)
    tag = {"player": "Player", "funny": "Funny", "retro": "Vintage", "playoff": "Playoff",
           "halloween": "All-Over", "family": "Gift", "city": "City", "classic": "Classic"}.get(it["theme"], "")
    cls = "tagpill"
    if it.get("trend") == "hot":
        tag, cls = "Trending", "tagpill hot"
    tv = theme_vars(it["col"])
    # data-type / data-team / data-theme power the /search/ catalogue
    # filters (app.js) - the team pages read the same attributes and ignore
    # the dimensions they do not offer. The .qv button is a sibling of the
    # card link (never nested inside it - an interactive control inside an
    # <a> is invalid HTML) and opens the shared quick-view modal. .fav is a
    # device-side favourite toggle (localStorage, no backend).
    return f"""<article class="card reveal" data-slug="{it['slug']}" data-type="{esc(it['garment'])}" data-team="{it['col']}" data-theme="{it['theme']}" style="{tv}">
 <a href="{esc(store_href(it))}" aria-label="{esc(it['name'])}">
  <div class="ph"><span class="{cls}">{tag}</span><span class="glow"></span><span class="sweep"></span>
   <img src="{it['front']}" alt="{card_alt(it)}" width="530" height="630"{lazy}>
   <img class="alt" src="{it['back']}" alt="{esc(it['name'])} back view" width="530" height="630" loading="lazy" decoding="async">
  </div>
  <div class="body">
   <span class="meta">{esc(it['garment'])}</span>
   <h3>{esc(it['name'])}</h3>
   <span class="price">${it['price']:.2f}</span>
  </div>
 </a>
 <button class="qv" type="button" aria-label="Quick view {esc(it['name'])}">Quick view</button>
 <button class="fav" type="button" aria-label="Favourite {esc(it['name'])}" aria-pressed="false" data-slug="{it['slug']}"><svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20.4 4.8 13.2a4.6 4.6 0 1 1 6.5-6.5l.7.7.7-.7a4.6 4.6 0 1 1 6.5 6.5Z"/></svg></button></article>"""


def card_alt(it):
    """Alt text for a catalogue card: the curated product name, plus the artwork
    line only when that line is not a crawl-typo of the name (see
    landing.typo_variant). The old form printed "Beware Of Dawg - BE AWAR OF
    DAWG" on the homepage, /collections/, /search/ and the team pages."""
    if _l.typo_variant(it["name"], it.get("art") or ""):
        return esc(it["name"])
    return f'{esc(it["name"])} - {esc((it.get("art") or "")[:70])}'


def hint(eager):
    """Load hint for a catalogue card image.

    Above-the-fold cards must not be lazy, but an <img> with no hint at all is
    what the 2026-09-18 audit counted as "neither lazy nor priority-hinted"
    (L9), so the eager ones now get an explicit fetchpriority."""
    return (' fetchpriority="high" decoding="async"' if eager
            else ' loading="lazy" decoding="async"')


def product_card(it, eager=False):
    """Homepage product tile - the reusable ProductCard.

    One <a>, so the whole tile is the link (image, team + garment, name,
    price and a "View design" affordance). Nothing else: no quick-view
    chrome, no favourite heart, no sale badge, no countdown, no "only 3
    left". The catalogue pages keep the richer card() because they need the
    filter attributes and quick view; the homepage's only job is to move a
    visitor to a product page in one tap.

    Images are normalised by CSS (square box, object-fit:contain, white
    background) so a mug and a hoodie mockup occupy exactly the same area -
    the intrinsic width/height attributes stay on the tag so the grid never
    shifts while the artwork loads.
    """
    lazy = hint(eager)
    hot = '<span class="pc-hot">Trending</span>' if it.get("trend") == "hot" else ""
    c = COLLECTIONS[it["col"]]
    return (f'<a class="pcard reveal" href="{esc(store_href(it))}" style="{theme_vars(it["col"])}" '
            f'data-slug="{it["slug"]}">'
            f'<span class="pc-ph">{hot}'
            f'<img class="main" src="{it["front"]}" alt="{card_alt(it)}" '
            f'width="530" height="630"{lazy}>'
            f'<img class="alt" src="{it["back"]}" alt="" role="presentation" aria-hidden="true" '
            f'width="530" height="630" loading="lazy" decoding="async"></span>'
            f'<span class="pc-body">'
            f'<span class="pc-meta">{esc(c["short"])} &middot; {esc(it["garment"])}</span>'
            f'<h3 class="pc-name">{esc(it["name"])}</h3>'
            f'<span class="pc-foot"><span class="pc-price">${it["price"]:.2f}</span>'
            f'<span class="pc-go">View design <i aria-hidden="true">&rarr;</i></span></span>'
            f'</span></a>')


def rail_nav(rail_id):
    """Desktop-only scroll affordance for a ProductRail (touch just swipes)."""
    return (f'<span class="rail-nav" data-rail="{rail_id}">'
            f'<button class="rn" type="button" data-dir="-1" aria-controls="{rail_id}"'
            f' aria-label="Scroll products left"><span aria-hidden="true">&larr;</span></button>'
            f'<button class="rn" type="button" data-dir="1" aria-controls="{rail_id}"'
            f' aria-label="Scroll products right"><span aria-hidden="true">&rarr;</span></button></span>')


def product_rail(items, rail_id, cta_href, cta_label):
    """Reusable ProductRail: a horizontal, scroll-snapping row of ProductCards
    that ends in a "view all" tile, so the rail is never a dead end.

    Desktop shows four tiles with the fifth peeking (the affordance that says
    "this scrolls"); phones swipe it natively instead of stacking a dozen
    cards vertically."""
    tiles = "".join(product_card(it, eager=(n < 2)) for n, it in enumerate(items))
    end = (f'<a class="rail-end" href="{cta_href}"><span class="re-lab">{cta_label}</span>'
           f'<span class="re-go" aria-hidden="true">&rarr;</span></a>')
    return f'<div class="prail" id="{rail_id}">{tiles}{end}</div>'


def locker_picks(limit=10):
    """Products for the "Shop The Locker" rail: a round-robin across the four
    collections in HOMEPAGE_ORDER (Browns and Michigan first), each lane led by its headline-hot
    designs. Every fanbase is represented in the first four tiles, and no
    slug is hard-coded, so a re-crawl re-balances the rail automatically."""
    lanes = []
    for k in HOMEPAGE_ORDER:
        hot = [x for x in MODEL[k] if x.get("trend") == "hot"]
        lanes.append(hot + [x for x in MODEL[k] if x.get("trend") != "hot"])
    picks, i = [], 0
    while len(picks) < limit and any(len(lane) > i for lane in lanes):
        for lane in lanes:
            if i < len(lane) and len(picks) < limit:
                picks.append(lane[i])
        i += 1
    return picks


def shop_the_locker(limit=10, picks=None):
    """The first product surface on the homepage, directly under Shop By Team.

    A visitor who has not picked a side still meets real merchandise inside
    the second viewport - price, name and a link into the product page -
    instead of another editorial band."""
    picks = locker_picks(limit) if picks is None else picks
    if len(picks) < 4:
        return ""
    return f"""<section class="lockersec" id="shop-the-locker"><div class="wrap">
 <div class="sechead reveal"><div>
  <span class="eyebrow"><span class="dot"></span> In the locker &middot; {len(ALL)} designs</span>
  <h2>Shop The <span class="accentword">Locker</span></h2>
  <p>Fan-made gear worth wearing on game day.</p></div>
  <span class="sechead-tools">{rail_nav('lockerRail')}
   <a class="link" href="/search/">All {len(ALL)} designs &rarr;</a></span></div>
 {product_rail(picks, 'lockerRail', '/collections/', 'View all designs')}
</div></section>"""


def trending_now(limit=8, exclude=()):
    """Store-wide 'Trending Now' grid.

    Honesty matters here: there is no sales feed (checkout happens on the
    fulfilment partner), so a 'best seller' label would be a fake badge. The
    grid shows the designs the live Fan Trend Index is actually scoring hot
    in the last 10 days of public team headlines, with the rest of the
    catalogue filling any gap so it never looks thin. Re-scored every build.

    `exclude` holds the slugs a previous section already showed, so the
    homepage spends its cards on as much of the catalogue as it can instead
    of printing the same four designs three times.

    Display order is merchandising, not measurement: the priority teams
    (Browns, Michigan) head a round-robin across team lanes - see
    collections_data.merch_order - and each team's own headline-hot designs
    still lead that team's lane. The hot badges on the cards stay literal.
    """
    fresh = [x for x in ALL if x["slug"] not in exclude]
    hot = [x for x in fresh if x.get("trend") == "hot"]
    rest = [x for x in fresh if x.get("trend") != "hot"]
    picks = merch_order(hot + rest, lambda x: x["col"], limit=limit)
    have = {x["slug"] for x in picks}
    if len(picks) < limit:   # tiny catalogue: repeats beat an empty shelf
        picks += merch_order([x for x in ALL if x["slug"] not in have],
                             lambda x: x["col"], limit=limit - len(picks))
    if len(picks) < 4:
        return ""
    tiles = "".join(product_card(i) for i in picks)
    return f"""<section class="trendsec" id="trending"><div class="wrap">
 <div class="sechead reveal"><div><span class="eyebrow"><span class="dot"></span> Fresh from the headlines</span>
  <h2>Trending <span class="accentword">Now</span></h2>
  <p>The designs this week's football headlines are pushing.</p></div>
  <a class="link" href="/drops/">All live drops &rarr;</a></div>
 <div class="pgrid four">{tiles}</div>
 <div class="secfoot"><a class="btn" href="/search/">View All Designs &rarr;</a>
  <a class="link" href="/collections/">Shop by team &rarr;</a></div>
</div></section>"""


def team_card(k):
    """Homepage 'Shop By Team' entry - the reusable TeamCard.

    A single <a>: the whole card is the link, the arrow is only an
    affordance. Cinematic team artwork (a product-led crop of the team's
    banner, see src/crop_art.py), the team name in display type, the fan
    phrase, the live design count and an arrow CTA. The four cards share one
    composition, one type treatment and one lighting philosophy - only the
    colour tokens and the artwork change."""
    c = COLLECTIONS[k]
    art = TEAM_CARD_ART[k]
    return (f'<a class="teamcard reveal" style="{theme_vars(k)}" href="/{c["slug"]}/">'
            f'<span class="tc-ph"><img src="{art}" alt="{esc(c["short"])} fan gear - hoodie, '
            f'beanie and helmet in team colours" loading="lazy" decoding="async" '
            f'width="640" height="640">'
            f'<span class="tc-shade" aria-hidden="true"></span>'
            f'<span class="tc-over"><b class="tc-name">{esc(c["short"])}</b>'
            f'<span class="tc-phrase">{esc(c["phrase"])}</span></span></span>'
            f'<span class="tc-body"><span class="tc-count">{len(MODEL[k])} designs</span>'
            f'<span class="tc-go">Shop {esc(c["short"])} <i aria-hidden="true">&rarr;</i></span>'
            f'</span></a>')


def shop_by_team():
    """Section 1 of the funnel after the hero: which team are you?"""
    cards = "".join(team_card(k) for k in ORDER)
    return f"""<section class="teamdeck-sec" id="shop-by-team"><div class="wrap">
 <div class="sechead reveal"><div>
  <span class="eyebrow"><span class="dot"></span> Four teams &middot; four fanbases</span>
  <h2>Shop By <span class="accentword">Team</span></h2>
  <p>Four dedicated collections, each with its own artwork language, colour palette and fan
  slang. Pick your side.</p></div>
  <a class="link" href="/collections/">All collections &rarr;</a></div>
 <div class="teamdeck-grid">{cards}</div>
</div></section>"""


def shop_nav():
    """Compact shopping navigation for a visitor who is already deep in the page.

    Two renderings of the same idea, each shown only where it belongs:
      * desktop - a slim sticky strip that parks under the header once the
        hero has scrolled away, so the team collections are one click away
        from anywhere on the page;
      * phones - a fixed bottom bar (Shop by team / Trending / All designs)
        that appears after the hero and hides again over the footer, where
        the same links are already on screen. Safe-area padding keeps it
        clear of the iOS home indicator.
    """
    links = "".join(
        f'<a href="/{COLLECTIONS[k]["slug"]}/">'
        f'{esc(COLLECTIONS[k].get("menu", COLLECTIONS[k]["short"]))}</a>'
        for k in ORDER)
    return f"""<div class="shopbar" id="shopbar">
 <div class="wrap sb-in">
  <span class="sb-lab">Shop</span>
  <nav class="sb-links" aria-label="Shop collections">{links}
   <a href="/drops/">Trending</a></nav>
  <a class="sb-all" href="/search/">All {len(ALL)} designs <span aria-hidden="true">&rarr;</span></a>
 </div>
</div>
<nav class="mobshop" id="mobshop" aria-label="Shop shortcuts" hidden>
 <a href="#shop-by-team">Shop by team</a>
 <a href="#trending">Trending</a>
 <a href="/search/">All designs</a>
</nav>"""


# Homepage hero. The owner's poster is a finished piece of art - the GL
# wordmark, "FOOTBALL LIVES HERE" and the four teams are painted into the
# pixels - and it is designed as a wide banner. The home page therefore shows
# it whole at its native 2048:768 ratio, exactly like the four collection
# pages and /drops/, and puts the crawlable, responsive copy underneath it
# rather than cropping the art into a side panel (the previous poster had a
# type-free right-hand third to crop; this one does not, so cropping it would
# slice words in half). Copy that can change - catalogue size, sizes,
# delivery - is still rendered from the live model, never painted on.
#
# The copy block under the band is ONE centred statement, not a stack of
# competing voices. It used to carry a second, hand-brushed tagline ("Keep
# it.") in a marker font directly under the H1, imitating the "FOOTBALL LIVES
# HERE" brushwork that is already painted into the poster above it: two brush
# headlines in a row read as a mistake rather than a style, and "Keep it." is
# not our tagline. It is gone. The poster keeps the brushwork, the block keeps
# one typeface voice and one alignment, and the poster's yellow survives as a
# single short rule under the headline.
HOME_HERO = "/img/hero-home.jpg?v=5"
# Product-led crops of the four team banners, generated by src/crop_art.py.
TEAM_CARD_ART = {
    "cleveland-browns": "/img/team-cleveland.jpg",
    "green-bay-packers": "/img/team-greenbay.jpg",
    "dallas-cowboys": "/img/team-dallas.jpg",
    "michigan": "/img/team-michigan.jpg",
}


def home_banner():
    """The owner's poster as a full-width band, with the shop copy beneath it.

    The band matches the artwork's native 2048:768 ratio at every breakpoint,
    so the poster is never cropped and never letterboxed: the wordmark,
    "FOOTBALL LIVES HERE" and the four teams all read exactly as drawn. The
    poster is the LCP element - eager, high priority, never lazy-loaded - and
    the copy block below it carries the crawlable headline, the CTAs and the
    live catalogue facts. "Shop By Team" is still one short scroll away.

    The block is centred because the band above it is a symmetric piece of
    art: an eyebrow, one H1, one line of sub-copy, a matched pair of buttons
    and a hairline of live facts, all on one axis. Left-aligning that same
    stack under a centred poster is what made it read as unfinished, and a
    second headline voice (the old brushed "Keep it.") made it read as broken.
    """
    n = len(ALL)
    facts = "".join(f"<span>{f}</span>"
                    for f in (f"{n} fan designs", f"Sizes {SIZE_RANGE_EN}", "Worldwide shipping",
                              "Custom designs"))
    # The copy block is the 5-second answer: WHAT (fan-made football gear),
    # WHO (the four teams, named - the poster shows them, the crawlable copy
    # says them), WHY (original artwork + a custom design with the visitor's
    # own words) and WHERE (the two CTAs: straight to products, straight to
    # the custom form). The poster above keeps the painted brand story; this
    # block never restates it and never adds a second headline voice.
    return f"""<section class="cbanner home" id="hero" style="padding:0">
 <div class="band"><img src="{HOME_HERO}"{img_srcset(HOME_HERO)}
  alt="{esc(BRAND)} fan gear for Cleveland, Green Bay, Dallas and Michigan fans - fan-made tees, hoodies and crewnecks"
  width="2048" height="768" fetchpriority="high" decoding="async"></div>
 <div class="wrap cb-in">
  <div class="hero-copy">
   <span class="hero-kicker">Fan-Made Football</span>
   <h1 class="hero-title">Your Team. Your Colors.<br>Your Game Day.</h1>
   <span class="hero-rule" aria-hidden="true"></span>
   <p class="hero-sub">Original fan-made football gear for Browns, Packers, Michigan
   &amp; Cowboys fans. Have an idea? <a class="hero-custom" href="/#custom-design">We design it.</a></p>
   <div class="btnrow hero-cta">
    <a class="btn lg" href="/#shop-the-locker">Shop The Locker <span aria-hidden="true">&rarr;</span></a>
    <a class="btn ghost lg custom-link" data-placement="hero" href="/#custom-design">Custom Design <span aria-hidden="true">&rarr;</span></a>
   </div>
   <div class="hero-facts">{facts}</div>
  </div>
 </div>
</section>"""


def guide_grid():
    """Buying guides - editorial cards, below the shopping experience.

    Every card points at a page that already exists (the four team buying
    guides, the Week 1 guide, the size guide); no invented URLs, no invented
    titles. Guides answer the questions a first-time fan-apparel buyer asks
    once they have seen the product, which is why they sit here and not
    above the catalogue."""
    cards = "".join([
        '<a class="guide-card reveal" href="/guides/2026-week-1-shirts/">'
        '<span class="gc-kick">Game day</span>'
        '<b>What To Wear On Game Day</b>'
        '<span class="gc-sub">The 2026 Week 1 fan-shirt guide: what fans are wearing for the '
        'openers, team by team.</span><span class="gc-go">Read the guide &rarr;</span></a>',
        '<a class="guide-card reveal" href="/guides/">'
        '<span class="gc-kick">Team shirts</span>'
        '<b>Team Shirt Guide</b>'
        '<span class="gc-sub">Cleveland, Green Bay, Dallas and Michigan - what makes a good '
        'shirt for each fanbase.</span><span class="gc-go">All buying guides &rarr;</span></a>',
        '<a class="guide-card reveal" href="/size-guide/">'
        '<span class="gc-kick">Fit</span>'
        '<b>How To Pick The Right Fan Fit</b>'
        '<span class="gc-sub">Catalogue-wide size range: ' + SIZE_RANGE_TO + '. Exact cuts and sizes are '
        'listed on each product page.</span><span class="gc-go">Size guide &rarr;</span></a>',
        '<a class="guide-card reveal" href="/shipping/">'
        '<span class="gc-kick">Delivery</span>'
        '<b>Shipping &amp; Returns</b>'
        f'<span class="gc-sub">{NEUTRAL_PRODUCTION} Delivery times vary by product and '
        'fulfillment partner, and are shown at checkout.</span>'
        '<span class="gc-go">Read the details &rarr;</span></a>',
    ])
    return f"""<section class="guidesec" id="guides"><div class="wrap">
 <div class="sechead reveal"><div>
  <span class="eyebrow"><span class="dot"></span> Know what you are buying</span>
  <h2>Buying <span class="accentword">Guides</span></h2>
  <p>Sizing, shipping and game-day answers in one place - no guesswork before checkout.</p></div>
  <a class="link" href="/guides/">All guides &rarr;</a></div>
 <div class="guide-grid">{cards}</div>
</div></section>"""


def custom_design():
    """The custom-design section - the store's differentiator, not an
    afterthought.

    Structure: the offer in four words (you dream it, we design it), a
    three-step flow that makes the service understandable in one glance
    (YOUR IDEA -> OUR DESIGN -> YOUR SHIRT), then the form.

    The form keeps its field names, FormSubmit hidden inputs and
    #customForm / #formmsg hooks (plus the optional "colors" input the
    mailto fallback reads) - but the field order now follows the visitor's
    thinking: who you are, then THE IDEA (the whole point - first, biggest,
    required), then the logistics (team, garment, colors, anything else).
    "Start Your Custom Design" is an inquiry, never an order: the sub-line
    says so out loud."""
    return f"""<section class="customsec" id="custom-design"><div class="wrap">
 <div class="customrow reveal">
  <div class="customimg">
   <img src="/img/custom-tee1.jpg"{img_srcset("/img/custom-tee1.jpg")} alt="Custom t-shirt design - make your own fan apparel"
    loading="lazy" decoding="async" width="1024" height="1536">
  </div>
  <div class="customform">
   <span class="eyebrow"><span class="dot"></span> Custom football designs</span>
   <h2>Your idea.<br>Your colors.<br><span class="accentword">Your game day.</span></h2>
   <p class="cf-dream"><strong>You dream it. We design it.</strong></p>
   <ol class="cf-flow" aria-label="How a custom design works">
    <li><b>01</b><span>Your idea</span></li>
    <li><b>02</b><span>Our design</span></li>
    <li><b>03</b><span>Your shirt</span></li>
   </ol>
   <p class="cf-lead">Have an idea for a football shirt? Tell us the team, the colors and the
   phrase or concept  -  we turn it into an original custom football graphic you can buy
   one at a time.</p>
   <form id="customForm"
         method="POST" action="https://formsubmit.co/{CONTACT_EMAIL}"
         data-formsubmit="1" aria-label="Custom design request form">
    <div class="cf-head">Tell us about your idea</div>
    <p class="cf-sub">A free inquiry, not an order  -  send the details and we&rsquo;ll reply
    with a proof and a price.</p>
    <input type="hidden" name="_subject" value="New Custom Design Request from your website">
    <input type="hidden" name="_template" value="table">
    <input type="hidden" name="_captcha" value="false">
    <input type="text" name="_honey" style="display:none" tabindex="-1" autocomplete="off">
    <div class="row">
     <label>Your name<input type="text" name="name" required placeholder="John Doe" autocomplete="name"></label>
     <label>Your email<input type="email" name="email" required placeholder="you@example.com" autocomplete="email"></label>
    </div>
    <label class="cf-idea"><span>Your idea <span class="req">*</span></span><textarea name="idea" rows="2" required
     placeholder="e.g. 'DAWG POUND FOREVER' in orange and brown - or a nickname, a family motto, a group slogan"></textarea></label>
    <div class="row">
     <label>Team / theme<select name="team" required>
      <option value="">Choose</option><option>Michigan</option></select></label>
     <label>Product type<select name="garment">
      <option value="">Choose</option><option>T-Shirt</option><option>Hoodie</option>
      <option>Sweatshirt</option><option>Long Sleeve</option><option>Mug</option><option>Beanie</option>
      <option>Other</option></select></label>
    </div>
    <label>Preferred colors (optional)<input type="text" name="colors"
     placeholder="e.g. orange and brown, maize and blue" autocomplete="off"></label>
    <label>Anything else?<textarea name="details" rows="2"
     placeholder="Sizes, quantity, or the story behind the design (optional)"></textarea></label>
    <button class="btn block lg" type="submit">Start Your Custom Design &rarr;</button>
    <p class="formmsg" id="formmsg" aria-live="polite">We'll reply by email, usually within 1-2 days.</p>
   </form>
  </div>
 </div>
</div></section>"""


def final_cta():
    """Last look at the shop before the footer - a slim dark band that
    bookends the hero poster.

    Mobile visitors lose the shop bar over the footer, so the bottom of the
    page ends on a purchase action instead of a newsletter. Both buttons go
    to real destinations: the full catalogue (/search/) and the custom form
    (the secondary funnel, tracked like every other custom CTA)."""
    return f"""<section class="finalcta" id="final-cta"><div class="wrap">
 <div class="fc-in reveal">
  <div class="fc-copy">
   <span class="eyebrow"><span class="dot"></span> Game day is coming</span>
   <h2>Shop The <span class="accentword">Locker</span></h2>
   <p>{len(ALL)} original designs across four teams - or a custom design with
   your own idea on it.</p>
  </div>
  <div class="fc-act">
   <a class="btn lg" href="/search/">All {len(ALL)} Designs <span aria-hidden="true">&rarr;</span></a>
   <a class="btn ghost lg custom-link" data-placement="final_cta" href="/#custom-design">Custom Design <span aria-hidden="true">&rarr;</span></a>
  </div>
 </div>
</div></section>"""


def brand_newsletter():
    """Bottom email signup. Static-site friendly: FormSubmit fallback handled
    in app.js, so no backend and no third-party account required. Kept
    deliberately small - it is the last thing on the page, not the loudest."""
    return f"""<section class="brandsec" id="newsletter"><div class="wrap">
 <div class="brand-grid">
  <div class="brand-copy reveal">
   <span class="eyebrow"><span class="dot"></span> Join the locker</span>
   <h2>Stay In The <span>Locker.</span></h2>
   <p>Football culture, new designs and game-day inspiration. One email a week, no spam.</p>
   <div class="brand-tags"><span>Cleveland</span><span>Green Bay</span><span>Dallas</span><span>Michigan</span></div>
  </div>
  <form class="newsform reveal" id="newsForm" method="POST"
        action="https://formsubmit.co/{CONTACT_EMAIL}" aria-label="Newsletter signup">
   <input type="hidden" name="_subject" value="Newsletter signup">
   <input type="hidden" name="_template" value="table">
   <input type="hidden" name="_captcha" value="false">
   <input type="text" name="_honey" style="display:none" tabindex="-1" autocomplete="off">
   <label for="newsEmail">Email address</label>
   <span class="nf-row"><input id="newsEmail" type="email" name="email" required placeholder="you@example.com" autocomplete="email">
   <button class="btn" type="submit">Join &rarr;</button></span>
   <p class="formmsg" id="newsMsg" aria-live="polite">We only email about the locker. Unsubscribe anytime.</p>
  </form>
 </div>
</div></section>"""


def quick_find():
    """Landing-page product finder: live search + one-tap shortlists.

    Visitors land on / or /collections/ and used to meet the news ticker, a
    countdown and four 4-card teasers before any real product surface - the
    only path to a design was scrolling or remembering a team. This panel
    sits directly under the hero: type a player, slogan, city or garment and
    get live suggestions, or tap a shortlist chip that opens /search/ with
    the filter already applied. Trending chips come from the Fan Trend Index
    (only names that have a design to shop).
    """
    n = len(ALL)
    counts = {}
    for it in ALL:
        counts[it["garment"]] = counts.get(it["garment"], 0) + 1
    top = sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:5]
    team_chips = "".join(
        f'<a class="qf-chip" style="{theme_vars(k)}" href="/search/?t={k}">{esc(COLLECTIONS[k]["short"])}</a>'
        for k in ORDER)
    type_chips = "".join(
        f'<a class="qf-chip" href="/search/?g={esc(g)}">{esc(g)}s <em>{c}</em></a>'
        for g, c in top)
    trend_chips = ""
    for r in fti_rows():
        ck = r.get("collection")
        if not ck or ck not in COLLECTIONS:
            continue
        if not products_for_entity(ck, r["name"], 1):
            continue
        trend_chips += (f'<a class="qf-chip hot" style="{theme_vars(ck)}" '
                        f'href="/search/?q={quote(r["name"])}">{esc(pretty_name(r["name"]))} '
                        f'<em>trending</em></a>')
        if trend_chips.count("qf-chip hot") >= 4:
            break
    return f"""<section class="quickfind" id="quickfind"><div class="wrap">
 <div class="qf-head reveal">
  <span class="eyebrow"><span class="dot"></span> {n} designs &middot; live search</span>
  <h2>Find A <span class="accentword">Design</span></h2>
  <p>Search by player, slogan, team or garment - or tap a shortlist and you are in.</p>
 </div>
 <div class="qf-box reveal">
  <span class="gs"><input class="gsearch" type="search"
   placeholder='Try "Shedeur", "Dawg Pound", "hoodie" or "mug"'
   aria-label="Search all designs" autocomplete="off"></span>
  <div class="qf-chips"><a class="qf-chip" href="/search/">All designs <em>{n}</em></a>
   {team_chips}{type_chips}
   <a class="qf-chip" href="/search/?st=player">Player designs</a>
   <a class="qf-chip" href="/search/?st=funny">Funny</a>
   <a class="qf-chip" href="/search/?st=retro">Vintage</a>
   <a class="qf-chip" href="/search/?st=family">Gift</a>
   {trend_chips}</div>
 </div>
</div></section>"""


# ---------------------------------------------------------------- pages
def page_home():
    """The storefront homepage.

    Section order is the funnel, and it is deliberate:

        HERO -> SHOP BY TEAM -> SHOP THE LOCKER -> TRENDING NOW ->
        CUSTOM DESIGN -> WHY (trust) -> 2026 SEASON -> TEAM COLLECTIONS ->
        GUIDES -> TREND INDEX -> NEWSLETTER -> FINAL SHOP CTA -> FOOTER

    Brand, team, product - a visitor meets real merchandise inside the
    second viewport. Custom Design sits directly behind the product
    surfaces because it is the store's differentiator and the secondary
    funnel (TRAFFIC -> CUSTOM -> INQUIRY), not an afterthought: the four
    editorial bands (season, team deep-dives, guides, trend index) follow,
    and the page ends on a purchase action, not the newsletter.
    """
    path = "/"
    # Each product surface skips what the surface above it already showed, so
    # the homepage puts as much of the catalogue in front of a visitor as it
    # can instead of repeating the same handful of designs.
    locker = locker_picks()
    shown = {x["slug"] for x in locker}
    trending = trending_now(exclude=shown)
    shown |= set(re.findall(r'href="/shop/([^/]+)/"', trending))
    # Per-team sections - never mix teams. Ordered by next kickoff so the team
    # playing soonest is the first block you meet.
    team_sections = ""
    for k in HOMEPAGE_ORDER:
        block = team_section(k, exclude=shown)
        shown |= set(re.findall(r'href="/shop/([^/]+)/"', block))
        team_sections += block
    schema = [
        {"@context": "https://schema.org", "@type": "Organization", "name": BRAND, "url": DOMAIN,
         "logo": DOMAIN + "/img/favicon.svg",
         "description": f"Independent fan-made football apparel store with {len(ALL)} original designs.",
         "sameAs": [u for _, u in SOCIALS]},
        {"@context": "https://schema.org", "@type": "WebSite", "name": BRAND, "url": DOMAIN,
         "potentialAction": {"@type": "SearchAction",
                             "target": DOMAIN + "/search/?q={search_term_string}",
                             "query-input": "required name=search_term_string"}},
        {"@context": "https://schema.org", "@type": "ItemList",
         "itemListElement": [{"@type": "ListItem", "position": n + 1, "url": DOMAIN + f"/{COLLECTIONS[k]['slug']}/",
                              "name": COLLECTIONS[k]["name"]} for n, k in enumerate(ORDER)]},
    ]
    desc = (f"Fan-made football tees, hoodies and gear across {len(ORDER)} team collections: "
            f"Cleveland, Green Bay, Dallas and Michigan. {N_DESIGNS} original designs, sizes {SIZE_RANGE}, printed on demand.")
    body = f"""<main id="main">
{home_banner()}
{shop_nav()}
{holiday_band()}
{shop_by_team()}
{shop_the_locker(picks=locker)}
{trending}
{custom_design()}
{trust(heading=True)}
{season_section()}
<div class="light">
{team_sections}
</div>
{guide_grid()}
{fti_strip()}
{newsticker()}
{brand_newsletter()}
{final_cta()}
</main>"""
    URLS.append((DOMAIN + "/", "1.0", "daily"))
    write("index.html", head(f"{BRAND} | {CFG['tagline']}", desc, path, "/img/hero-home.jpg?v=5", schema,
                             ["football fan shirts", "nfl fan t shirts", "custom football tees",
                              "cleveland browns shirts", "green bay packers shirts",
                              "dallas cowboys shirt", "michigan football shirt"])
          + header() + body + footer(popup=False))


def page_collections_index():
    path = "/collections/"
    # Circular team portraits in the fixed ORDER - this page is a navigation
    # hub, not a duplicate of the homepage. The four per-team product grids
    # used to live here and forced visitors to scroll ~16 teaser cards before
    # choosing a side; they are replaced by one store-wide trending row.
    cards = "".join(team_circle_card(k) for k in ORDER)
    hot = [x for x in ALL if x.get("trend") == "hot"]
    rest = [x for x in ALL if x.get("trend") != "hot"]
    # Merchandising order: Browns and Michigan lead a round-robin across team
    # lanes (collections_data.merch_order), each lane keeping its hot-first
    # source order.
    trending = merch_order(hot + rest, lambda x: x["col"], limit=8)
    trend_cards = "".join(card(i, eager=(n < 4)) for n, i in enumerate(trending))
    cb, cbs = crumbs([("Home", "/"), ("Collections", None)], path)
    schema = [cbs, {"@context": "https://schema.org", "@type": "CollectionPage",
                    "name": "All Collections", "url": DOMAIN + path,
                    "hasPart": [{"@type": "CollectionPage", "name": COLLECTIONS[k]["name"],
                                 "url": DOMAIN + f"/{COLLECTIONS[k]['slug']}/"} for k in ORDER]}]
    desc = (f"Shop fan-made football collections: Cleveland Browns, Green Bay Packers, Dallas "
            f"and Michigan tees & hoodies. Sizes {SIZE_RANGE}, printed on demand.")
    body = f"""{cb}<main id="main"><section style="padding-top:6px"><div class="wrap">
 <h1>All Football Fan Collections</h1>
 <p class="muted" style="max-width:70ch">Four team collections, {len(ALL)} original designs. Each
 collection has its own colour palette, slang and artwork style - pick your side below.</p>
 {quick_find()}
 <h2 class="sr-only">Browse Collections</h2>
 <div class="teamcircles">{cards}</div>
</div></section>
<div class="light">
<section class="trendinghub"><div class="wrap">
 <div class="sechead reveal"><div><span class="eyebrow"><span class="dot"></span> Fresh from the headlines</span>
  <h2>Trending Across <span class="accentword">All Teams</span></h2>
  <p>No team preference yet? These are the designs this week's football
  headlines are pushing.</p></div>
  <a class="link" href="/drops/">All live drops &rarr;</a></div>
 <div class="grid">{trend_cards}</div>
</div></section>
</div>
</main>"""
    URLS.append((DOMAIN + path, "0.9", "weekly"))
    write("collections/index.html", head("All Football Fan Collections | " + BRAND, desc, path,
                                         "/img/hero-home.jpg?v=5", schema) + header() + body + footer())


def page_search():
    """/search/ - the browse-all catalogue: every design, one page, filterable.

    The SearchAction schema advertises `?q=` and the header search hands
    people here with ?t=/ ?g=/ ?q= deep links, so this page is a real
    indexable catalogue (it is in the sitemap on purpose): the complete grid
    plus team / garment filters and sorting, all client-side. ?q=, ?t= and
    ?g= pre-apply on load (app.js) so Google sitelinks and the header search
    land on the right view.
    """
    path = "/search/"
    n = len(ALL)
    prices = sorted(x["price"] for x in ALL)
    # Garment dropdown options in catalogue-size order (most stock first),
    # with per-garment counts like every standard merch store.
    counts = {}
    for it in ALL:
        counts[it["garment"]] = counts.get(it["garment"], 0) + 1
    types = sorted(counts, key=lambda t: (-counts[t], t))
    type_opts = '<option value="all">All products</option>' + "".join(
        f'<option value="{esc(t)}">{esc(t)}s ({counts[t]})</option>' for t in types)
    team_opts = '<option value="all">All teams</option>' + "".join(
        f'<option value="{k}">{esc(COLLECTIONS[k]["short"])} ({len(MODEL[k])})</option>'
        for k in ORDER)
    style_opts = '<option value="all">All styles</option>' + "".join(
        f'<option value="{v}">{label}</option>' for v, label in SHOP_STYLE_CHIPS)
    cards = "".join(card(i, eager=(x < 4)) for x, i in enumerate(ALL))
    cb, cbs = crumbs([("Home", "/"), ("All Designs", None)], path)
    schema = [cbs, {"@context": "https://schema.org", "@type": "CollectionPage",
                    "name": "All Fan Designs", "url": DOMAIN + path,
                    "description": f"Every fan-made design in the locker: {n} designs "
                                   "across Cleveland, Green Bay, Dallas and Michigan.",
                    "isPartOf": {"@type": "WebSite", "name": BRAND, "url": DOMAIN},
                    "mainEntity": {"@type": "ItemList", "numberOfItems": n,
                                   "itemListElement": [
                                       {"@type": "ListItem", "position": x + 1,
                                        "url": DOMAIN + i["url"], "name": i["name"]}
                                       for x, i in enumerate(ALL)]}}]
    desc = (f"Search all {n} fan-made football designs - Cleveland, Green Bay, Dallas and "
            f"Michigan tees, hoodies and mugs. Filter by team or garment, sizes {SIZE_RANGE}.")
    body = f"""{cb}<main id="main"><section style="padding-top:6px"><div class="wrap">
 <h1>Browse &amp; Search All {n} Designs</h1>
 <p class="muted" style="max-width:70ch">The whole locker in one place. Type a player, slogan,
 city or garment - or narrow it down with the team and garment filters below.</p>
</div></section>
<div class="light"><div class="wrap">
 <div class="filterbar" role="search">
  <div class="frow">
   <span class="gs"><input id="q" class="gsearch" type="search"
    placeholder="Search all designs - player, slogan, team..."
    aria-label="Search all designs" autocomplete="off"></span>
   <select id="sort" aria-label="Sort by">
    <option value="feat">Sort: Featured</option><option value="lo">Price: low to high</option>
    <option value="hi">Price: high to low</option><option value="az">Name A-Z</option>
   </select>
  </div>
  <div class="frow">
   <select id="fTeam" aria-label="Filter by team">{team_opts}</select>
   <select id="fType" aria-label="Filter by product">{type_opts}</select>
   <select id="fStyle" aria-label="Filter by style">{style_opts}</select>
   <select id="price" aria-label="Filter by price">
    <option value="any">Any price</option><option value="u20">Under $20</option>
    <option value="20-25">$20 - $25</option><option value="25-30">$25 - $30</option>
    <option value="o30">$30+</option>
   </select>
  </div>
  <div class="fmeta"><span id="count">{n} designs</span><button type="button" class="fclear" id="clearFilters">Clear all</button></div>
 </div>
 <h2 class="sr-only">All Designs</h2>
 <div class="grid" id="pg">{cards}</div>
 <p class="muted center" id="nores" style="display:none;padding:40px 0">No designs match that
 search. <a class="link" href="/collections/">Browse a collection instead</a></p>
</div></div></main>"""
    # 2026-11-09: internal search left the sitemap and went noindex. The
    # 3-month GSC crawl report (user paste) showed Googlebot spending its
    # budget on /search/?st=... ?g=... ?t=... ?q=... parameter pages and
    # even fetching the SearchAction template literally
    # (?q={search_term_string}). Every design is reachable from the
    # collections, hubs and sitemap; this page is a utility, not a landing.
    # robots.txt also blocks /search/ (crawl budget) - the noindex covers
    # any URL crawled before robots.txt is re-read and other engines.
    write("search/index.html",
          head(f"Search All {n} Fan Designs | {BRAND}", desc, path, "/img/hero-home.jpg?v=5",
               schema, ["all fan shirts", "search football fan apparel",
                        "football fan design search", "custom fan tee search"],
               noindex=True)
          + header() + body + footer())


# ---------------------------------------------------------------------------
# Apparel-style filter buttons for the team collection pages.
#
# The same pattern as Bella's locker (page_creator): the apparel categories are
# real <button>s that swap each design's mockup to the garment that design
# actually lists. Availability is read from the campaign records and never
# assumed - a tile only drops its "not listed yet" flag when at least one
# design in the collection genuinely lists that garment:
#
#   data/products_live.json     the campaign's own style list (Viralstyle)
#   data/campaigns_extra.json   hand-added campaigns a re-crawl would drop
#   data/retired-variants.json  /shop/<slug>/<style>/ tombstones - proof the
#                               garment was listed even when the crawl lost it
#
# a Mayzing listing sells exactly ONE garment, captured on its record, so its
# single garment (not a retired Viralstyle style list) is what ships.
#
# A mockup only swaps when that garment's render exists in site/img/p. A design
# that lists a garment we hold no render for stays listed and linked but keeps
# its own artwork - a t-shirt is never presented as a hoodie.
#: The shared/collection categories the supplier storefronts expose. Mayzing
#: runs one filter page per category (/p/<store>?category=tshirt|hoodie|
#: sweatshirt|tank_top|crop_tops) and Viralstyle lists the same garment
#: families in each campaign's own style list. Caps & Hats and Long Sleeves
#: remain out of the shared category filter because there is no captured
#: store-wide category listing for either; an explicitly captured,
#: creator-scoped cap listing may still opt into caps-hats below.
APPAREL_CATEGORIES = [
    ("t-shirts", "T-Shirts"),
    ("hoodies", "Hoodies"),
    ("sweatshirts", "Sweatshirts"),
    ("tank-tops", "Tank Tops"),
    ("crop-tops", "Crop Tops"),
]
#: the shared storefront categories that actually get a tile
APPAREL_CATEGORY_KEYS = {c for c, _label in APPAREL_CATEGORIES}
#: Creator additions can ship their own captured cap listing without adding
#: Caps & Hats to the shared category set or to any other locker.
CREATOR_APPAREL_CATEGORY_KEYS = APPAREL_CATEGORY_KEYS | {"caps-hats"}

#: category -> the site/img/p suffix that holds that garment's mockup. The
#: Mayzing stores carry no local render, so their mockups are hot-linked from
#: the capture; a Viralstyle campaign's render has to exist on disk.
APPAREL_MOCKUP_SUFFIX = {
    "hoodies": "hoodie",
    "sweatshirts": "crewneck",
    "tank-tops": "tank-top",
}
#: worn-garment icons. Caps get their own silhouette; everything else is the
#: tee outline Bella's locker uses, because a single generic "apparel" glyph
#: reads better than six near-identical ones at 28px.
APPAREL_ICON_SHIRT = (
    '<path d="m7 5 5 2 5-2 5 4-3 4-2-1v8H7v-8l-2 1-3-4 5-4Z"/>'
    '<path d="m7 5 1.5 4L12 11l3.5-2L17 5"/>')
APPAREL_ICON_CAP = (
    '<path d="M3 15c1.8-4.4 5-7 9-7s7.2 2.6 9 7H3Z"/>'
    '<path d="M3 15h12c0 3-3.4 4-7.3 4-2.8 0-4.7-1-4.7-2.5"/>')
APPAREL_FLAG_NONE = "not listed yet"


def apparel_category(style):
    """Map a supplier style name onto one of the six storefront categories."""
    s = str(style).lower()
    if "hoodie" in s:
        return "hoodies"
    if "sweatshirt" in s or "crewneck" in s:
        return "sweatshirts"
    if "tank" in s:
        return "tank-tops"
    if "crop" in s:
        return "crop-tops"
    if "long sleeve" in s or "long-sleeve" in s:
        return "long-sleeves"
    if "beanie" in s or "cap" in s or "hat" in s:
        return "caps-hats"
    if "tee" in s or "shirt" in s:
        return "t-shirts"
    return ""


def _apparel_mockups():
    """{slug: {suffix: "/img/p/..."}} for every garment render that ships."""
    folder = os.path.join(SITE, "img", "p")
    try:
        names = os.listdir(folder)
    except OSError:
        return {}
    suffixes = ("front", "back", "hoodie", "crewneck", "tank-top",
                "v-neck", "long-sleeve")
    out = {}
    for name in names:
        if not name.endswith(".webp"):
            continue
        for suf in suffixes:
            tail = "-" + suf + ".webp"
            if name.endswith(tail):
                out.setdefault(name[:-len(tail)], {})[suf] = "/img/p/" + name
                break
    return out


def _apparel_styles():
    """{slug: [style, ...]} - the styles each design actually listed."""
    out = {}

    def add(slug, styles):
        bucket = out.setdefault(str(slug), [])
        for sty in styles or []:
            sty = str(sty).strip()
            if sty and sty not in bucket:
                bucket.append(sty)

    for slug, rec in P.items():
        add(slug, (rec or {}).get("styles"))
    try:
        for slug, rec in read_json("data", "campaigns_extra.json").items():
            add(slug, (rec or {}).get("styles"))
    except Exception:
        pass
    # A /shop/<slug>/<style>/ tombstone is evidence the garment was listed.
    from_tombstone = {"hoodie": "Unisex Hoodie",
                      "crewneck": "Crew Neck Sweatshirt",
                      "tank-top": "Men's Tank Top",
                      "v-neck": "Mens V-Neck",
                      "long-sleeve": "Unisex Long Sleeve"}
    for path in RETIRED_VARIANTS:
        slug, _, style = str(path).partition("/")
        if style in from_tombstone:
            add(slug, [from_tombstone[style]])
    return out


APPAREL_MOCKUPS = _apparel_mockups()
APPAREL_STYLES = _apparel_styles()

# The Mayzing stores expose their garments as category filter pages rather
# than as a style list on each record, so src/scrape_mayzing_apparel.py
# captures every page into data/mayzing_apparel.json. That file is the
# authority for a Mayzing collection's matrix: a design appears under a
# category only because the store listed it there, with that listing's own
# mockup and checkout URL. Absent file (offline build, first checkout) simply
# falls back to each record's single captured garment.
try:
    _MAYZING_APPAREL = read_json("data", "mayzing_apparel.json")
    MAYZING_APPAREL = _MAYZING_APPAREL.get("collections") or {}
    MAYZING_APPAREL_CAPTURED = str(_MAYZING_APPAREL.get("captured") or "")
except Exception:
    MAYZING_APPAREL = {}
    MAYZING_APPAREL_CAPTURED = ""


def apparel_matrix(items, prefix=".."):
    """Per design, per category, the listings that design genuinely has.

    The collection pages sit one directory deep (/<collection>/) and the
    creator lockers two (``/<collection>/<creator>/``), so ``prefix`` is the
    root-relative hop those local /img paths need. ``data-apparel`` is a JSON
    attribute, not an href/src, so the build's relativiser never sees it and
    the caller has to get this right.
    """
    matrix = {}
    for it in items:
        slug, garment = it["slug"], it.get("garment") or ""
        supplied = it.get("creator_apparel")
        if isinstance(supplied, dict):
            groups = {}
            for cat, rows in supplied.items():
                if cat not in CREATOR_APPAREL_CATEGORY_KEYS or not isinstance(rows, list):
                    continue
                entries = []
                for row in rows:
                    if not isinstance(row, dict) or not row.get("image"):
                        continue
                    image = str(row.get("image") or "")
                    back = str(row.get("back") or "")
                    if image.startswith("/"):
                        image = prefix + image
                    if back.startswith("/"):
                        back = prefix + back
                    entry = {
                        "garment": str(row.get("garment") or ""),
                        "image": image,
                        "back": back,
                        "url": str(row.get("url") or f"../shop/{slug}/"),
                    }
                    if row.get("price") not in (None, ""):
                        entry["price"] = str(row["price"])
                    entries.append(entry)
                if entries:
                    groups[str(cat)] = entries
            if groups:
                matrix[slug] = groups
                continue
        mockups = APPAREL_MOCKUPS.get(slug, {})
        captured = (MAYZING_APPAREL.get(it.get("col") or "") or {}).get(slug)
        if captured or it.get("partner") == "Mayzing":
            # The store's category pages say which garments this design is
            # sold in and carry the mockup and checkout URL for each. They are
            # the authority for the categories they cover; the product record
            # still supplies the design's own garment, because the t-shirt
            # page is paginated and returns fewer designs than the store
            # actually sells. A captured listing wins where both exist.
            groups = {}
            for cat, rows in (captured or {}).items():
                for row in rows:
                    img = row.get("image") or ""
                    back = row.get("back") or ""
                    if img.startswith("/"):
                        img = prefix + img
                    if back.startswith("/"):
                        back = prefix + back
                    entry = {
                        "garment": row.get("garment") or "",
                        "image": img,
                        "back": back,
                        "url": row.get("url") or "../shop/%s/" % slug,
                    }
                    # The store prices each garment separately ($23 tee,
                    # $40 hoodie), so a swapped card must carry the price of
                    # the garment it is showing, not the design's own.
                    if row.get("price"):
                        entry["price"] = row["price"]
                    groups.setdefault(cat, []).append(entry)
            own = apparel_category(garment)
            if own and garment and own not in groups:
                img = it.get("front") or ""
                back = it.get("back") or ""
                if img.startswith("/"):
                    img = prefix + img
                if back.startswith("/"):
                    back = prefix + back
                groups[own] = [{
                    "garment": garment,
                    "image": img,
                    "back": back,
                    "url": it.get("buy") or "%s/shop/%s/" % (prefix, slug),
                    "price": "%.2f" % it["price"],
                }]
            groups = {c: rows for c, rows in groups.items()
                      if c in APPAREL_CATEGORY_KEYS}
            if groups:
                matrix[slug] = groups
            continue
        else:
            styles = list(APPAREL_STYLES.get(slug) or [])
        style_fronts = dict((P.get(slug) or {}).get("apparel_fronts") or {})
        style_backs = dict((P.get(slug) or {}).get("apparel_backs") or {})
        # The design's own garment is always available, even when the crawl
        # kept only the garment-variant tombstones and lost the style list.
        own = apparel_category(garment)
        if own and not any(apparel_category(s) == own for s in styles):
            styles.append(garment)
        groups = {}
        for style in styles:
            cat = apparel_category(style)
            if not cat:
                continue
            if cat in APPAREL_MOCKUP_SUFFIX:
                img = mockups.get(APPAREL_MOCKUP_SUFFIX[cat], "")
            elif cat == "t-shirts":
                # A v-neck style has its own render; every other tee style
                # shares the campaign's front mockup.
                want = "v-neck" if "v-neck" in style.lower() else "front"
                img = mockups.get(want, "") or mockups.get("front", "")
            else:  # caps-hats: the product photo IS the garment
                img = mockups.get("front", "")
            if not img:
                img = style_fronts.get(style, "") or next(
                    (v for k, v in style_fronts.items() if apparel_category(k) == cat),
                    "",
                )
            if not img and cat == apparel_category(garment):
                # The design's own garment always has its own product mockup,
                # even when the campaign has no dedicated garment render.
                img = it.get("front") or ""
            back = style_backs.get(style, "")
            if not back:
                back = next((v for k, v in style_backs.items()
                             if apparel_category(k) == cat), "")
            if not back and cat == apparel_category(garment):
                back = mockups.get("back", "") or it.get("back") or ""
            if img.startswith("/"):
                img = prefix + img
            if back.startswith("/"):
                back = prefix + back
            groups.setdefault(cat, []).append({
                "garment": style,
                "image": img,
                "back": back,
                "url": "../shop/%s/" % slug,
            })
        groups = {c: rows for c, rows in groups.items()
                  if c in APPAREL_CATEGORY_KEYS}
        if groups:
            matrix[slug] = groups
    return matrix


def apparel_filter_html(items):
    """The filter-button section plus the payload attribute for #grid."""
    matrix = apparel_matrix(items)
    style_counts = {}
    for groups in matrix.values():
        for cat, rows in groups.items():
            for row in rows:
                key = (cat, row["garment"])
                style_counts[key] = style_counts.get(key, 0) + 1
    styles_by_cat = {}
    for (cat, style), n in sorted(style_counts.items(),
                                  key=lambda kv: (-kv[1], kv[0][1])):
        styles_by_cat.setdefault(cat, []).append(style)

    def icon(cat):
        return APPAREL_ICON_CAP if cat == "caps-hats" else APPAREL_ICON_SHIRT

    tiles = []
    for cat, label in APPAREL_CATEGORIES:
        styles = styles_by_cat.get(cat) or []
        default = styles[0] if styles else ""
        flag = ("" if styles
                else '<span class="gcategory-flag">%s</span>' % APPAREL_FLAG_NONE)
        tiles.append(
            '<button class="gcategory-tile" type="button" data-gcat="%s" '
            'data-gstyle="%s" aria-controls="pg" aria-pressed="false">'
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" '
            'aria-hidden="true">%s</svg><span>%s</span>%s</button>'
            % (cat, esc(default), icon(cat), esc(label), flag))

    chips = []
    for cat, label in APPAREL_CATEGORIES:
        styles = styles_by_cat.get(cat) or []
        if len(styles) < 2:
            continue
        for style in styles:
            chips.append(
                '<button class="gstyle-chip" type="button" data-gcat="%s" '
                'data-gstyle="%s" aria-controls="pg" aria-pressed="false">'
                '<span class="gstyle-name">%s</span>'
                '<span class="gstyle-count" aria-hidden="true">%d</span>'
                '<span class="gstyle-sr">listed by %d of %d designs</span></button>'
                % (cat, esc(style), esc(style), style_counts[(cat, style)],
                   style_counts[(cat, style)], len(items)))
    style_row = ""
    if chips:
        style_row = ('\n <div class="gstyle-row" id="gstyleRow" role="group" '
                     'aria-label="Apparel styles" hidden>%s</div>'
                     % "".join(chips))

    section = (
        '\n<section id="apparel" class="gcategory-row" aria-label="Shop by apparel style">'
        '<div class="wrap">\n'
        ' <p class="gcategory-heading" id="gcatHeading">APPAREL OPTIONS ON GRIDIRON LOCKER</p>\n'
        ' <div class="gcategory-tiles" role="group" aria-labelledby="gcatHeading">%s</div>%s\n'
        '</div></section>' % ("".join(tiles), style_row))
    payload = esc(json.dumps(matrix, ensure_ascii=False, separators=(",", ":")))
    return section, ' data-apparel="%s"' % payload


def page_collection(k):
    c = COLLECTIONS[k]
    items = MODEL[k]
    path = f"/{c['slug']}/"
    prices = sorted(x["price"] for x in items)
    counts = {}
    for it in items:
        counts[it["garment"]] = counts.get(it["garment"], 0) + 1
    types = sorted(counts)
    has_womens = any("women" in style.lower()
                     for it in items for style in it.get("styles", []))
    womens_note = " Some campaigns also offer women's cuts." if has_womens else ""
    # Size run actually offered by the collection (union of each item's run) -
    # never assume S-3XL: the Mayzing Gildan blanks genuinely sell S-5XL.
    _runs = [it["sizes_avail"] for it in items if it.get("sizes_avail")]
    size_lo = min((r[0] for r in _runs), default="S")
    size_hi = max((r[-1] for r in _runs), default="3XL")
    type_opts = '<option value="all">All products</option>' + "".join(
        f'<option value="{esc(t)}">{esc(t)}s ({counts[t]})</option>' for t in types)
    present = {x["theme"] for x in items}
    style_opts = '<option value="all">All styles</option>' + "".join(
        f'<option value="{v}">{label}</option>' for v, label in SHOP_STYLE_CHIPS
        if v in present)
    # Collection switcher: a plain dropdown that navigates, so a visitor 40
    # products deep in Cleveland can jump to Green Bay without back-buttoning.
    col_opts = "".join(
        f'<option value="/{COLLECTIONS[x]["slug"]}/"'
        f'{" selected" if x == k else ""}>{esc(COLLECTIONS[x]["short"])}</option>'
        for x in ORDER)
    cards = "".join(card(i, eager=(n < 4)) for n, i in enumerate(items))
    cb, cbs = crumbs([("Home", "/"), ("Collections", "/collections/"), (c["short"], None)], path)
    schema = [cbs,
              {"@context": "https://schema.org", "@type": "CollectionPage", "name": c["h1"],
               "url": DOMAIN + path, "description": c["intro"].format(**c),
               "isPartOf": {"@type": "WebSite", "name": BRAND, "url": DOMAIN},
               "mainEntity": {"@type": "ItemList", "numberOfItems": len(items),
                              "itemListElement": [
                                  {"@type": "ListItem", "position": n + 1, "url": DOMAIN + i["url"],
                                   "name": i["name"]} for n, i in enumerate(items)]}},
              {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
                  {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}}
                  for q, a in [
                      (f"How many {c['short']} designs are available?",
                       f"There are currently {len(items)} original designs in this collection, priced "
                       f"from ${prices[0]:.2f} to ${prices[-1]:.2f}, across {len(types)} product "
                       f"type{'s' if len(types) != 1 else ''}: "
                       + ", ".join(types) + "."),
                      ("Are these officially licensed?",
                       "No. These are independent fan-made graphics. They are not affiliated with, "
                       "endorsed by or licensed by any league, club, university or player."),
                      ("What sizes do you carry?",
                       f"Apparel sizes run {size_lo} through {size_hi} across this collection."
                       f"{womens_note} Full measurements are listed on every product page and in the size guide."),
                  ] + list(c.get("faq_extra", []))]}]
    desc = (f"{c['name']} - {len(items)} fan-made designs from ${prices[0]:.2f}. "
            f"{', '.join(types)}, sizes {size_lo}-{size_hi}. Printed on demand, ships worldwide.")
    se = SEASON[k]
    played = se["kickoff"][:10] < TODAY
    lore = "".join(f"<li>{esc(x)}</li>" for x in c["lore"])
    kwlinks = " &middot; ".join(esc(x) for x in c["keywords"])
    # Creator cross-link: the team that has a creator collaboration gets a
    # one-line pointer at the bottom of its collection page (data-driven -
    # a future creator page appears here automatically).
    cre_link = ""
    cres = creators_by_collection(k)
    if len(cres) == 1:
        cre = cres[0]
        cre_link = (f'<p><b>New  -  {esc(cre["page_name"])}:</b> a creator-curated '
                    f'capsule from this collection, built with {esc(cre["display_name"])}, '
                    f'a {esc(cre["role"])}. '
                    f'<a class="link" href="/{cre["page_slug"]}/">Visit '
                    f'{esc(cre["display_name"])}\'s locker &rarr;</a></p>')
    elif cres:
        # Two or more collaborations on one collection: one sentence, one link
        # each, so neither creator is demoted to a footnote.
        names = ", ".join(esc(cre["display_name"]) for cre in cres[:-1])
        links = " ".join(f'<a class="link" href="/{cre["page_slug"]}/">Visit '
                         f'{esc(cre["display_name"])}\'s locker &rarr;</a>'
                         for cre in cres)
        cre_link = (f'<p><b>New  -  creator capsules from this collection:</b> '
                    f'curated with {names} and {esc(cres[-1]["display_name"])}. '
                    f'{links}</p>')
    # Page order: compact hero -> this team's moving ticker -> the complete
    # searchable / filterable / sortable grid -> trust strip -> a short season
    # note and the collection description. No countdown here (the kickoff
    # countdown bar has been retired site-wide).
    #
    # Product-first: the Fan Trend Index leaderboard, live player moments and
    # the headline list used to sit here too, pushing the buying-guide copy
    # ~2 screens further down and duplicating /2026-season/ and
    # /fan-trend-index/ on every team page. They now live only on those two
    # hubs; the team page keeps a one-line pointer to each.
    fti_top = fti_rows(k)[:1]
    fti_note = ""
    if fti_top:
        r = fti_top[0]
        fti_note = (f' Hottest name in the {esc(c["short"])} headlines this week: '
                    f'<strong>{esc(pretty_name(r["name"]))}</strong> '
                    f'(Fan Trend Index {int(r["index"])}/100).')
    # Season note: one clean line per state. A team that has already played
    # reads the result; a team still ahead reads its opener and the current
    # storyline. The legacy note (retired designs) sits in its own line.
    season_head = "Final" if played else "Season update"
    if played:
        season_line = esc(se.get("result") or se["headline"])
    else:
        season_line = (f"<strong>{esc(se['opener'].replace('&middot;', '-'))}</strong>. "
                       f"{esc(se['headline'])} {esc(se['status'])}")
    legacy_html = (f'<p class="muted" style="font-size:.85rem">{esc(se["legacy_note"])}</p>'
                   if se.get("legacy_note") else "")
    # Apparel-style buttons (Bella's locker pattern) for this collection: the
    # six category tiles, the per-style chip row and the data-apparel payload
    # that tells app.js which garments each design actually lists.
    apparel_section, apparel_attr = apparel_filter_html(items)
    body = f"""
<main id="main"><section class="cbanner compact" style="padding:0">
 <div class="band"><img src="{c['hero']}"{img_srcset(c['hero'])} alt="{esc(c['name'])} banner" width="2048" height="768" fetchpriority="high"></div>
 <div class="cb-in">
  <span class="eyebrow"><span class="dot"></span> {len(items)} designs &middot; from ${prices[0]:.2f}</span>
  <p class="posline">{esc(c['position'])}</p>
  <h1>{esc(c['h1'])}</h1>
  <p class="lede">{esc(c['banner'])}</p>
 </div>
</section>
{ticker(k)}
<div class="light">
{cb}
{apparel_section}<section id="grid"{apparel_attr} style="padding-top:4px"><div class="wrap">
 <div class="filterbar" role="search">
  <div class="frow">
   <input id="q" type="search" placeholder="Search {esc(c['short'])} designs..." aria-label="Search designs">
   <select id="sort" aria-label="Sort by">
    <option value="feat">Sort: Featured</option><option value="lo">Price: low to high</option>
    <option value="hi">Price: high to low</option><option value="az">Name A-Z</option>
   </select>
  </div>
  <div class="frow">
   <select id="fCollection" aria-label="Switch collection">{col_opts}</select>
   <select id="fType" aria-label="Filter by product">{type_opts}</select>
   <select id="fStyle" aria-label="Filter by style">{style_opts}</select>
   <select id="price" aria-label="Filter by price">
    <option value="any">Any price</option><option value="u20">Under $20</option>
    <option value="20-25">$20 - $25</option><option value="25-30">$25 - $30</option>
    <option value="o30">$30+</option>
   </select>
  </div>
  <div class="fmeta"><span id="count">{len(items)} designs</span><button type="button" class="fclear" id="clearFilters">Clear all</button></div>
 </div>
 {trust()}
 <h2 class="sr-only">Collection Designs</h2>
 <div class="grid" id="pg">{cards}</div>
 <p class="muted center" id="nores" style="display:none;padding:40px 0">No designs match that search.</p>
</div></section>
{holiday_band()}
<section class="customband"><div class="wrap">
 <div class="customband-in">
  <div>
   <span class="eyebrow"><span class="dot"></span> Custom football designs</span>
   <h2>Your Team. Your Colors. Your Phrase.</h2>
   <p>Have a {esc(c['short'])} idea you don&rsquo;t see above? Tell us the team, the colors,
   the phrase and the story  -  we turn it into an original one-off graphic.
   <strong>You dream it. We design it.</strong></p>
  </div>
  <div class="customband-act">
   <a class="link custom-link" data-placement="collection_band" href="/#custom-design">Start a custom design &rarr;</a>
  </div>
 </div>
</div></section>
<section style="border-top:1px solid var(--line)"><div class="wrap prose reveal">
 <h2>{esc(c['short'])} In The 2026 Season</h2>
 <div class="trendbox"><b><span class="dot"></span> {season_head} &middot; {TODAY}</b>
  {season_line}{fti_note}</div>
 {legacy_html}
 <p>Delivery timing is an estimate; arrival before a specific game is not guaranteed.
 Live headlines, player moments and the full {esc(c['short'])} leaderboard are on the
 <a class="link" href="/2026-season/">2026 season hub</a> and the
 <a class="link" href="/fan-trend-index/">Fan Trend Index</a>.</p>
 <h2>About the {esc(c['name'])} Collection</h2>
 <p>{esc(c['intro'].format(**c))} Prices start at <strong>${prices[0]:.2f}</strong> and the range
 covers {len(types)} product type{'s' if len(types) != 1 else ''}: {esc(', '.join(types))}. Garment cuts
 and size ranges vary by campaign; each product page lists its exact offer across the catalogue's
 {SIZE_RANGE_TO} overall range.</p>
 <ul>{lore}</ul>
 <h2>Popular searches in this collection</h2>
 <p class="muted">{kwlinks}</p>
 <h2>How ordering works</h2>
 <p>Pick a design and open its product page. That page is where the design, the garment styles,
 the colourways, the sizing and the shipping facts live. When you are ready, tap <strong>Shop
 Now</strong> and you land on the {partner_of(c['key'])} product page for that exact campaign, where you
 choose garment style, colour and size and complete the order. Items are printed after the order
 is placed and shipped worldwide with tracking.</p>
 <p><a class="link" href="/how-ordering-works/">The full ordering explainer &rarr;</a></p>
 <p><a class="link" href="/guides/{c['slug']}-buying-guide/">Read the {esc(c['short'])} buying guide &rarr;</a></p>
 {cre_link}
</div></section>
</div>
</main>"""
    URLS.append((DOMAIN + path, "0.9", "daily"))
    # data-collection-page lets app.js fire the Pinterest 'viewcategory' event
    # (and nothing else) on the four collection pages.
    write(f"{c['slug']}/index.html",
         head(f"{c['name']} | {BRAND}", desc, path, c["hero"], schema,
               c["keywords"] + se["hot"], col=k,
               body_attrs=f' data-collection-page="{k}"')
          + header(k) + body + footer(collection=k))


#: Google Fonts for the handmade scrapbook (girly) creator pages: Playfair Display
#: for the serif headings, Caveat for the handwriting. Loaded with a <link> in
#: <head> on those pages only - never an @import in the shared stylesheet.
GIRLY_FONTS = (
    '<link rel="stylesheet" href="https://fonts.googleapis.com/css2'
    "?family=Caveat:wght@400;600;700"
    "&amp;family=Playfair+Display:ital,wght@0,500;0,700;0,800;1,500"
    '&amp;display=swap">\n'
)

#: Bella's own masthead. On her page - and only hers - the storefront GL
#: wordmark in the site header is replaced by her script lockup. It renders
#: OUTSIDE <main class="jlock-girly">, so the --g-* custom properties the
#: girly skin declares on <main> never reach it: the palette is repeated as
#: literals in the .glogo rules of src/style.css, which are pinned to
#: body[data-creator-page="BELLA"] so no other page is affected.
#:
#: ``href`` is the creator's own canonical path, NOT "/". The lockup reads
#: "bella's COLLECTION", so tapping it has to keep the visitor inside the
#: collection they are already browsing - page_creator passes its own
#: ``path``. As a "/" link it sent her followers out of her locker and onto
#: the Gridiron Locker homepage, mid-browse, which is the one exit the page
#: is built to avoid.
def creator_apparel(cre, items, prefix="../../"):
    """The apparel matrix, categories and capture date for a creator locker.

    Two sources, one shape, so the girly renderer never has to know which it
    got:

    * ``store_catalogue`` - the creator's own partner storefront (Bella's
      Silent Touch capture). Categories and per-design listings come straight
      from that record.
    * the site's own catalogue - a locker curated from one Gridiron Locker
      collection (Crystal Marie's Browns collection). The listings are the same
      ones the collection page swaps to (``apparel_matrix``: the Mayzing
      category-page capture - tees $23, hoodies $40, sweatshirts $36, tanks $23,
      crop tops $24). A creator-scoped addition may also carry its own explicitly
      captured category, such as Caps & Hats, without changing shared filters.

    Returns dict(categories, styles_by_cat, apparel_by_slug, captured, counts).
    Empty when neither source knows any garment, and the caller then omits the
    whole section (an empty tile row is worse than no tile row).
    """
    catalog = cre.get("store_catalogue") or {}
    if catalog:
        categories = [str(label) for label in catalog.get("categories", [])]
        styles_by_cat = {str(k): [str(style) for style in v]
                         for k, v in (catalog.get("apparel_styles") or {}).items()}
        apparel_by_slug = {str(product.get("slug", "")): (product.get("apparel") or {})
                           for product in catalog.get("products", [])}
        captured = str(catalog.get("apparel_captured") or catalog.get("captured", ""))
    else:
        apparel_by_slug = apparel_matrix(items, prefix=prefix)
        # Categories in the storefront's own order, only those at least one
        # design in THIS locker actually listed. Creator-scoped cap listings
        # are an explicit exception to the shared storefront set above: show
        # Caps & Hats on this locker only when its own captured matrix has it.
        category_order = list(APPAREL_CATEGORIES)
        if any(apparel_by_slug.get(it["slug"], {}).get("caps-hats")
               for it in items):
            category_order.append(("caps-hats", "Caps & Hats"))
        categories = [label for cat, label in category_order
                      if any(apparel_by_slug.get(it["slug"], {}).get(cat)
                             for it in items)]
        counts = {}
        for groups in apparel_by_slug.values():
            for cat, rows in groups.items():
                for row in rows:
                    key = (cat, str(row.get("garment", "")))
                    counts[key] = counts.get(key, 0) + 1
        styles_by_cat = {}
        for (cat, style), _n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0][1])):
            styles_by_cat.setdefault(cat, []).append(style)
        captured = MAYZING_APPAREL_CAPTURED
    counts = {}
    for groups in apparel_by_slug.values():
        for cat, rows in groups.items():
            for row in rows:
                key = (str(cat), str(row.get("garment", "")))
                counts[key] = counts.get(key, 0) + 1
    return {"categories": categories, "styles_by_cat": styles_by_cat,
            "apparel_by_slug": apparel_by_slug, "captured": captured,
            "counts": counts}


def girly_logo(href, cre=None):
    """The creator's own script lockup, drawn from ``cre['girly']``.

    Bella's record only names ``hero_script``, so her lockup reads
    "Bella’s ♡ COLLECTION" (heart mark). The script line is the creator's name,
    so its first letter is upper-cased - a lockup that opened "bella’s" read
    like a label rather than a signature - and the rest stays exactly as the
    record authors it. A creator can
    override the mark with ``lockup_mark_html`` (Crystal Marie uses a small
    football instead of the heart), the serif line with ``lockup_serif`` and
    the screen-reader label with ``lockup_label``.

    ``logo_script`` decouples the lockup from the hero: both lines default to
    ``hero_script`` (one name, two places), but a creator whose hero reads
    "Elizabeth’s Collection" can keep the tight "Elizabeth" signature in the
    masthead without slipping a possessive into a 27px lockup.
    """
    g = (cre or {}).get("girly", {})
    first = (cre or {}).get("display_name", "Bella").split()[0]
    script = str(g.get("logo_script") or g.get("hero_script") or first)
    script = script[:1].upper() + script[1:]
    mark = g.get("lockup_mark_html") or "♡"
    serif = str(g.get("lockup_serif") or "COLLECTION")
    label = str(g.get("lockup_label") or f"{first}’s Collection home")
    return (
        f'<a class="logo glogo" href="{href}" aria-label="{esc(label)}">'
        '<span class="glogo-lockup"><span class="glogo-top">'
        f'<span class="glogo-script">{esc(script)}</span>'
        f'<span class="glogo-heart" aria-hidden="true">{mark}</span></span>'
        f'<span class="glogo-serif">{esc(serif)}</span></span></a>'
    )


def girly_nav(cre, has_apparel=True, has_custom=True):
    """The girly pages' local nav.

    Both optional entries point at a section that only some lockers carry, so
    each one is emitted only when the page it is being drawn for really has the
    target:

    * ``#apparel`` - the apparel-category tiles, which exist only when a
      captured partner catalogue says which garments each design listed. A
      locker curated from this site's own catalogue has no such matrix, so the
      link would be a dead anchor.
    * ``#custom-form`` - the custom-design inquiry form, which ships whenever
      the creator record carries a ``custom`` block. It sits at the very bottom
      of the page, so the menu is the only way to reach it without scrolling
      the whole grid.

    A creator can also drop either entry by naming it in ``girly.nav_hide``
    (e.g. ``["custom"]``) without any code change, and rename the bar for screen
    readers with ``girly.nav_label`` - the default uses the first name only,
    which is too informal for a creator who brands herself by her full name
    (Laquala Royal's "Laquala Royal’s Collection").
    """
    first = cre["display_name"].split()[0]
    nav_label = str((cre.get("girly") or {}).get("nav_label")
                    or f"{first}’s Collection")
    hide = {str(v) for v in ((cre.get("girly") or {}).get("nav_hide") or [])}
    links = ['<a href="/">Home</a>', '<a href="#locker">Shop</a>']
    if has_apparel and "apparel" not in hide:
        links.append('<a href="#apparel">Collections</a>')
    links.append('<a href="#about">About</a>')
    if has_custom and "custom" not in hide:
        links.append('<a href="#custom-form">Custom Design</a>')
    return (f'<nav class="bellanav" aria-label="{esc(nav_label)}">'
            '<div class="wrap bellanav-links">' + "".join(links) + '</div></nav>')

# The platforms' own marks, for a creator who wants logos in the social row
# instead of the standard emoji (``girly.social_icons``). Drawn inline: no icon
# font, no network request, and they inherit the link's colour.
_SOCIAL_ICONS = {
    "facebook": (
        '<path d="M15.6 21.3v-7.2h2.4l.4-2.9h-2.8V9.3c0-.8.2-1.4 1.4-1.4h1.5V5.3'
        'c-.3 0-1.2-.1-2.2-.1-2.2 0-3.7 1.3-3.7 3.8v2.2h-2.5v2.9h2.5v7.2z"/>'),
    "instagram": (
        '<rect x="3.2" y="3.2" width="17.6" height="17.6" rx="5.1"/>'
        '<circle cx="12" cy="12" r="4.1"/>'
        '<circle cx="17.2" cy="6.9" r="1.15" fill="currentColor" stroke="none"/>'),
    "tiktok": (
        '<path d="M16.6 3h-2.9v11.5a2.6 2.6 0 1 1-2-2.5V9.1a5.6 5.6 0 1 0 4.9 5.6V8.5'
        'a6.4 6.4 0 0 0 3.5 1.1V6.7a3.6 3.6 0 0 1-3.5-3.7z"/>'),
    # the X logo itself, not the bird that the emoji row stands in for it
    "x": (
        '<path d="M18.901 1.153h3.68l-8.04 9.19L24 22.846h-7.406l-5.8-7.584-6.638 7.584H.474'
        'l8.6-9.83L0 1.154h7.594l5.243 6.932ZM17.61 20.644h2.039L6.486 3.24H4.298Z"/>'),
}


def _social_icon(name):
    """One brand mark, or "" when the name has no drawing (emoji is used then)."""
    body = _SOCIAL_ICONS.get(str(name or "").strip().lower())
    if not body:
        return ""
    stroke = ' stroke="currentColor" stroke-width="1.75" fill="none"' if name == "instagram" else ""
    return (f'<span class="gsocial-icon" aria-hidden="true"><svg viewBox="0 0 24 24"'
            f' width="17" height="17" role="presentation"{stroke}>{body}</svg></span>')


def girly_socials(cre, top=False):
    """The creator's own social accounts, as an emoji-led row of pills.

    A creator locker drops the sitewide footer, so a visitor who likes what
    they see has nowhere to follow the person behind it. ``girly.social`` is a
    list of records - ``name``, ``emoji``, ``url``, ``handle`` and an optional
    ``label`` - and each one renders as a link that opens in a new tab.

    The emoji is decoration, not the label: it is ``aria-hidden`` and every
    link carries a spoken label ("Yvette on X, @bougiesports") plus the handle
    in text, so the row is usable with a screen reader and readable when a
    platform's emoji font is missing. Only http(s) URLs are accepted; anything
    else is skipped rather than rendered as a broken link.

    ``top=True`` renders the compact variant that lives in the header row,
    before the search (``gsocial-top``): same links, same labels, smaller
    pills, and the heading/handle drop out on narrow viewports where the logo
    and the search button need the width.
    """
    records = ((cre or {}).get("girly") or {}).get("social") or []
    # ``social_text: False`` keeps the pill to its emoji - the owner of one
    # locker wants the row to read as three glyphs, not three labelled links.
    # The spoken label stays either way, and it moves to ``title`` so a mouse
    # or long-press still names the platform.
    social_text = bool(((cre or {}).get("girly") or {}).get("social_text", True))
    # ``social_icons: True`` swaps the standard emoji for the platform's own
    # mark (see _SOCIAL_ICONS). Records without a known ``icon`` keep the emoji.
    social_icons = bool(((cre or {}).get("girly") or {}).get("social_icons", False))
    links = []
    for rec in records:
        url = str((rec or {}).get("url") or "").strip()
        name = str((rec or {}).get("name") or "").strip()
        if not name or not url.lower().startswith(("http://", "https://")):
            continue
        emoji = str(rec.get("emoji") or "")
        icon = _social_icon(rec.get("icon")) if social_icons else ""
        handle = str(rec.get("handle") or "")
        label = str(rec.get("label") or f"{cre.get('display_name', name)} on {name}")
        if handle:
            label = f"{label}, {handle}"
        links.append(
            f'\n    <li><a class="gsocial-link" href="{esc(url)}"'
            ' target="_blank" rel="noopener noreferrer"'
            f' aria-label="{esc(label)} (opens in a new tab)"'
            + ("" if social_text else f' title="{esc(label)}"')
            + '>'
            + (icon or f'<span class="gsocial-emoji" aria-hidden="true">{esc(emoji)}</span>')
            + (f'<span class="gsocial-name">{esc(name)}</span>'
               + (f'<span class="gsocial-handle">{esc(handle)}</span>' if handle else "")
               if social_text else "")
            + '</a></li>')
    if not links:
        return ""
    heading = str(((cre or {}).get("girly") or {}).get("social_heading")
                  or "Follow along")
    if top:
        return (f'\n   <div class="gsocial gsocial-top">\n'
                f'    <p class="gsocial-head">{esc(heading)}</p>\n'
                f'    <ul class="gsocial-list">{"".join(links)}\n    </ul>\n'
                '   </div>')
    return (f'\n   <div class="gsocial">\n'
            f'    <p class="gsocial-head">{esc(heading)}</p>\n'
            f'    <ul class="gsocial-list">{"".join(links)}\n    </ul>\n'
            '   </div>')


def _girly_body(cre, c, items, track):
    """Render the clean, product-first creator locker (Bella's layout).

    Two catalogue shapes feed it, and both end on a real product page:

    * ``store_catalogue`` - the creator's own partner storefront (Bella on
      Silent Touch). Records stay scoped to the creator entry, and every card
      hands off to that store's listing with attribution.
    * the site's own model catalogue - a locker curated from one Gridiron
      Locker collection (Crystal Marie's Browns collection). Cards open the
      local product page, so the visitor keeps the store's own checkout and the
      discount is redeemed where the order is actually placed.

    Copy, palette and lockup all come from the record (``girly`` / ``skin``),
    so nothing here assumes the Michigan collection or a partner store.
    """
    g = cre.get("girly", {})
    catalog = cre.get("store_catalogue") or {}
    first = cre["display_name"].split()[0]
    # A card hands off to a partner store only when its item carries one.
    external = any(bool(it.get("external_store")) for it in items)
    store_name_raw = (catalog.get("name") or "the store") if catalog else ""
    store_url_raw = (catalog.get("url") or "") if catalog else ""
    # A locker curated from this site's own catalogue carries no store record,
    # but its cards still hand off to the shop that fulfils the order - so the
    # shop host is read from the supplier links themselves.
    if not store_url_raw:
        host = supplier_host(items)
        store_name_raw = host
        store_url_raw = f"https://{host}" if host else ""
    store_name = esc(store_name_raw)
    store_url = esc(store_url_raw)
    # An empty ``hero_facts`` drops the line entirely - the markup follows, so
    # a locker that carries nothing there does not ship an empty paragraph.
    facts = str(g.get("hero_facts", "{n} designs")).replace("{n}", str(len(items))).strip()
    facts_line = f'<p class="gbanner-facts">{esc(facts)}</p>' if facts else ""
    script = esc(g.get("hero_script", first))
    title = esc(g.get("hero_title", cre["page_name"]))

    # Creator promo code (data/creators.json ``promo``). Bella's whole
    # collection checks out on Silent Touch. All three placements keep their
    # wording short ("at checkout") with no store name - the owner asked for
    # no Silent Touch in the promo copy - while the prose beside them still
    # names that store, so the page never implies the code works on this
    # site. The banner is the primary placement (it sits above the hero, in
    # the first viewport), the collection reminder restates the offer at the
    # top of the grid, and the store note repeats it beside the hand-off. The
    # code itself is a real button that app.js makes copyable; without JS it
    # stays visible and selectable, so the offer is never hidden behind
    # behaviour.
    promo = cre.get("promo") or {}
    promo_code = str(promo.get("code") or "")
    promo_pct = promo.get("pct")
    promo_active = bool(promo_code and promo_pct)
    promo_bar = promo_line = promo_note = ""
    if promo_active:
        code = esc(promo_code)
        try:
            pct = esc(f"{float(promo_pct):g}")   # 10.0 -> "10"
        except (TypeError, ValueError):
            pct = esc(str(promo_pct))
        promo_bar = f"""
<aside class="gpromobar" aria-label="Promo code {code}">
 <div class="wrap gpromobar-in">
  <span class="gpromobar-offer"><strong>{pct}% off</strong> your order</span>
  <span class="gpromobar-rule" aria-hidden="true"></span>
  <span class="gpromobar-use">Use code
   <button class="gpromobar-code" type="button" data-copy-code="{code}" aria-label="Copy promo code {code}">
    <span class="gpromobar-code-value">{code}</span>
    <span class="gpromobar-copy" aria-hidden="true">Copy</span>
   </button>
   at checkout</span>
  <span class="gpromobar-status" role="status" aria-live="polite"></span>
 </div>
</aside>"""
        promo_line = (f'<p class="gcollection-promo"><span>{pct}% off</span> with code '
                      f'<strong>{code}</strong> at checkout</p>')
        promo_note = (f'<span class="gstore-promo">{pct}% off your order with '
                      f'code <strong>{code}</strong> at checkout.</span> ')
    def category_icon(label):
        if any(word in label.casefold() for word in ("cap", "hat")):
            path = '<path d="M3 15c1.8-4.4 5-7 9-7s7.2 2.6 9 7H3Z"/><path d="M3 15h12c0 3-3.4 4-7.3 4-2.8 0-4.7-1-4.7-2.5"/>'
        else:
            path = '<path d="m7 5 5 2 5-2 5 4-3 4-2-1v8H7v-8l-2 1-3-4 5-4Z"/><path d="m7 5 1.5 4L12 11l3.5-2L17 5"/>'
        return (f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                f'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" '
                f'aria-hidden="true">{path}</svg>')

    # Apparel categories are real BUTTONS that change the displayed garment
    # (app.js, the .gcategory-tile handler) - and they never invent availability.
    # Only captured store-catalogue listings or explicit creator-scoped
    # listings ship; the payload below carries each listing's own signed
    # mockup and product page. Designs without a listing leave the grid entirely,
    # so a category shows exactly what that locker can sell (a t-shirt is never
    # shown as a tank top and no greyed-out card dilutes the result). Any
    # category with multiple styles gets its own second row of buttons, and a
    # category with no listing says "not listed yet" instead of swapping.
    grid_id = "gcollectionGrid"
    # One derivation for both locker flavours: a captured partner catalogue
    # (Bella) or this site's own collection matrix (Crystal Marie). See
    # creator_apparel() - a category only appears when a real listing backs it.
    # A creator page sits at /<collection>/<creator>/ - two hops from the site
    # root today, but the depth is derived so a shallower page still resolves.
    root = "../" * max(1, len([p for p in str(cre.get("page_slug", "")).split("/") if p]))
    apparel = creator_apparel(cre, items, prefix=root)
    categories = apparel["categories"]
    cat_slug = {label: slugify(label) for label in categories}
    styles_by_cat = apparel["styles_by_cat"]
    apparel_by_slug = apparel["apparel_by_slug"]
    captured = apparel["captured"]
    total_designs = len(items)
    style_counts = apparel["counts"]

    def count_label(garment, cat):
        tpl = str(g.get("garment_count_label",
                        "listed by {n} of {total} designs in the {date} check"))
        return (tpl.replace("{n}", str(style_counts.get((cat, garment), 0)))
                   .replace("{total}", str(total_designs))
                   .replace("{date}", captured))
    def cat_flag(cat):
        if styles_by_cat.get(cat):
            return ""
        return esc(str(g.get("category_flag_none", "not listed yet")))
    def cat_default(cat):
        styles = styles_by_cat.get(cat) or []
        if not styles:
            return ""
        # A collection-backed locker matches its tiles by category (app.js,
        # data-apparel-loose), so a single design's label is not a filter value:
        # prefer the category's own name ("Hoodies" -> "Hoodies") and fall back
        # to the most-listed style.
        loose_name = next((label for label in categories
                           if cat_slug.get(label) == cat), cat)
        if not catalog:
            return loose_name          # the tile filters by category, not style
        return styles[0]
    def category_tile(label):
        cat = cat_slug[label]
        flag = ""
        if not styles_by_cat.get(cat):
            flag = f'<span class="gcategory-flag">{cat_flag(cat)}</span>'
        return (f'<button class="gcategory-tile" type="button" data-gcat="{cat}" '
                f'data-gstyle="{esc(cat_default(cat))}" '
                f'aria-controls="{grid_id}" aria-pressed="false">{category_icon(label)}'
                f'<span>{esc(label)}</span>{flag}</button>')
    category_buttons = "".join(category_tile(label) for label in categories)
    # The second row of buttons: every category that lists more than one style
    # (in practice the five t-shirt listings). Each button carries the style it
    # shows and the number of designs that listed it.
    style_chips = "".join(
        f'<button class="gstyle-chip" type="button" data-gcat="{cat_slug[label]}" '
        f'data-gstyle="{esc(style)}" aria-controls="{grid_id}" aria-pressed="false">'
        f'<span class="gstyle-name">{esc(style)}</span>'
        f'<span class="gstyle-count" aria-hidden="true">{style_counts.get((cat_slug[label], style), 0)}</span>'
        f'<span class="gstyle-sr">{esc(count_label(style, cat_slug[label]))}</span>'
        f'</button>'
        for label in categories
        for style in styles_by_cat.get(cat_slug[label], [])
        if len(styles_by_cat.get(cat_slug[label], [])) > 1)
    # The page deliberately carries no standing caveat paragraph, no live
    # status line and no per-card "Showing {style}" badge: the pressed tile,
    # the swapped mockup and each design's own product page say everything the
    # shopper needs (the pink card badge was removed on request).
    garment_row_heading = str(g.get("garment_row_heading", "Apparel styles"))
    style_row = ""
    if style_chips:
        style_row = (
            f'<div class="gstyle-row" id="gstyleRow" role="group" '
            f'aria-label="{esc(garment_row_heading)}" '
            f'hidden>{style_chips}</div>')

    # Card copy is data-driven: Bella's default kicker/label wording is kept so
    # her page renders byte-identically, while a locker curated from this
    # site's own catalogue can name its own creator and its own hand-off.
    card_kicker_tpl = str(g.get("card_kicker", "BELLA’S PICK {n}"))
    cards = []
    for idx, it in enumerate(items):
        href = esc(creator_item_href(it, track))
        image = esc(it["front"])
        back_image = esc(it["back"])
        name = esc(it["name"])
        slug = esc(it["slug"])
        alt = esc(f'{it["name"]} design on a {it["garment"].lower()}')
        # A card leaves this site (it opens the shop's own product page), so
        # the hand-off attributes come from the href itself, not the record
        # shape: a new tab, a spoken warning, and the outward arrow.
        item_external = (bool(it.get("external_store"))
                         or href.startswith(("http://", "https://")))
        link_attrs = (' target="_blank" rel="noopener noreferrer"'
                      if item_external else "")
        view_where = ((f"on {store_name or 'the store'} (opens in a new tab)")
                      if item_external else "on its product page")
        view_icon = "↗" if item_external else "→"
        link_label = str(g.get("card_link_label")
                         or ("Explore available styles" if item_external
                             else "See sizes & price"))
        # data-gcat lists only the categories this design actually listed when
        # the store was captured, so the ids on the card never overstate it.
        design_cats = " ".join(
            cat_slug[label] for label in categories
            if apparel_by_slug.get(str(it["slug"]), {}).get(cat_slug[label]))
        gcat_attr = f' data-gcat="{design_cats}"' if design_cats else ""
        cards.append(
            f'<article class="gproduct" data-slug="{slug}" data-creator="{track}"'
            f'{gcat_attr}>'
            f'<a class="gproduct-art" href="{href}"{link_attrs} '
            f'aria-label="View {name} {view_where}">'
            f'<img class="main" src="{image}" alt="{alt}" width="500" height="500" '
            f'loading="lazy" decoding="async">'
            f'<img class="alt" src="{back_image}" alt="" role="presentation" aria-hidden="true" width="500" height="500" '
            f'loading="lazy" decoding="async">'
            f'<span class="gproduct-art-cta">View design <span aria-hidden="true">{view_icon}</span></span>'
            f'</a>'
            f'<div class="gproduct-body">'
            f'<p class="gproduct-kicker">{esc(card_kicker_tpl.replace("{n}", f"{idx + 1:02d}"))}</p>'
            f'<h3>{name}</h3>'
            f'<div class="gproduct-meta"><span>{esc(it["garment"])}</span><b>${it["price"]:.2f}</b></div>'
            f'<a class="gproduct-link" href="{href}"{link_attrs}>'
            f'{esc(link_label)} <span aria-hidden="true">{view_icon}</span></a>'
            f'</div></article>'
        )


    # data-apparel carries the captured matrix to the page: per design slug,
    # per category slug, the listings that design's product pages actually
    # showed. Each entry keeps the garment label, the signed w:500 mockup,
    # the signed w:500 back view, the attributed URL and the formatted USD
    # price of that listing. It is HTML-escaped exactly once: the browser
    # decodes the attribute, JSON.parse reads it back and app.js never
    # re-escapes a value.
    def row_price(row):
        """The listing's own price, in the "$12.34" form the cards print.

        A captured partner catalogue stores ``price_usd``; the collection
        matrix stores the price the Mayzing category page rendered.
        """
        if row.get("price_usd") not in (None, ""):
            try:
                return f"${float(row['price_usd']):.2f}"
            except (TypeError, ValueError):
                pass
        raw = str(row.get("price") or "")
        if not raw:
            return ""
        try:
            return f"${float(raw):.2f}"
        except ValueError:
            return raw if raw.startswith("$") else f"${raw}"

    def row_url(row):
        """Where that exact garment is bought, still attributed to the creator.

        A supplier URL is tagged with ?creator= + UTM by creator_item_href; a
        local /shop/ path is hopped to this page's depth and gains the same
        creator parameter, so the swap never loses attribution.
        """
        source = str(row.get("url") or "")
        if not source:
            return ""
        if source.startswith(("http://", "https://")):
            return creator_item_href({"source_url": source}, track)
        if source.startswith("/"):
            source = root + source.lstrip("/")
        sep = "&" if "?" in source else "?"
        return f"{source}{sep}creator={track}"

    apparel_payload = {}
    for slug, groups in apparel_by_slug.items():
        entries_by_cat = {}
        for cat, rows in (groups or {}).items():
            entries = []
            for row in rows:
                entries.append({
                    "garment": str(row.get("garment", "")),
                    "image": str(row.get("image", "")),
                    "back": str(row.get("back", "")),
                    "url": row_url(row),
                    "price": row_price(row),
                })
            entries = [e for e in entries if e["image"]]
            if entries:
                entries_by_cat[str(cat)] = entries
        if entries_by_cat:
            apparel_payload[str(slug)] = entries_by_cat
    apparel_attr = esc(json.dumps(apparel_payload, ensure_ascii=False,
                                  separators=(",", ":")))

    custom = g.get("custom") or {}
    custom_section = ""
    if custom:
        # The custom-design inquiry gets the same visual weight the main
        # site's custom-design section has: the custom-tee photo beside the
        # form, so "tell us about your idea" reads as a proper offer instead
        # of a bare form. The promotional note stays independently hidden by
        # hide_custom_note.
        if g.get("hide_custom_note", False):
            note_html = ""
        else:
            note_html = (f""" <div class="gcustom-note">
  <span class="gkicker">{esc(custom.get("overline", ""))}</span>
  <h2 class="gcustom-title">{esc(custom.get("heading", ""))}</h2>
  <p class="gcustom-pitch">{esc(custom.get("pitch", ""))}</p>
  <p class="gcustom-dream">{esc(custom.get("dream_line", ""))}</p>
  <a class="gbtn gbtn-maize custom-link" data-placement="girly_band" href="#custom-form">{esc(custom.get("cta", ""))} <span aria-hidden="true">&rarr;</span></a>
 </div>
""")
        custom_subject = str(custom.get(
            "subject", "New Custom Design Request from Bella's Michigan Locker"))
        team_choices = [str(t) for t in (custom.get("team_options") or [c["short"]])]
        team_options_html = "".join(
            f"<option>{esc(t)}</option>" for t in team_choices)
        custom_section = (f"""<section id="custom" class="gcustom"><div class="wrap">
{note_html} <div class="gcustom-grid">
  <div class="gcustom-img">
   <img src="/img/custom-tee1.jpg"{img_srcset("/img/custom-tee1.jpg")} alt="Custom t-shirt design - make your own fan apparel"
    loading="lazy" decoding="async" width="1024" height="1536">
  </div>
  <div class="gcustom-formwrap" id="custom-form">
  <form id="customForm" class="gcustom-form" method="POST"
   action="https://formsubmit.co/{CONTACT_EMAIL}"
   data-formsubmit="1" aria-label="Custom design request form">
   <div class="gform-head">{esc(custom.get("form_head", ""))}</div>
   <p class="gform-free">{esc(custom.get("free_note", ""))}</p>
   <input type="hidden" name="_subject" value="{custom_subject.replace('"', "&quot;")}">
   <input type="hidden" name="_template" value="table">
   <input type="hidden" name="_captcha" value="false">
   <input type="text" name="_honey" style="display:none" tabindex="-1" autocomplete="off">
   <div class="gform-row">
    <label>{esc(custom.get("field_name", "your name"))}<input type="text" name="name" required
     placeholder="{esc(custom.get("ph_name", ""))}" autocomplete="name"></label>
    <label>{esc(custom.get("field_email", "your email"))}<input type="email" name="email" required
     placeholder="{esc(custom.get("ph_email", ""))}" autocomplete="email"></label>
   </div>
   <label class="gform-idea"><span>{esc(custom.get("field_idea", "your idea"))} <span class="greq">*</span></span><textarea name="idea" rows="3" required
    placeholder="{esc(custom.get("ph_idea", ""))}"></textarea></label>
   <div class="gform-row">
    <label><span>{esc(custom.get("field_team", "team / theme"))} <span class="greq">*</span></span><select name="team" required>
     <option value="">Choose</option>{team_options_html}</select></label>
    <label>{esc(custom.get("field_garment", "product type"))}<select name="garment">
     <option value="">pick one</option><option>T-Shirt</option><option>Hoodie</option>
     <option>Sweatshirt</option><option>Long Sleeve</option><option>Tank Top</option>
     <option>Cap</option><option>Hat</option><option>Mug</option><option>Other</option></select></label>
   </div>
   <label>{esc(custom.get("field_colors", "preferred colors (optional)"))}<input type="text" name="colors"
    placeholder="{esc(custom.get("ph_colors", ""))}" autocomplete="off"></label>
   <label>{esc(custom.get("field_details", "anything else?"))}<textarea name="details" rows="2"
    placeholder="{esc(custom.get("ph_details", ""))}"></textarea></label>
   <button class="gbtn gbtn-maize gform-btn" type="submit">{esc(custom.get("submit", "Send inquiry"))} <span aria-hidden="true">&rarr;</span></button>
   <p class="gformmsg formmsg" id="formmsg" aria-live="polite">{esc(custom.get("reply_note", ""))}</p>
  </form>
  </div>
 </div>
</div></section>""")

    # The apparel tiles only exist when a captured partner catalogue says which
    # garments each design listed. A locker curated from this site's own
    # collection has no such matrix (Mayzing sells one garment per design and
    # the product page is where that is confirmed), so the whole section - and
    # the nav anchor that points at it - is omitted rather than shipped empty.
    apparel_section = ""
    if categories:
        apparel_heading = str(g.get("apparel_heading",
                                    "APPAREL OPTIONS ON SILENT TOUCH" if catalog
                                    else "APPAREL OPTIONS ON GRIDIRON LOCKER"))
        apparel_section = f"""<section id="apparel" class="gcategory-row" aria-label="Shop by apparel style"><div class="wrap">
 <p class="gcategory-heading" id="gcatHeading">{esc(apparel_heading)}</p>
 <div class="gcategory-tiles" role="group" aria-labelledby="gcatHeading">{category_buttons}</div>
 {style_row}
</div></section>
"""
    # A locker fed by the collection matrix has several styles per category, so
    # its tiles match by category (see the app.js block); a store-captured
    # locker keeps exact-style matching.
    loose_attr = "" if catalog else ' data-apparel-loose="1"'
    grid_attrs = (f' data-apparel="{apparel_attr}"{loose_attr}'
                  if apparel_payload else "")

    # Where a design opens is stated once, under the grid. A partner-store
    # locker names that store (Bella's cards leave this site); a locally
    # curated locker keeps the visitor on the product page, so it must not
    # promise a hand-off that does not happen.
    note_override = str(g.get("store_note") or "")
    if note_override:
        store_note = promo_note + esc(note_override)
    elif external:
        store_note = (f'{promo_note}Each design opens on <a href="{store_url}" '
                      f'target="_blank" rel="noopener noreferrer">{store_name}</a>. '
                      'Available apparel, colours, sizes and current prices are '
                      'confirmed on its product page.')
    elif store_url:
        store_note = (f'{promo_note}Each design opens its product page on '
                      f'<a href="{store_url}" target="_blank" '
                      f'rel="noopener noreferrer">{store_name}</a>, the shop that '
                      'prints and ships every order. Sizes, the current price and '
                      'checkout are confirmed there.')
    else:
        store_note = promo_note + esc("Each design opens its own product page, "
                                      "where the sizes, the current price and "
                                      "checkout are confirmed.")
    # The collection head may count itself: ``{n}`` is the number of designs
    # actually in this locker, so "ALL 34 BROWNS DESIGNS" stays true as the
    # catalogue grows or a design is retired.
    def counted(key, default):
        return str(g.get(key, default)).replace("{n}", str(len(items)))

    collection_overline = counted("collection_overline", "THE COLLECTION")
    collection_heading = counted("collection_heading", "Bella’s Michigan Designs")
    collection_desc = counted("collection_desc", "")
    about_heading = counted("about_heading", "Bella’s Michigan Collection")
    # The ``<strong>`` lead-in is markup; ``legal`` is the sentence that
    # follows it, so a creator only supplies the rights-holder clause.
    legal = str(g.get("legal",
        "Gridiron Locker is not affiliated with, endorsed by or licensed by the "
        "University of Michigan, the NCAA or any player. All trademarks belong "
        "to their respective owners."))

    # ``skin`` selects a palette for the shared girly skin (src/style.css):
    # Bella ships no skin and keeps her cream/pink default, Crystal Marie's
    # Browns locker asks for data-theme="browns" and gets the browns palette.
    skin = cre.get("skin")
    theme_attr = f' data-theme="{esc(str(skin))}"' if skin else ""

    # Banner art is replaced in place (same filename), so the URL carries the
    # creator's ``hero_v`` cache version exactly like the team banners' ?v=N.
    # Without it a visitor who saw the previous banner keeps the old photo from
    # their browser/CDN cache - the HTML updates, the artwork does not.
    hero_path = url_safe(g.get("hero_image", cre.get("hero", "")))
    hero_v = g.get("hero_v")
    if hero_v not in (None, ""):
        hero_path += f"{'&' if '?' in hero_path else '?'}v={hero_v}"
    hero_image = esc(hero_path)
    hero_alt = esc(g.get("hero_alt", cre.get("hero_alt", "")))
    # The banner's store link is optional. It points at the same storefront the
    # design cards and the note under the grid already open, so a creator can
    # hide it with ``hide_banner_store_link`` and keep the anchor CTA beside it;
    # the store notes elsewhere on the page are deliberately unaffected.
    # Only a partner-store locker has somewhere to send this link; a locally
    # curated one would render an empty href, so it is suppressed outright.
    if g.get("hide_banner_store_link", False) or not external:
        banner_store_link = ""
    else:
        banner_store_link = (
            f'\n    <a class="gbanner-link" href="{store_url}" target="_blank"'
            f' rel="noopener noreferrer">Visit {store_name}'
            ' <span aria-hidden="true">↗</span></a>')
    # A creator can drop the kicker or the standfirst entirely (empty string);
    # the markup then disappears rather than leaving an empty paragraph. The
    # <h1> always stays: it is the page's only heading.
    _kick = str(g.get("hero_kicker") or "").strip()
    _sub = str(g.get("hero_sub", cre.get("sub", "")) or "").strip()
    kicker_line = f'<p class="gbanner-kicker">{esc(_kick)}</p>' if _kick else ""
    sub_line = f'<p class="gbanner-sub">{esc(_sub)}</p>' if _sub else ""

    return f"""
<main id="main" class="jlock jlock-girly"{theme_attr}>{promo_bar}
<section class="gbanner"><div class="wrap">
 <div class="gbanner-panel">
  <img class="gbanner-photo" src="{hero_image}" alt="{hero_alt}" width="{cre['hero_w']}" height="{cre['hero_h']}"
   fetchpriority="high" decoding="async">
  <div class="gbanner-copy">
   <div class="gbanner-copy-inner">
   {kicker_line}
   <h1 class="gbanner-title"><span class="gscript">{script}</span><span class="gtitle">{title}</span></h1>
   {sub_line}
   {facts_line}
   <div class="gbanner-actions">
    <a class="gbtn gbtn-maize" href="#locker">{esc(g.get('hero_cta', 'Shop the collection'))}</a>{banner_store_link}
   </div>
   </div>
  </div>
 </div>
</div></section>

{apparel_section}
<section id="locker" class="gcollection"><div class="wrap">
 <div class="gcollection-head">
  <p class="goverline">{esc(collection_overline)}</p>
  <h2>{esc(collection_heading)}</h2>
  {("  <p>" + esc(collection_desc) + "</p>") if collection_desc else ""}
  {promo_line}
 </div>
 <div class="ggrid" id="{grid_id}"{grid_attrs}>{"".join(cards)}</div>
 <p class="gstore-note">{store_note}</p>
</div></section>

{custom_section}

<section id="about" class="gdisclosure"><div class="wrap">
 <div class="gabout-copy">
  <p class="goverline">ABOUT THE COLLECTION</p>
  <h2>{esc(about_heading)}</h2>
  <p>{esc(cre.get('collab_note', ''))}</p>
 </div>
 <p class="glegal"><strong>Independent fan-made apparel.</strong> {esc(legal)}</p>
</div></section>
</main>"""

def page_creator(ckey="joe"):
    """Creator collaboration page (e.g. Joe's / Bella's Michigan Locker).

    A creator gets ONE permanent, addressable destination
    (``/{page_slug}/``, e.g. /michigan/joe/) that they link from social
    media. The page is a premium, team-coloured shopping surface for the
    creator's hand-picked designs (data/creators.json: ``picks`` /
    ``featured``), and it is the attribution root of the collaboration:

    * every internal product link carries ``?creator=<ID>`` so the
      product page refreshes the persistent ``gl_creator`` cookie, and
    * assets/app.js then tags the outbound Viralstyle hand-off on ANY
      page with ``creator=<ID>`` + UTM, so orders stay attributed to the
      creator for the cookie window (90 days) - direct link, organic
      search, bookmark or deep link.

    The commission rate in the creator record is INTERNAL: it documents
    what the owner owes the creator (net product sales, excl. taxes /
    shipping / refunds / cancellations / chargebacks) and never renders
    on the customer-facing page.
    """
    cre = CREATORS.get(ckey)
    if not cre:
        return
    ckey_col = cre["collection_key"]
    c = COLLECTIONS[ckey_col]
    items = creator_items(cre)
    if not items:
        print(f"creator {ckey!r}: no live picks - page skipped")
        return
    track = (cre.get("attribution") or {}).get("creator_id") or cre["id"]
    path = f"/{cre['page_slug']}/"
    display = cre["display_name"]
    first = display.split()[0]
    possessive = cre.get("possessive", "their")
    promo = cre.get("promo")
    promo_code = (promo or {}).get("code")
    promo_pct = (promo or {}).get("pct")
    prices = sorted(x["price"] for x in items)
    minp, maxp = prices[0], prices[-1]
    cre_page_desc = cre.get("page_desc") or (
        f"{cre['page_name']}: {c['short']} designs hand-picked by {display}. "
        f"Printed on demand and shipped worldwide.")
    types = sorted({x["garment"] for x in items})
    feat_slugs = [s for s in cre.get("featured", []) if s in {x["slug"] for x in items}]
    by_slug = {x["slug"]: x for x in items}
    feat = [by_slug[s] for s in feat_slugs] or items[:4]
    kw = cre.get("keywords") or ["michigan football shirt", "go blue t-shirt",
                                 "ann arbor football gear", "michigan slogan tee",
                                 "maize and navy tee", "wolverines fan gear"]
    h1_words = cre["page_name"].upper().split()
    h1 = " ".join(h1_words[:-1]) + f' <span class="jgold">{h1_words[-1]}</span>'
    offer_html = ""
    if promo and promo_code:
        offer_html = (f'   <div class="joffer">\n'
                      f'    <span class="joffer-off">{promo_pct}% OFF YOUR ORDER</span>\n'
                      f'    <span class="joffer-code">USE CODE: {promo_code}</span>\n'
                      f'    <span class="joffer-note">Enter the code at checkout.</span>\n'
                      f'   </div>\n')

    def jlink(it):
        """Link to the local PDP or direct store listing with creator UTMs."""
        return creator_item_href(it, track)

    def jcard(it, cls, eager=False):
        lazy = hint(eager)
        tag = {"player": "Player Story", "retro": "Vintage", "funny": "Culture"}.get(it["theme"], "Game Day")
        href = jlink(it)
        external_attrs = (' target="_blank" rel="noopener noreferrer"'
                          if it.get("external_store")
                          or href.startswith(("http://", "https://")) else "")
        return (f'<a class="{cls}" href="{esc(href)}"{external_attrs} '
                f'data-slug="{it["slug"]}" data-price="{it["price"]:.2f}" '
                f'data-creator="{track}" data-collection="{ckey_col}">'
                f'<span class="jph"><img class="main" src="{esc(it["front"])}" '
                f'alt="{card_alt(it)}" '
                f'width="530" height="630"{lazy}>'
                f'<img class="alt" src="{esc(it["back"])}" alt="" role="presentation" aria-hidden="true" '
                f'width="530" height="630" loading="lazy" decoding="async"></span>'
                f'<span class="jb">'
                f'<h3 class="jname">{esc(it["name"])}</h3>'
                f'<span class="jmeta">{esc(it["garment"])} &middot; {esc(c["short"])}</span>'
                f'<span class="jfoot"><span class="jprice">${it["price"]:.2f}</span>'
                f'<span class="jtag">{tag}</span></span>'
                f'</span>'
                f'<span class="jshop" aria-hidden="true">Shop <i>&rarr;</i></span>'
                f'</a>')

    feat_cards = "".join(jcard(it, "jfeat", eager=(n < 2)) for n, it in enumerate(feat))
    grid_cards = "".join(jcard(it, "jcard", eager=(n < 2)) for n, it in enumerate(items))

    store_catalogue = cre.get("store_catalogue") or {}
    if store_catalogue:
        store_name = store_catalogue.get("name", "the creator store")
        faq = [
            (f"What is {cre['page_name']}?",
             f"A Gridiron Locker creator page featuring {len(items)} designs selected by "
             f"{display}. Each listing opens the matching product page on {store_name}."),
        ]
        if promo and promo_code:
            faq.append((f"How do I use the {promo_code} promo code?",
                        f"Enter {promo_code} in the promo code box at {store_name} "
                        f"checkout to take {promo_pct}% off your order. The discount is "
                        f"applied by {store_name}, and each design's product page confirms "
                        f"the current styles, colours, sizes and prices."))
        faq += [
            ("Which apparel styles are available?",
             f"Availability varies by design. {store_name} lists T-shirts, hoodies, "
             "sweatshirts, long sleeves, tank tops, caps and hats store-wide, and each "
             "design's product page confirms the styles, colours and sizes that design "
             "is actually sold in."),
            ("How does ordering work?",
             f"Choose a design to open its product page on {store_name}. The current price, "
             "available apparel, colour and size are confirmed there before checkout."),
        ]
    else:
        # No store record: the cards still hand off to the shop that fulfils
        # the order, so the FAQ names that shop instead of a local page.
        order_store = supplier_host(items) or "the shop"
        faq = [
            (f"What is {cre['page_name']}?",
             f"A creator collaboration: {display}, a {cre.get('role', 'Michigan creator')}, "
             f"hand-picks designs from Gridiron Locker's {c['short']} collection and "
             f"builds this dedicated locker for {possessive} audience. It is one "
             f"permanent link - new designs are added to {first}'s locker without "
             f"ever changing it."),
        ]
        if promo and promo_code:
            faq.append((f"How do I use {first}'s discount code?",
                        f"Enter the code {promo_code} at checkout for {promo_pct}% off "
                        f"your order. It applies to the designs in this locker."))
        # The disclaimer names the rights holders this locker belongs to: a
        # Browns locker must never inherit the Michigan affiliation story.
        # Records without ``rights_holder`` keep the Michigan clause (Joe's
        # page renders byte-identically).
        rights_holder = (cre.get("rights_holder")
                         or "the University of Michigan, the NCAA or any player")
        faq += [
            (f"Are these officially licensed {c['short']} products?",
             "No. Everything here is independent, fan-made artwork. Gridiron Locker "
             f"is not affiliated with, endorsed by or licensed by {rights_holder}. "
             "All trademarks are the property of their respective owners."),
            ("How does ordering work?",
             f"Tap any design to open its product page on {order_store}, where the "
             "garment styles, colours, size and current price are confirmed before "
             "checkout. Items are printed on demand and shipped worldwide with "
             "tracking."),
        ]

    cb, cbs = crumbs([("Home", "/"), (c["short"], f"/{c['slug']}/"),
                      (cre["page_name"], None)], path)
    schema = [cbs,
              {"@context": "https://schema.org", "@type": "CollectionPage",
               "name": cre["page_name"], "url": DOMAIN + path,
               "description": cre_page_desc,
               "isPartOf": {"@type": "WebSite", "name": BRAND, "url": DOMAIN},
               "about": {"@type": "ItemList", "numberOfItems": len(items),
                         "itemListElement": [
                             {"@type": "ListItem", "position": n + 1,
                              "url": (x.get("buy") or x.get("source_url")
                                      or DOMAIN + f"/shop/{x['slug']}/"),
                              "name": x["name"]}
                             for n, x in enumerate(items)]}},
              {"@context": "https://schema.org", "@type": "FAQPage",
               "mainEntity": [
                   {"@type": "Question", "name": q,
                    "acceptedAnswer": {"@type": "Answer", "text": a}}
                   for q, a in faq]}]
    # When the creator shares her own accounts, say so in structured data too:
    # a Person node with sameAs is how a search engine (or an AI answer engine)
    # ties this page to the person it is built with, instead of guessing from
    # her name alone.
    cre_socials = [str(rec.get("url") or "").strip()
                   for rec in ((cre.get("girly") or {}).get("social") or [])
                   if str((rec or {}).get("url") or "").lower().startswith("https://")]
    if cre_socials:
        schema.append({"@context": "https://schema.org", "@type": "Person",
                       "name": display, "url": DOMAIN + path,
                       "sameAs": cre_socials})

    desc_bits = f"{len(items)} hand-picked designs &middot; from ${minp:.2f} &middot; " \
                f"{', '.join(types[:3])} &middot; printed on demand &middot; ships worldwide"
    body = f"""
<main id="main" class="jlock">
<section class="jhero">
 <div class="wrap jhero-grid">
  <div class="jcopy">
   <span class="jeyebrow"><span class="jdiamond"></span> A Gridiron Locker &times; {display} Collaboration</span>
   <h1>{h1}</h1>
   <p class="jsub">{esc(cre['sub'])}</p>
{offer_html}   <div class="jctas">
    <a class="jbtn" href="#picks">Shop {first}'s Picks</a>
    <a class="jbtn ghost" href="/{c['slug']}/">All Michigan</a>
   </div>
   <p class="jfacts">{desc_bits}</p>
  </div>
  <div class="jart">
   <img src="{esc(url_safe(cre['hero']))}" alt="{esc(cre['hero_alt'])}"
    width="{cre['hero_w']}" height="{cre['hero_h']}" fetchpriority="high" decoding="async">
  </div>
 </div>
</section>

<section class="jintro">
 <div class="wrap">
  <span class="jeyebrow"><span class="jdiamond"></span> {first}'s Picks</span>
  <h2>A locker built by a fan</h2>
  <blockquote class="jquote">
   <p>{esc(cre['quote'])}</p>
   <cite>{first} &times; Gridiron Locker</cite>
  </blockquote>
  <p class="jnote">This is not an official Michigan store. It is a creator-curated selection of
  independent, fan-made artwork from Gridiron Locker's {c['short']} collection - hand-picked by {display}
  for {possessive} audience, printed on demand by {esc(partner_of(ckey_col))} with no warehouse stock.</p>
 </div>
</section>

<section id="picks" class="jpicks">
 <div class="wrap">
  <div class="jsechead">
   <span class="jeyebrow"><span class="jdiamond"></span> Featured</span>
   <h2>{first}'s Top Picks</h2>
   <p>Four designs {first} is most excited to see on the street this season.</p>
  </div>
  <div class="jfeat-row">{feat_cards}</div>
 </div>
</section>

<section id="locker" class="jgridsec">
 <div class="wrap">
  <div class="jsechead">
   <span class="jeyebrow"><span class="jdiamond"></span> The Locker</span>
   <h2>{first}'s {c['short']} Collection</h2>
   <p>Every design in this locker was picked by {display} from the Gridiron Locker {c['short']}
   collection - game-day tees and vintage-inspired pieces with original artwork.
   No official logos, no licensed assets: just {c['short']} football culture.</p>
  </div>
  <div class="jtrustwrap">{trust()}</div>
  <div class="jgrid">{grid_cards}</div>
 </div>
</section>

<section class="jfaq">
 <div class="wrap">
  <div class="jsechead">
   <span class="jeyebrow"><span class="jdiamond"></span> Good to know</span>
   <h2>Frequently Asked Questions</h2>
  </div>
  {"".join(f'<details class="jqa"><summary>{esc(q)}</summary><p>{esc(a)}</p></details>' for q, a in faq)}
 </div>
</section>

<section class="jcollab">
 <div class="wrap center">
  <h2>{first.upper()} &times; GRIDIRON <span class="jgold">LOCKER</span></h2>
  <p>{cre['collab_note']}</p>
 </div>
</section>

<section class="jfinal">
 <div class="wrap center">
  <span class="jeyebrow navy"><span class="jdiamond navy"></span> {first} &times; Gridiron Locker</span>
  <h2>{cre['page_name'].upper()}</h2>
  <p>More {c['short']} designs coming as we build this collection together.</p>
  <a class="jbtn navy" href="#locker">Shop The Locker</a>
 </div>
</section>
<div class="jbar">
 <span class="jbar-l"><b>{cre['page_name']}</b><span>from ${minp:.2f}</span></span>
 <a class="jbtn" href="#picks">Shop Picks</a>
</div>
</main>"""

    # Girly variant (Bella): swap the navy editorial body for the owner's
    # cream-scrapbook mockup, let her page drop the menu bar, load the two
    # Google Fonts the skin sets in <head> (Playfair Display + Caveat), hang
    # her own masthead in the logo row, and drop the sitewide footer - the
    # page ends on her own .gsign sign-off, then APP_JS_TAG so the behaviour
    # script still loads and the document still closes. Joe's record has none
    # of these flags, so his page - head, header and footer alike - renders
    # byte-identically.
    girly = cre.get("theme") == "girly"
    if girly:
        body = _girly_body(cre, c, items, track)
    # The palette a creator asks for (``skin``) is stamped on <body> as well as
    # on the locker wrapper: the header, the search button and the creator nav
    # bar render outside <main>, so the src/style.css skin rules for page
    # chrome key off this attribute. It names the PALETTE, not the creator, so
    # Crystal Marie and Amber share one block instead of one block each.
    body_attrs = f' data-creator-page="{track}"'
    _skin = cre.get("skin")
    if _skin:
        body_attrs += f' data-creator-skin="{esc(str(_skin))}"'
    hide_nav = bool(cre.get("hide_nav", False))

    URLS.append((DOMAIN + path, "0.9", "weekly"))
    # The social card points at the same artwork, so it needs the same cache
    # version as the banner (a re-shared link must unfurl the current photo).
    hero_meta = cre["hero"]
    _hero_v = (cre.get("girly") or {}).get("hero_v")
    if _hero_v not in (None, ""):
        hero_meta += f"{'&' if '?' in hero_meta else '?'}v={_hero_v}"
    write(f"{cre['page_slug']}/index.html",
          head(f"{cre['page_name']} | {BRAND}", cre_page_desc, path, hero_meta,
               schema, kw, col=ckey_col, body_attrs=body_attrs,
               extra_head=GIRLY_FONTS if girly else "")
          + header(ckey_col, hide_nav=hide_nav,
                   logo=girly_logo(path, cre) if girly else "",
                   social=girly_socials(cre, top=True) if girly else "")
          + (girly_nav(cre,
                       has_apparel=bool(creator_apparel(
                           cre, creator_items(cre))["categories"]),
                       has_custom=bool((cre.get("girly") or {}).get("custom")))
             if girly else "")
          + body + (APP_JS_TAG if girly else footer(collection=ckey_col)))


def shop_now_cta(it, placement, label="Shop Now", size="lg", block=True):
    """The one and only conversion control on a product page.

    Every CTA is instrumented identically so the funnel metric we care about -
    product landing page -> Viralstyle CTR - is measurable per placement
    (hero, mid-page, footer band, mobile sticky bar). The click fires a
    `shop_now_click` GA4 event and a legacy `viralstyle_checkout_click` event
    so historical reporting keeps working.
    """
    cls = "btn" + (" block" if block else "") + (f" {size}" if size else "")
    return (f'<a class="{cls} shopnow" href="{it["buy"]}" target="_blank" rel="noopener"'
            f' data-slug="{it["slug"]}" data-price="{it["price"]:.2f}"'
            f' data-collection="{it["col"]}" data-placement="{placement}">'
            f'{label} <span aria-hidden="true">&rarr;</span></a>')


def page_product(it):
    """One design = one SEO landing page.

    Gridiron Locker does discovery and persuasion; Viralstyle does
    configuration and the transaction. So this page carries NO style picker,
    NO size picker, NO colour picker and NO checkout button - only product
    information and a SHOP NOW hand-off. Images remain browsable (a gallery is
    not a purchase control) and every option list is presented as verified
    information about the campaign, never as something to select here.
    """
    c = COLLECTIONS[it["col"]]
    f = FACTS[it["slug"]]
    path = it["url"]
    slug = it["slug"]
    price = f"{it['price']:.2f}"
    sizes = it["sizes_avail"]
    styles = it["styles"]
    colours = it["colours"]
    theme = it["theme"] if it["theme"] in _l.THEME_CONCEPT else "classic"

    # De-duplicate the gallery. Single-image Mayzing campaigns arrived with the
    # one mockup repeated as "view 1", "view 2", so the product page showed the
    # shopper the same picture three times and called them views. Preserve
    # order, drop repeats; and when only one distinct image survives, do not
    # render a thumb strip at all - a switcher for one image is padding.
    it = dict(it)
    it["gallery"] = list(dict.fromkeys(it.get("gallery") or []))

    # When two distinct products share the same H1 (e.g. "Cle Browns" in
    # Natural vs Sand), H1s stay verbatim but SERP title/meta must be unique.
    # Qualify with colour: "Cle Browns - Natural" / "Cle Browns - Sand".
    seo_name = it["name"]
    if it["name"] in _DUP_NAMES:
        col_name = it.get("colour") or ""
        if col_name:
            seo_name = f"{it['name']} - {col_name}"

    title = _l.meta_title(seo_name, BRAND, slug=slug, col=c,
                          garment=it["garment"], theme=theme, art=it["art"])
    metad = _l.meta_description(slug, seo_name, c, it["garment"], price, styles,
                                colours, sizes, art=it["art"])
    hero_deck = _l.short_description(slug, it["name"], it["art"], c, it["garment"], theme)
    value_line = _l.value_line(slug, it["name"], it["art"], c, it["garment"], theme)
    story_html = _l.design_story(slug, f, c, it["art"], theme, it["garment"])
    why_html = _l.why_it_stands_out(slug, f, c, it["art"], theme, it["garment"])
    who_html = _l.who_its_for(slug, c, theme, it["garment"], price,
                              name=it["name"], art=it["art"], styles=styles)
    wear_html = _l.gameday_wear(slug, c, it["garment"], it["art"])
    styles_html = _l.styles_copy(slug, styles, it["garment"], col=c)
    colour_html = _l.colour_copy(colours, col=c, name=it.get("colour"), garment=it["garment"])
    size_html = _l.size_copy(slug, sizes, it["garment"], col=c, styles=styles)
    ship_html = _l.shipping_copy(VIRALSTYLE_DELIVERY_TIME,
                                 VIRALSTYLE_SHIP["shippingRate"]["value"], col=c)
    bullets = _l.details_bullets(it["garment"], styles, sizes, colours, price,
                                 features=it.get("features") or "", col=c)
    faq = _l.faqs(slug, f, c, it["garment"], price, colours, styles, sizes,
                  colour=it.get("colour"))
    kws = _l.keywords(f, c, it["garment"], it["name"])
    stage_alt = _l.image_alt(it["name"], it["art"], it["garment"], c["team"])

    # ---- gallery (informational imagery, not a configurator) --------------
    thumbs = "".join(
        f'<button class="thumb{" on" if n == 0 else ""}" data-src="{g}" type="button"'
        f' aria-label="View image {n+1} of {esc(it["name"])}">'
        f'<img src="{g}" alt="{esc(_l.image_alt(it["name"], it["art"], it["garment"], c["team"], n+1))}" '
        f'loading="lazy" width="120" height="140"></button>'
        for n, g in enumerate(it["gallery"][:10])) if len(it["gallery"]) > 1 else ""

    # ---- verified option displays ----------------------------------------
    stylelist = "".join(f'<li>{esc(s)}</li>' for s in styles)
    stylehtml = (f'<ul class="stylegrid">{stylelist}</ul>' if styles else "")

    colour_mockups = it["gallery"][2:12] if colours > 1 else []
    colourhtml = ""
    if colour_mockups:
        tiles = "".join(
            f'<button type="button" class="cwtile" data-src="{g}" '
            f'aria-label="View campaign mockup {n+1} of {esc(it["name"])}">'
            f'<img src="{g}" alt="{esc(_l.image_alt(it["name"], it["art"], it["garment"], c["team"], n+1))} '
            f'campaign mockup" loading="lazy" width="180" height="180"></button>'
            for n, g in enumerate(colour_mockups))
        colourhtml = (f'<div class="cwgrid">{tiles}</div>'
                      f'<p class="muted small">Colour previews are shown to help you choose your look. '
                      f'Final colour selection is made on {it["partner"]}.</p>')

    chart_rows = "".join(
        f"<tr><td>{s}</td><td>{SIZE_CHART[s][0]}</td><td>{SIZE_CHART[s][1]}</td></tr>"
        for s in sizes if s in SIZE_CHART)
    chart_html = ""
    if chart_rows and it["garment"] not in ("Mug", "Phone Case", "Beanie"):
        chart_html = (f'<table><tr><th>Size</th><th>Chest width (in)</th><th>Body length (in)</th></tr>'
                      f'{chart_rows}</table>'
                      f'<p class="muted small">Lay a shirt you already own flat and compare - it '
                      f'beats guessing. Full guide: <a href="/size-guide/">size guide</a>.</p>')

    bl = "".join(f"<li>{esc(b)}</li>" for b in bullets)
    faqhtml = "".join(f"<details><summary>{esc(q)}</summary><p>{esc(a)}</p></details>"
                      for q, a in faq)

    # ---- internal linking -------------------------------------------------
    # Same collection only (never random unrelated teams). Prefer the same
    # design theme, then similar price. Spec wants 4-8 related products.
    rel = [x for x in MODEL[it["col"]] if x["slug"] != slug]
    rel = sorted(rel, key=lambda x: (x["theme"] != it["theme"], abs(x["price"] - it["price"])))[:6]
    relhtml = "".join(card(r) for r in rel)
    disclose = esc(_l.disclosure())

    cb, cbs = crumbs([("Home", "/"), ("Collections", "/collections/"),
                      (c["short"], f"/{c['slug']}/"), (it["name"], None)], path)

    # ---- structured data: real data only ---------------------------------
    # No aggregateRating, no review count, no fake sale price, no invented
    # inventory. The Offer points at the Viralstyle campaign because that is
    # where the transaction actually happens.
    schema_product = {
        "@context": "https://schema.org", "@type": "Product",
        "name": it["name"], "sku": merchant_sku(slug),
        "description": re.sub(r"\s+", " ", hero_deck)[:600].strip(),
        "image": [abs_url(g) for g in it["gallery"][:6]],
        "brand": {"@type": "Brand", "name": BRAND},
        "category": f"{c['name']} > {it['garment']}",
        # A mug or phone case has no garment size. Emitting the apparel size
        # run here made the structured data contradict the page's own visible
        # copy ("This is not an apparel item, so there is no size to choose").
        **({} if it["garment"] in (*_l.NON_APPAREL, "Beanie") else {"size": sizes}),
        # PeopleAudience (not the generic Audience) is what Google's
        # merchant listing spec reads for apparel gender targeting.
        "audience": {"@type": "PeopleAudience", "audienceType": f"{c['team']} fans",
                     "suggestedGender": audience_gender(it)},
        "offers": {"@type": "Offer", "url": it["buy"], "priceCurrency": "USD",
                   "price": price, "availability": "https://schema.org/InStock",
                   "itemCondition": "https://schema.org/NewCondition",
                   "validFrom": TODAY,
                   "priceValidUntil": f"{YEAR + 1}-12-31",
                   "seller": {"@type": "Organization", "name": it["partner"]},
                   **partner_offer_terms(it["partner"])},
    }
    feats = (it.get("features") or "").lower()
    if "cotton" in feats and "poly" in feats:
        schema_product["material"] = "Cotton/Polyester"
    elif "cotton" in feats:
        schema_product["material"] = "Cotton"
    elif "acrylic" in feats:
        schema_product["material"] = "Acrylic"
    elif "polyester" in feats:
        schema_product["material"] = "Polyester"
    schema = [cbs, schema_product,
              {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
                  {"@type": "Question", "name": q,
                   "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in faq]}]

    se = SEASON[it["col"]]
    blob = (it["name"] + " " + it["art"]).lower()
    ent = entity_for_product(it["col"], slug, blob)
    fti_hit = next((r for r in fti_rows(it["col"]) if r["name"] == ent), None) if ent else None
    if it.get("trend") == "hot":
        fti_note = (f' Fan Trend Index {int(fti_hit["index"])}/100 '
                    f'({int(fti_hit["mentions"])} headline mentions).'
                    if fti_hit else "")
        trendhtml = (f'<div class="trendbox"><b><span class="dot"></span> Trending right now</b>'
                     f'{esc(se["headline"])} This design is one of the most searched in the '
                     f'{esc(c["short"])} collection this week.{fti_note}</div>')
    else:
        trendhtml = ""
    # Player-moment headlines stay off the conversion fold; the PDP is a
    # landing page, not a news hub.

    style_badge = (f"{len(styles)} garment styles" if len(styles) > 1
                   else (esc(styles[0]) if styles else esc(it["garment"])))
    colour_badge = (f"{colours} colourways" if colours > 1 else f"Colours on {it['partner']}")
    size_badge = (f"Sizes {sizes[0]}-{sizes[-1]}"
                  if it["garment"] not in ("Mug", "Phone Case", "Beanie") else "One size")
    fixed_campaign = (it["partner"] == "Mayzing" and len(styles) == 1 and colours == 1)
    price_label = (f"flat campaign price on {it['partner']}"
                   if fixed_campaign else
                   (f"campaign price on {it['partner']}" if not styles
                    else f"starting price &middot; set by style on {it['partner']}"))
    if fixed_campaign:
        handoff_note = (f"Checkout happens on {it['partner']}  -  confirm your size there "
                        "before completing your purchase.")
        mid_note = f"Confirm your size on {it['partner']} before completing your purchase."
    elif it["garment"] == "Beanie":
        handoff_note = (f"Checkout happens on {it['partner']}  -  confirm the available "
                        "colour and finish there before completing your purchase.")
        mid_note = (f"Confirm the available colour and finish on {it['partner']} before "
                    "completing your purchase.")
    elif it["garment"] == "Mug":
        handoff_note = (f"Checkout happens on {it['partner']}  -  confirm the available mug "
                        "option there before completing your purchase.")
        mid_note = f"Confirm the available mug option on {it['partner']} before completing your purchase."
    elif it["garment"] == "Phone Case":
        handoff_note = (f"Checkout happens on {it['partner']}  -  choose your device model "
                        "there before completing your purchase.")
        mid_note = f"Choose your device model on {it['partner']} before completing your purchase."
    else:
        handoff_note = (f"Checkout happens on {it['partner']}  -  pick your garment style, "
                        "colour and size there.")
        mid_note = (f"Choose your garment style, colour and size on {it['partner']} before "
                    "completing your purchase.")
    band_bits = [f"Price ${price}" if fixed_campaign else f"From ${price}"]
    if fixed_campaign:
        band_bits.append("one garment style and one colourway")
    else:
        if len(styles) > 1:
            band_bits.append(f"{len(styles)} garment styles")
        if colours > 1:
            band_bits.append(f"{colours} colourways")
    if it["garment"] not in ("Mug", "Phone Case", "Beanie"):
        band_bits.append(f"sizes {sizes[0]}-{sizes[-1]}")
    band_line = (", ".join(band_bits)
                 + (f". Confirm your size on {it['partner']} before completing the order."
                    if fixed_campaign else
                    f". {('Confirm the available colour and finish' if it['garment'] == 'Beanie' else 'Confirm the available mug option' if it['garment'] == 'Mug' else 'Choose your device model' if it['garment'] == 'Phone Case' else 'Style, colour and size are chosen')} on the {it['partner']} product page, "
                    "where the order is completed."))

    body = f"""<main id="main" class="pdp-page" data-slug="{slug}" data-collection="{it['col']}" data-price="{price}"><div class="light">
{cb}
<div class="wrap"><div class="pdp">
 <div class="gallery">
  <div class="stage"><img id="stage" src="{it['gallery'][0]}" alt="{esc(stage_alt)}"
   width="530" height="630" fetchpriority="high"></div>
  <div class="thumbs">{thumbs}</div>
 </div>
 <div class="buybox">
  <span class="eyebrow">{esc(c['name'])}</span>
  <h1>{esc(it['name'])}</h1>
  <p class="value">{esc(value_line)}</p>
  <p class="herodeck">{esc(hero_deck)}</p>
  <div class="pricerow"><span class="pricebig">${price}</span>
   <span class="pricefrom">{price_label}</span></div>
  {trendhtml}
  {shop_now_cta(it, "hero")}
  <p class="handoff-note">{handoff_note}</p>
  <p class="muted small"><a href="/how-ordering-works/">How ordering works</a> - who prints, ships and takes payment.</p>
  <ul class="atglance">
   <li><b>Design</b>{esc(_l.title_case_art(it['art']))}</li>
   <li><b>Apparel</b>{style_badge}</li>
   <li><b>Colours</b>{colour_badge}</li>
   <li><b>Sizes</b>{size_badge}</li>
  </ul>
  <div class="badges">{partner_ship_badges(it['partner'])}</div>
  <p class="muted small">Jump to: <a href="#colours">colourways</a> &middot;
   <a href="#apparel">apparel</a> &middot; <a href="#story">story</a> &middot;
   <a href="#sizing">sizing</a> &middot; <a href="#faq">FAQ</a></p>
 </div>
</div></div>

<section style="border-top:1px solid var(--line)"><div class="wrap">
 <h2 id="colours">Available Colours</h2>
 <div class="prose" style="max-width:80ch">{colour_html}</div>
 {colourhtml}
</div></section>

<section id="apparel" style="border-top:1px solid var(--line)"><div class="wrap">
 <h2>{_l.apparel_heading(it["garment"])}</h2>
 <div class="prose" style="max-width:80ch">{styles_html}</div>
 {stylehtml}
 <div class="midcta">
  {shop_now_cta(it, "apparel")}
  <p class="ctanote">{mid_note}</p>
 </div>
</div></section>

<section id="story" style="border-top:1px solid var(--line)"><div class="wrap">
 <div class="prose reveal storycopy"><h2>The Idea Behind The Design</h2>{story_html}</div>
</div></section>

<section id="why" style="border-top:1px solid var(--line)"><div class="wrap">
 <div class="prose reveal"><h2>Why It Stands Out</h2>{why_html}</div>
</div></section>

<section id="who" style="border-top:1px solid var(--line)"><div class="wrap">
 <div class="detailcols">
  <div class="panel"><h2 style="margin-top:0">Who It's For</h2>{who_html}</div>
  <div class="panel"><h2 style="margin-top:0">Built for Game Day</h2>{wear_html}</div>
 </div>
 <p class="disclose">{disclose}</p>
</div></section>

<section id="sizing" style="border-top:1px solid var(--line)"><div class="wrap">
 <div class="detailcols">
  <div class="panel"><h2 style="margin-top:0">Size Information</h2>
   <div class="prose" style="max-width:none">{size_html}</div>
   {chart_html}</div>
  <div class="panel"><h2 style="margin-top:0">Product Details</h2>
   <ul class="feat">{bl}</ul></div>
 </div>
</div></section>

<section id="shipping" style="border-top:1px solid var(--line)"><div class="wrap">
 <div class="prose" style="max-width:80ch"><h2>Shipping &amp; Delivery</h2>{ship_html}</div>
</div></section>

<section id="faq" style="border-top:1px solid var(--line)"><div class="wrap">
 <h2>{esc(it['name'])} - Frequently Asked Questions</h2>
 <div style="max-width:80ch">{faqhtml}</div>
</div></section>

<section class="ctaband"><div class="wrap">
 <div class="ctaband-in">
  <div>
   <span class="eyebrow">Ready to gear up?</span>
   <h2>Get the {esc(it['name'])}</h2>
   <p>{esc(band_line)}</p>
  </div>
  <div class="ctaband-act">
   {shop_now_cta(it, "footer_band")}
  </div>
 </div>
</div></section>

<section class="customband"><div class="wrap">
 <div class="customband-in">
  <div>
   <span class="eyebrow"><span class="dot"></span> Custom football designs</span>
   <h2>Want It With Your Name On It?</h2>
   <p>We also turn fan ideas into original one-off graphics  -  your team,
   your colors, your phrase. <strong>You dream it. We design it.</strong></p>
  </div>
  <div class="customband-act">
   <a class="link custom-link" data-placement="pdp_band" href="/#custom-design">Start a custom design &rarr;</a>
  </div>
 </div>
</div></section>

{trust()}
<section id="related" style="border-top:1px solid var(--line)"><div class="wrap">
 <div class="sechead"><div><h2>More From {esc(c['short'])}</h2>
  <p>Same collection, same print partner, same hand-off to {it['partner']}.</p></div>
  <a class="link col-link" href="/{c['slug']}/" data-collection="{it['col']}">View all {len(MODEL[it['col']])} designs &rarr;</a></div>
 <div class="grid related">{relhtml}</div>
 <div class="linkrow">
  <a class="link col-link" href="/{c['slug']}/" data-collection="{it['col']}">{esc(c['name'])} collection</a>
  <a class="link" href="/collections/">All collections</a>
  <a class="link" href="/guides/{c['slug']}-buying-guide/">{esc(c['short'])} buying guide</a>
  <a class="link" href="/2026-season/">2026 season hub</a>
  <a class="link" href="/drops/">Trending designs</a>
  <a class="link" href="/size-guide/">Size guide</a>
 </div>
</div></section>
</div>

<div class="sticky">
 <span class="p">${price}</span>
 {shop_now_cta(it, "sticky_bar", label="Shop Now", size="", block=False)}
</div></main>"""
    URLS.append((DOMAIN + path, "0.8", "weekly"))
    write(f"shop/{slug}/index.html",
          head(title, metad, path, it["front"], schema, kws, col=it["col"])
          + header(it["col"]) + body + footer(collection=it["col"]))


# ---------------------------------------------------------------- static pages
def simple_page(slug, title, desc, h1, inner, prio="0.5", schema=None, crumb_label=None):
    path = f"/{slug}/" if slug else "/"
    cb, cbs = crumbs([("Home", "/"), (crumb_label or h1, None)], path)
    sc = [cbs] + (schema or [])
    body = f"""{cb}<main id="main"><section style="padding-top:6px"><div class="wrap prose">
 <h1>{esc(h1)}</h1>{inner}</div></section></main>"""
    URLS.append((DOMAIN + path, prio, "monthly"))
    write(f"{slug}/index.html", head(f"{title} | {BRAND}", desc, path, None, sc)
          + header() + body + footer())


def page_static():
    # Size rows come from SIZE_CHART so this page can never advertise a size
    # the catalogue does not sell, or omit one it does.
    tee_rows = "".join(
        f'<tr><td>{sz}</td><td>{SIZE_CHART[sz][2]}</td><td>{SIZE_CHART[sz][0]}"</td>'
        f'<td>{SIZE_CHART[sz][1]}"</td><td>{SIZE_CHART[sz][3]}</td></tr>'
        for sz in CHART_SIZES)
    simple_page("size-guide", "Size Guide & Measurements", 
        f"Size charts for fan-made tees, hoodies, crewnecks and long sleeves: chest, length and sleeve measurements for sizes {SIZE_RANGE_TO}, plus how to measure at home.",
        "Size Guide", f"""
<p>Apparel size ranges vary by campaign. The chart below covers the full <strong>{SIZE_RANGE_TO}</strong>
range used in the catalogue, but each product page lists the sizes that design actually offers.
Measurements below are the garment laid flat, in inches. If you are between sizes, or you want a
relaxed drape, order one size up.</p>
<h2>Unisex t-shirt</h2>
<table><tr><th>Size</th><th>Neck</th><th>Chest width</th><th>Body length</th><th>Sleeve length</th></tr>
{tee_rows}</table>
<h2>Hoodies and crewneck sweatshirts</h2>
<p>Fleece styles are cut roomier than the tees. Chest width runs roughly 1 inch wider per size and
the body sits about 1 inch longer. Keep your normal size for a classic fit, size down for a slimmer
silhouette, size up if you layer.</p>
<h2>How to measure at home</h2>
<ul>
<li><strong>Body width:</strong> lay the garment flat and measure across the chest 1 inch below the armhole.</li>
<li><strong>Body length:</strong> measure from the centre back neckline seam straight down to the front hem.</li>
<li><strong>Sleeve length:</strong> from the centre back neck to the shoulder seam, then along the edge to the sleeve end.</li>
<li><strong>Best trick:</strong> measure a shirt you already love and match the numbers.</li>
</ul>
<h2>Beanies, mugs and phone cases</h2>
<p>Beanies are one size fits most adults. Mugs are 11 oz ceramic. Phone cases are selected by exact
device model on the product page.</p>
<h2>Care</h2>
<p>Machine wash warm inside out with like colours, non-chlorine bleach only if needed, tumble dry
medium, do not iron directly onto the print. All-over printed items are dye-sublimated, so the
artwork cannot crack or peel.</p>""", "0.6")

    simple_page("shipping", "Shipping & Returns",
        "How print-on-demand shipping works: production times, worldwide delivery, tracking, and "
        "how returns and misprint replacements are handled.",
        "Shipping & Returns", f"""
<h2>How print on demand works</h2>
<p>Nothing on this site is pre-printed. When you order, the design is printed on the garment you
chose and then shipped. That is why the catalogue can hold {N_DESIGNS} designs without anything
selling out, and why delivery takes a little longer than warehouse retail.</p>
<h2>Who prints your order</h2>
<p>Gridiron Locker is the storefront and the design library. Printing, fulfilment and checkout are
handled by a print-on-demand partner, and the partner that prints a design is named on that
design's product page. Which partner handles an order depends on the design, so production speed,
shipping rate and return terms are the partner's, not a single sitewide promise.</p>
<h2>Production time</h2>
<p>Production and delivery times vary by product and fulfilment partner. Most orders print within a
few business days of being placed; the current estimate for a specific design is shown at checkout.
Where a design is part of a larger print run that closes on a set date, that is shown on the product
page for that design.</p>
<h2>Delivery</h2>
<p>Worldwide shipping is available. Domestic US orders typically arrive fastest; international
orders vary by destination and customs. Tracking is issued when the parcel is dispatched. The exact
rate and delivery estimate for your address are calculated at checkout - final product price,
shipping and applicable taxes are confirmed there.</p>
<h2>Returns, exchanges and misprints</h2>
<p>Because each item is made to order, returns are handled by the fulfilment partner that printed it,
under the return policy that partner shows at checkout. If an item arrives misprinted, damaged, or
the wrong size was sent, contact support with a photo and your order number and we will raise it
with the partner for you.</p>
<h2>Wrong size ordered?</h2>
<p>Check the <a href="/size-guide/">size guide</a> before ordering - it is the single biggest cause
of avoidable exchanges. If you are between sizes, go up.</p>
<h2>Questions</h2>
<p>Send a message via the <a href="/contact/">contact form</a> with your order number and we will chase it for you.</p>""", "0.5")

    faq_items = [
        ("Are these officially licensed NFL or NCAA products?",
         "No. Every design here is independent fan art created by an independent designer. This store "
         "is not affiliated with, endorsed by, sponsored by or licensed by the NFL, any NFL club, the "
         "NCAA, any university or any player. Team, city and player names are used descriptively."),
        ("Where do I actually pay?",
         "With our fulfilment partner. Gridiron Locker is the storefront and the design library; it never takes "
         "payment. Every Shop Now button opens that design's product page on the fulfilment partner, "
         "where the campaign's available garment options, colour and size are confirmed before checkout."),
        ("What payment methods are accepted?",
         "Major credit and debit cards and PayPal, processed by the fulfilment partner on their checkout."),
        ("What sizes are available?",
         f"Apparel size ranges vary by design across the catalogue ({SIZE_RANGE_TO} overall); each product "
         "page lists its exact sizes. Beanies are one size, mugs are 11 oz, and phone cases are chosen "
         "by device model."),
        ("How long until it arrives?",
         "A few business days of production, then standard tracked shipping. Delivery is an estimate; "
         "arrival before a specific game is not guaranteed."),
        ("Can I get a design on a different garment?",
         "Some campaigns are offered on tees, women's cuts, tanks, V-necks, hoodies, crewnecks and long "
         "sleeves. The verified style list for each design is on its product page here, and the "
         "available selection is confirmed on the fulfilment partner's product page."),
        ("Do you ship internationally?",
         "Yes, worldwide shipping is available with tracking."),
        ("Can I request a custom design?",
         "Yes - send it through the custom design form on the home page with the idea, the team, the phrase you want and the "
         "garment + size. We handle the artwork and send a quote, usually within 1-2 days. Custom fan "
         "graphics are made to order one at a time."),
    ]
    simple_page("faq", "Frequently Asked Questions",
        "Answers on licensing, sizing, printing, payment, worldwide shipping, returns and custom "
        "design requests for our fan-made football apparel.",
        "Frequently Asked Questions",
        "".join(f"<details><summary>{esc(q)}</summary><p>{esc(a)}</p></details>" for q, a in faq_items),
        "0.6", [{"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
            {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}}
            for q, a in faq_items]}])

    simple_page("about", "About Us",
        f"{BRAND} is an independent fan-apparel studio making original football graphics for "
        f"Cleveland, Green Bay, Dallas and Michigan supporters. Here is how and why.",
        f"About {BRAND}", f"""
<p><strong>{esc(BRAND)}</strong> is a small independent apparel studio. We design original graphics
for football fan bases and print them on demand, one order at a time.</p>
<p>The catalogue currently holds <strong>{len(ALL)} designs</strong> across four collections:
{", ".join(f'<a href="/{COLLECTIONS[k]["slug"]}/">{COLLECTIONS[k]["name"]}</a>' for k in ORDER)}.</p>
<h2>What we make</h2>
<p>Graphic tees, women's cuts, tanks, V-necks, hoodies, crewneck sweatshirts, all-over printed long
sleeves, knit beanies, ceramic mugs and phone cases. Garment cuts and size ranges vary by campaign;
each product page lists the exact offer, across the catalogue's {SIZE_RANGE_TO} size range.</p>
<h2>How we design</h2>
<p>Every graphic starts with something fans actually say. Dawg Pound. Go Pack Go. Michigan vs
Everybody. Doomsday Defense. We build the typography and illustration around the phrase, not the
other way round, which is why these read from across a stadium concourse.</p>
<h2>Independent and unlicensed - on purpose</h2>
<p>We are not a league store. We do not claim to be. Read our
<a href="/trademark-notice/">trademark notice</a> for the full position.</p>
<h2>Contact</h2>
<p>Send us a note via the <a href="/contact/">contact form</a>. We answer every message.</p>""", "0.5")

    simple_page("trademark-notice", "Trademark & Intellectual Property Notice",
        "Our position on trademarks: independent fan-made artwork, descriptive use of team and city "
        "names, no league affiliation, and our takedown process.",
        "Trademark & Intellectual Property Notice", f"""
<p><strong>{esc(BRAND)} is an independent store.</strong> We are not affiliated with, endorsed by,
sponsored by, approved by or licensed by the National Football League, any NFL member club, the
NCAA, any university, any athletics department, any player or any players' association.</p>
<h2>Descriptive use</h2>
<p>Team names, city names, state names, nicknames and player names appear on this site only to
describe the fan community a design is made for, and to help fans find artwork relevant to them.
No sponsorship, endorsement or affiliation is claimed or implied.</p>
<h2>Ownership of marks</h2>
<p>All trademarks, service marks, team names and logos referenced remain the property of their
respective owners. Any use here is nominative and descriptive.</p>
<h2>Original artwork</h2>
<p>The graphics sold through this site are original works created by independent designers. They are
not reproductions of official league or club merchandise.</p>
<h2>Rights holder? Contact us</h2>
<p>If you own a trademark or copyright and believe a listing infringes it, send a message via the
<a href="/contact/">contact form</a> with the listing URL, the mark or work concerned,
proof of ownership and your contact details. Verified requests are actioned promptly - listings are
removed from this site and the takedown is forwarded to the fulfilment platform.</p>
<h2>Fulfilment</h2>
<p>Orders are fulfilled and payment is processed by a third-party print-on-demand platform, which
operates its own intellectual property policy and takedown procedure.</p>""", "0.4")

    # Pinterest disclosure. The domain-claim meta tag is on every page in
    # every build; the Tag paragraph and its cookie line only exist on builds
    # that actually configure a Tag ID, so the policy never describes a
    # script the site does not ship (and never omits one it does).
    if PINTEREST_TAG:
        pin_html = f"""
<h2>Pinterest</h2>
<p>Every page carries a Pinterest domain-verification meta tag. It is plain markup that proves to
Pinterest that we own this domain; it loads nothing and sends nothing. Separately, we use the
<strong>Pinterest Tag</strong> (tag ID {esc(PINTEREST_TAG)}) so that, when someone reaches us from a
Pinterest pin, Pinterest can attribute that visit and show our designs to people who have looked at
them. It is <strong>opt-in on exactly the same terms as analytics</strong>: the Pinterest script is not
loaded until you click &ldquo;Allow analytics&rdquo;, and declining or ignoring the banner keeps it off.
When allowed, it records page views, product views and clicks on a buy button (the design, its price
and its team collection). Pinterest's processing of that data is governed by
<a href="https://policy.pinterest.com/privacy-policy">Pinterest's privacy policy</a>.</p>"""
        pin_cookie = (" <code>_pin_unauth</code> is set by the Pinterest Tag <em>only if you allowed "
                      "analytics</em>.")
        pin_adv = ("Apart from the opt-in Pinterest Tag cookie above, this site sets no advertising or "
                   "cross-site tracking cookies, and we do not enable Google's advertising features.")
    else:
        pin_html = """
<h2>Pinterest</h2>
<p>Every page carries a Pinterest domain-verification meta tag. It is plain markup that proves to
Pinterest that we own this domain; it loads nothing and sends nothing. No Pinterest script runs on
this site.</p>"""
        pin_cookie = ""
        pin_adv = ("No advertising cookies are written by this site. This site sets no advertising or "
                   "cross-site tracking cookies of its own, and we do not enable Google's advertising "
                   "features.")
    simple_page("privacy", "Privacy Policy",
        "What data this site collects, what it does not, cookies, analytics and third-party checkout.",
        "Privacy Policy", f"""
<p>Last updated {TODAY}.</p>
<h2>What we collect</h2>
<p>This site is a storefront catalogue. It does not take payments and never sees your card details,
billing address or payment. Two forms do collect what you type into them: the custom design request
form and the newsletter signup. Both are delivered to our inbox by FormSubmit and keep only what you
wrote - typically your name, your email address and your message - held solely to reply to you. If you
email us directly, we hold your message and address only to reply.</p>
<h2>Analytics</h2>
<p>We use <strong>Google Analytics 4</strong> (measurement ID G-5RHGJSLZNG) to count page views and see
which designs are popular. It is <strong>opt-in</strong>: the analytics script is not loaded at all until
you click &ldquo;Allow analytics&rdquo; in the consent banner. If you decline, or never answer the banner,
no analytics script runs on your visit. When you do allow it, Google Analytics sets first-party cookies
on this domain and receives event-level data - page views, and events such as a custom design request
being sent or a buy button being clicked. We do not enable Google's advertising or remarketing features
and we do not sell or share your data. Google's own processing of that data is governed by
<a href="https://policies.google.com/privacy">Google's privacy policy</a>.</p>{pin_html}
<h2>Third-party checkout</h2>
<p>Buy buttons open a third-party print-on-demand platform. Anything you enter there - name, address,
payment details - is governed by that platform's own privacy policy, not this one.</p>
<h2>Fonts and product images</h2>
<p>Two services load automatically when you open a page, before any consent choice, because the page
cannot render without them:</p>
<ul>
<li><strong>Google Fonts</strong> (fonts.googleapis.com, fonts.gstatic.com) serves the site's typefaces.
Your browser sends Google the usual request headers, including your IP address, when it fetches them.
See <a href="https://policies.google.com/privacy">Google's privacy policy</a>.</li>
<li><strong>Mayzing's image CDN</strong> (buyer-experience-gateway.mayzing.com) serves the product
mockup photographs. Loading a design image sends Mayzing the same request headers, including your IP
address.</li>
</ul>
<p>Links to our social profiles (X, Instagram, Facebook, Threads, Pinterest, YouTube and Google News)
are plain outbound links: nothing is sent to those services until you click one and leave this site.</p>
<h2>Cookies</h2>
<p>Cookies this site sets itself: <code>gl-analytics</code> records your allow/decline choice for 180
days; the Google Analytics cookies are set by Google <em>only if you allowed it</em>.{pin_cookie}
Two browser-only stores never leave your device: a localStorage list of designs you favourite, and a
sessionStorage flag so the custom-design prompt shows once per session. {pin_adv} Any further cookies
set after you click through belong to the checkout platform.</p>
<h2>Your rights</h2>
<p>Email <a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a> or use the
<a href="/contact/">contact form</a> to ask what we hold about you, to have it corrected, or to have it
deleted. We answer every message.</p>""", "0.3")

    simple_page("contact", "Contact Us",
        "Get in touch about an order, a sizing question, a custom fan design request or a trademark "
        "concern.", "Contact Us", f"""
<p>We are a small team and we answer every email.</p>
<div class="panel"><h2>Email us directly</h2>
<p><a href="mailto:{CONTACT_EMAIL}" style="color:var(--accent)">{CONTACT_EMAIL}</a> &middot;
we reply within 1-2 days. Include your order number if your question is about a delivery.</p></div>
<div class="panel"><h2>Contact form</h2><p>Use the <a class="custom-link" data-placement="contact_page" href="/#custom-design" style="color:var(--accent)">custom design form on the home page</a> - every message lands straight with us.</p>
<p class="muted">Include your order number if your question is about a delivery.</p></div>
<h2>What to contact us about</h2>
<ul>
<li><strong>Order status</strong> - include your order number and the email you checked out with.</li>
<li><strong>Sizing</strong> - tell us your usual size and we will point you at the right one.</li>
<li><strong>Custom designs</strong> - the team, the phrase and the garment you want.</li>
<li><strong>Wholesale or bulk</strong> - team, group and family orders are quoted separately.</li>
<li><strong>Trademark concerns</strong> - see the <a href="/trademark-notice/">trademark notice</a>.</li>
</ul>""", "0.4")


# ---------------------------------------------------------------- guides (SEO articles)
WEEK1_PATH = "/guides/2026-week-1-shirts/"
# Week 1 2026 slate - the public face of DESIGN-BLUEPRINT.md §5b. Ordered by
# kickoff so the earliest game (Michigan, Sept 5) leads. `status` is internal:
# it feeds ops/board and ops/design-drop and is never rendered on a public page.
WEEK1_SLATE = OrderedDict((
    ("michigan", [
        dict(slot="W1-07", slogan="MICHIGAN VS EVERYBODY", garment="Sweatshirt",
             palette="#FFCB05 on #00274C", status="live", sibling="michigan-v-everybody",
             note="The oldest grudge in the Big Ten, four words long."),
        dict(slot="W1-08", slogan="BET", garment="Tee",
             palette="Maize on navy", status="art", sibling="bet-m",
             note="Three letters, one syllable, zero explanation needed."),
    ]),
    ("cleveland-browns", [
        dict(slot="W1-01", slogan="LET IT RIP", garment="Tee + hoodie",
             palette="#FF6A13 on ink black", status="art", sibling="all-we-want-all-we-got-25",
             note="Quarterback slot - slogan only. No face, no name, no number."),
        dict(slot="W1-02", slogan="NEW ERA", garment="Crewneck + tee",
             palette="Bone on #311D00", status="art", sibling="d-a-w-g-s-limited-edition",
             note="Same slot, second read: a new staff, a new season, new gear."),
    ]),
    ("green-bay-packers", [
        dict(slot="W1-03", slogan="GO PACK GO", garment="Tee",
             palette="#2BAE66 + gold", status="live", sibling="limited-edition-grb5",
             note="The chant, stencilled. Works in September and in January."),
        dict(slot="W1-04", slogan="SUNDAY FUNDAY", garment="Crewneck",
             palette="Cream on forest", status="art", sibling="limited-edition-grb25",
             note="For the 16:25 kickoff that turns into the whole afternoon."),
    ]),
    ("dallas-cowboys", [
        dict(slot="W1-05", slogan="STAR CITY", garment="Tee",
             palette="#8FA0B8 on #0B1B33", status="brief", sibling="vintage-texas-pride",
             note="Texas pride without borrowing anybody's logo."),
        dict(slot="W1-06", slogan="DOOMSDAY", garment="Vintage tee",
             palette="Washed silver", status="live", sibling="doomsday-defense-tee",
             note="One word, distressed, straight out of a 1970s programme."),
    ]),
))
WEEK1_ORDER = list(WEEK1_SLATE)
# Slogan-led kickoff copy for the public page. Deliberately free of player and
# coach names: the Week 1 story is the slogan, not the depth chart.
WEEK1_LINES = {
    "michigan": "The earliest kickoff in the locker, and the first home Saturday of the season.",
    "cleveland-browns": "First road trip of a new season - orange on the road, orange at home.",
    "green-bay-packers": "A late-afternoon divisional kickoff, which in Minnesota means layers.",
    "dallas-cowboys": "Prime time, Sunday night, the biggest stage of Week 1.",
}
# Slogan-led themes. Week 1 picks prefer these over player art: the house rule
# is identity slogans, not player faces (DESIGN-BLUEPRINT.md §1).
WEEK1_THEMES = ("playoff", "city", "retro", "classic", "funny")


def week1_game(se):
    """'Sept 13 at Jacksonville' - strips the 'Week 1 &middot;' prefix cleanly."""
    return se["opener"].split("&middot;")[-1].strip()


def week1_picks(k, n=4):
    """Live sibling designs for a Week 1 slot (DESIGN-BLUEPRINT.md §5c).

    Declared siblings first (so the page matches the drop brief), then
    slogan-led themes, then the rest of the collection. Never returns an empty
    list, so a shopper can never land on an empty grid.
    """
    items = MODEL.get(k) or []
    by_slug = {x["slug"]: x for x in items}
    picks, have = [], set()
    # 1. the sibling each slot declares (keeps the drop brief and the page in sync)
    for slot in WEEK1_SLATE.get(k, []):
        it = by_slug.get(slot.get("sibling"))
        if it and it["slug"] not in have:
            picks.append(it)
            have.add(it["slug"])
    # 2. slogan-led themes
    for x in items:
        if len(picks) >= n:
            break
        if x["theme"] in WEEK1_THEMES and x["slug"] not in have:
            picks.append(x)
            have.add(x["slug"])
    # 3. whatever is left - a Week 1 grid is never empty
    for x in items:
        if len(picks) >= n:
            break
        if x["slug"] not in have:
            picks.append(x)
            have.add(x["slug"])
    return picks[:n]


def week1_sibling(k, i):
    """The live design standing in for Week 1 slot i (ops board / design drop)."""
    picks = week1_picks(k, 4)
    if not picks:
        return None
    return picks[i] if i < len(picks) else picks[0]



def page_week1_graphics():
    """Week 1 2026 public guide: kickoff dates + the slogan graphics to wear."""
    path = WEEK1_PATH
    cb, cbs = crumbs([("Home", "/"), ("Guides", "/guides/"), ("2026 Week 1 Shirts", None)], path)

    rows = ""
    for k in WEEK1_ORDER:
        c, se = COLLECTIONS[k], SEASON[k]
        kick = datetime.date.fromisoformat(se["kickoff"][:10])
        rows += (f'<tr><td><a href="/{c["slug"]}/">{esc(c["short"])}</a></td>'
                 f'<td>{kick.strftime("%a %b")} {kick.day}</td>'
                 f'<td>{esc(week1_game(se))}</td>'
                 f'<td>{" &middot; ".join(esc(s["slogan"]) for s in WEEK1_SLATE[k])}</td></tr>')

    blocks = ""
    for k in WEEK1_ORDER:
        c, se = COLLECTIONS[k], SEASON[k]
        kick = datetime.date.fromisoformat(se["kickoff"][:10])
        slots = WEEK1_SLATE[k]
        chips = "".join(
            f'<span style="display:inline-block;border:1px solid var(--line);'
            f'background:var(--ca-tint);color:var(--ca-ink);'
            f'border-radius:999px;padding:6px 13px;font-size:.74rem;font-weight:700;'
            f'letter-spacing:.05em">{esc(s["slogan"])}</span>' for s in slots)
        notes = "".join(f'<li><strong>{esc(s["slogan"])}</strong>  -  {esc(s["note"])} '
                        f'<span class="muted" style="font-size:.8rem">'
                        f'({esc(s["garment"])})</span></li>' for s in slots)
        picks = week1_picks(k, 4)
        blocks += f"""<div class="panel reveal" style="margin-bottom:20px;{theme_vars(k)};
border-top:3px solid var(--ca)">
 <h2 style="color:var(--ca-ink)">{esc(c['short'])} &middot; Week 1  -  {esc(week1_game(se))}</h2>
 <p class="muted" style="margin:0 0 10px">Kickoff {kick.strftime('%A, %b')} {kick.day} &middot;
 {esc(WEEK1_LINES[k])}</p>
 <div class="chips" style="margin:0 0 12px">{chips}</div>
 <p>The Week 1 direction for {esc(c['short'])} is slogan-first  -  chant lettering, city and state
 shapes, era marks. No faces, no surnames, no numbers: a slogan outlives a depth chart.</p>
 <ul style="margin:0 0 16px">{notes}</ul>
 <div class="grid">{''.join(card(i) for i in picks)}</div>
 <p style="margin:14px 0 0"><a class="link" href="/{c['slug']}/">All {len(MODEL[k])} {esc(c['short'])} designs &rarr;</a></p>
</div>"""

    faqs = [
        ("When should I order a Week 1 shirt?",
         "Everything is printed after you order it. Delivery is an estimate: 5-12 business days in the US, "
         "with longer international transit possible; arrival before a specific game is not guaranteed."),
        ("Are these shirts officially licensed?",
         "No. Gridiron Locker is an independent, fan-made store. Designs are original artwork that "
         "uses team and city words descriptively to say who a design is for. We are not affiliated "
         "with, endorsed by or licensed by any league, club or university."),
        ("Do the Week 1 designs use player names, faces or numbers?",
         "No. The house rule is identity slogans, not player faces: chants, cities, eras and jokes "
         "in type. That is also why the graphics stay wearable long after a roster changes."),
        ("What size should I buy for a game day layer?",
         f"Apparel size ranges vary by design ({SIZE_RANGE_TO} overall). Measure a shirt you own flat across the "
         "chest and match the number on the size guide. Between sizes, or layering over a hoodie, go up one."),
        ("Can I get a Week 1 slogan on a hoodie, crewneck, beanie or mug?",
         "Yes. Most slogans run across tees, hoodies, crewnecks, long sleeves, beanies and mugs - "
         "each design's product page lists the styles its campaign actually offers, and you pick "
         "the garment and colourway on the product page."),
        ("Do you ship outside the United States?",
         "Yes, worldwide with tracked dispatch. See the shipping page for current estimates before "
         "you order for a specific kickoff date."),
    ]
    faq_html = "".join(f"<h3>{esc(q)}</h3><p>{esc(a)}</p>" for q, a in faqs)
    faq_schema = {"@context": "https://schema.org", "@type": "FAQPage",
                  "mainEntity": [{"@type": "Question", "name": q,
                                  "acceptedAnswer": {"@type": "Answer", "text": a}}
                                 for q, a in faqs]}

    title = "2026 Week 1 Fan Shirts: Kickoff Fits &amp; Slogan Tees"
    desc = ("Week 1 2026 kickoff fits for Michigan, Cleveland, Green Bay and Dallas: dates, the "
            "slogan tees to order now, sizing and print-on-demand lead times.")
    art = {"@context": "https://schema.org", "@type": "Article",
           "headline": "2026 Week 1 Fan Shirts: Kickoff Fits &amp; Slogan Tees",
           "description": desc, "datePublished": TODAY, "dateModified": DATA_DATE,
           "author": {"@type": "Organization", "name": BRAND},
           "publisher": {"@type": "Organization", "name": BRAND},
           "mainEntityOfPage": DOMAIN + path, "image": DOMAIN + "/img/hero-home.jpg?v=5"}
    body = f"""{cb}<main id="main"><section style="padding-top:6px"><div class="wrap prose">
<h1>{title}</h1>
<p class="muted">Updated {TODAY} &middot; {sum(len(v) for v in WEEK1_SLATE.values())} Week 1 graphics &middot;
{len(ALL)} designs in the locker</p>
<p>Week 1 of the 2026 season is complete: <strong>{esc(SEASON['michigan']['result'])}</strong>
{esc(season_slate_sentence())}
Everything below is printed after you order it. Delivery is an estimate, and arrival before a specific
game is not guaranteed.</p>
<h2>Week 1 at a glance</h2>
<table>
<tr><th>Team</th><th>Kickoff</th><th>Week 1</th><th>Slogan direction</th></tr>
{rows}
</table>
<h2>The Week 1 graphics</h2>
<p>Eight slots, two per team. The rule for every one of them: identity slogans, not player faces.
Chant lettering, city outlines, era marks and one-word statement prints - nothing that needs a
roster move to stay true.</p>
{blocks}
<h2>How a Week 1 graphic gets made</h2>
<p>Each design starts as a slogan, not a photograph. The slogan is set in one accent colour from the
team's palette, printed inside a 12 by 16 inch area on the chest, and checked on the lightest and
darkest garment it will ever be sold on. If it only works on one, it is not finished. Then it is
exported at 4500 by 5400 pixels, 300 dpi, transparent background, and only then does it get a
product page.</p>
<h2>Buying for kickoff</h2>
<p>Pick the garment from the weather first and the graphic second. Early September is still shirt
weather in most places; anything after Thanksgiving is hoodie and crewneck territory. Size ranges vary by campaign across the catalogue ({SIZE_RANGE_TO} overall) - see the <a href="/size-guide/">size guide</a> before you order, and remember that a beanie or a mug is the one gift that cannot be the wrong size.</p>
<p><a class="btn" href="/collections/">Shop every collection &rarr;</a></p>
<h2>Week 1 FAQ</h2>
{faq_html}
<p class="muted" style="font-size:.82rem">Independent fan store. Gridiron Locker is not affiliated
with, endorsed by, sponsored by or licensed by the National Football League, any NFL club, the NCAA,
any university or any player. Team and city names are used descriptively. All artwork is original,
fan-created work.</p>
</div></section></main>"""
    URLS.append((DOMAIN + path, "0.7", "weekly"))
    write("guides/2026-week-1-shirts/index.html",
          head(f"2026 Week 1 Fan Shirts: Kickoff Fits & Slogan Tees | {BRAND}", desc, path,
               "/img/hero-home.jpg?v=5", [cbs, art, faq_schema],
               ["week 1 fan shirt", "2026 week 1 football tee", "kickoff game day shirt",
                "michigan week 1 shirt", "cleveland week 1 shirt", "packers week 1 shirt",
                "dallas week 1 shirt", "slogan football tee"])
          + header() + body + footer())


SECOND_ACT_PATH = "/guides/michigan-second-act-shirts/"


def page_second_act_guide():
    """Editorial guide for the Michigan "Second Act" line (seo_engine seed
    opportunity SECOND ACT, 2026-10-28): what the slogan means to fans and
    which live designs carry it. Slogan-first copy - player references stay
    text-only (DESIGN-BLUEPRINT.md SS1) - and every design claim reads the
    live catalogue, so a delisting retires the card automatically. The seed
    is explicit that the page exists only while the catalogue carries a
    matching design, hence the empty-picks guard."""
    path = SECOND_ACT_PATH
    by_slug = {x["slug"]: x for x in MODEL["michigan"]}
    picks = [by_slug[s] for s in ("second-act", "second-act-qb19-vintage-football")
             if s in by_slug]
    if not picks:
        return
    cb, cbs = crumbs([("Home", "/"), ("Guides", "/guides/"),
                      ("Michigan Second Act Shirts", None)], path)
    sayings = {
        "second-act": "The phrase alone, set in type - a next chapter in two words.",
        "second-act-qb19-vintage-football": ("The same phrase in vintage athletic lettering - "
                                             "washed and retro, built like a 1970s programme cover."),
    }
    prices = sorted(x["price"] for x in picks)
    notes = "".join(
        f'<li><strong><a href="{esc(store_href(i))}">{esc(i["name"])}</a></strong> '
        f'(${i["price"]:.2f}, {esc(i["garment"])}) - {esc(sayings.get(i["slug"], i["art"]))}</li>'
        for i in picks)
    grid = "".join(card(i) for i in picks)
    faqs = [
        ("What does Second Act mean to Michigan fans?",
         "It is the phrase fans use for a next chapter - a program, a season or a player moving "
         "into the part of the story people will remember. In 2026 it maps to the year-two story "
         "under center: Bryce Underwood, the current quarterback and a 2026 team captain, after a "
         "season that opened with a last-second Hail Mary win over Western Michigan and a 17-10 "
         "win over No. 11 Oklahoma. On a shirt it stays broader than any one season - every "
         "program is always in the middle of a second act."),
        ("Are these shirts officially licensed?",
         "No. Gridiron Locker is an independent, fan-made store. Designs are original artwork that "
         "uses team and city words descriptively to say who a design is for. We are not affiliated "
         "with, endorsed by or licensed by any league, club or university."),
        ("Do the Second Act designs use player names, faces or numbers?",
         "The designs are lettering, not portraits: no faces and no likenesses. One of the two "
         "designs carries a number in its vintage-style name. If you want the version that is "
         "pure phrase, the plain Second Act design is it."),
        ("What sizes do the Second Act shirts come in?",
         f"Apparel size ranges vary by design ({SIZE_RANGE_TO} overall) and each product page lists "
         "its exact sizes. Measure a shirt you own flat across the chest and match the number on "
         "the size guide; between sizes, go up one."),
        ("How long does a Second Act shirt take to arrive?",
         "Everything is printed after you order it. Delivery is an estimate: 5-12 business days in "
         "the US, with longer international transit possible; arrival before a specific game is "
         "not guaranteed."),
    ]
    faq_html = "".join(f"<h3>{esc(q)}</h3><p>{esc(a)}</p>" for q, a in faqs)
    faq_schema = {"@context": "https://schema.org", "@type": "FAQPage",
                  "mainEntity": [{"@type": "Question", "name": q,
                                  "acceptedAnswer": {"@type": "Answer", "text": a}}
                                 for q, a in faqs]}
    title = "Michigan Second Act Shirts: The Slogan Explained"
    desc = ("What Second Act means to Michigan fans and the slogan shirts that carry it: the "
            "live designs, sizing, garment styles and print-on-demand lead times.")
    art = {"@context": "https://schema.org", "@type": "Article",
           "headline": title, "description": desc,
           "datePublished": TODAY, "dateModified": DATA_DATE,
           "author": {"@type": "Organization", "name": BRAND},
           "publisher": {"@type": "Organization", "name": BRAND},
           "mainEntityOfPage": DOMAIN + path,
           "image": DOMAIN + "/img/hero-michigan.jpg?v=4"}
    body = f"""{cb}<section style="padding-top:6px"><div class="wrap prose">
<h1>{esc(title)}</h1>
<p class="muted">Updated {TODAY} &middot; {len(picks)} live designs &middot; from ${prices[0]:.2f}</p>
<p>Some slogans are chants and some are arguments. Second Act is the second kind. This is what
fans mean when they say it, and the designs in the Michigan locker that carry it.</p>
<h2>What fans mean when they say Second Act</h2>
<p>In Ann Arbor the phrase names the next chapter - the part of the story people will remember.
The 2026 version has a specific shape: a year-two story under center, with Bryce Underwood the
current quarterback and a 2026 team captain, after a season that opened with a last-second Hail
Mary win over Western Michigan and a 17-10 win over No. 11 Oklahoma.</p>
<p>What makes the phrase work on a shirt is that it never finishes. A chant celebrates what
happened; Second Act promises what is next. That is also why it survives a roster: a second act
is always coming, in Ann Arbor and everywhere else.</p>
<h2>The designs in the locker</h2>
<ul>{notes}</ul>
<div class="grid" style="margin:16px 0">{grid}</div>
<h2>Sizing, garments and lead times</h2>
<p>Both designs run on the standard fan-apparel sizing; apparel size ranges vary by design
({SIZE_RANGE_TO} overall) and each product page lists its exact sizes - see the
<a href="/size-guide/">size guide</a> before you order. Everything is printed after you order it:
allow a few business days for production plus shipping, and treat delivery as an estimate rather
than a guarantee for a specific game date.</p>
<h2>Where it fits in the Michigan locker</h2>
<p>The locker carries {len(MODEL['michigan'])} Michigan designs in total - slogans, vintage cuts and
city pride. For gift picks and garment comparisons read the
<a href="/guides/michigan-wolverines-shirts-buying-guide/">Michigan buying guide</a>, and for what
is trending across the roster right now see the
<a href="/2026-season/">2026 season hub</a>.</p>
<p><a class="btn" href="/michigan-wolverines-shirts/">All Michigan designs &rarr;</a></p>
<h2>Second Act shirts FAQ</h2>
{faq_html}
<p class="muted" style="font-size:.82rem">Independent fan store. Gridiron Locker is not affiliated
with, endorsed by, sponsored by or licensed by the National Football League, any NFL club, the NCAA,
any university or any player. Team and city names are used descriptively. All artwork is original,
fan-created work.</p>
</div></section>"""
    URLS.append((DOMAIN + path, "0.7", "monthly"))
    write("guides/michigan-second-act-shirts/index.html",
          head(f"{title} | {BRAND}", desc, path, "/img/hero-michigan.jpg?v=4",
               [cbs, art, faq_schema],
               ["second act shirt", "michigan second act apparel", "michigan slogan tee",
                "bryce underwood second act tee", "michigan football shirt", "go blue t-shirt",
                "ann arbor apparel", "michigan 2026 shirt"], col="michigan")
          + header("michigan") + body + footer(collection="michigan"))


HOW_ORDERING_PATH = "/how-ordering-works/"


def page_how_ordering():
    """The canonical trust page: what this store is, who charges you, who
    prints and ships, and how returns work. Every other surface (PDP hand-off
    notes, collection 'How ordering works' blocks, the trust strip) links here
    so a suspicious shopper can always reach the full story in one click.
    Copy states only what the code and data already prove - the partner split,
    the print-after-order model and the estimate-only delivery language."""
    path = HOW_ORDERING_PATH
    cb, cbs = crumbs([("Home", "/"), ("How Ordering Works", None)], path)
    partners = sorted({i["partner"] for items in MODEL.values() for i in items})
    partner_names = " and ".join(f"{esc(x)}" for x in partners)
    faqs = [
        ("Does Gridiron Locker print and ship my order?",
         f"No. Gridiron Locker is the design library and this storefront. Printing, fulfilment and "
         f"checkout are handled by our print-on-demand partners ({partner_names}), and the partner "
         "for each design is named on its product page. Items are printed after the order is placed "
         "and shipped worldwide with tracking."),
        ("Who charges me, and where do I pay?",
         "The print partner charges you. Tap Shop Now on a product page and you land on that "
         "partner's page for the exact campaign, where you choose garment style, colour and size "
         "and complete the order. Gridiron Locker never takes payment - final product price, "
         "shipping and applicable taxes are confirmed at the partner's checkout."),
        ("Are the prices on this site final?",
         "The prices shown are listed in USD as a guide. The partner's checkout shows the final "
         "price in its own currency, plus shipping and any taxes. If a partner is running a "
         "promotion, any discount appears there - we do not invent sales or countdown timers here."),
        ("How long does delivery take?",
         "Everything is printed after you order it, so allow production plus shipping time. The "
         "working estimate is 5-12 business days for US delivery with longer international transit "
         "possible; the partner's checkout shows the current estimate for your address. Delivery is "
         "an estimate, not a guaranteed date."),
        ("How do returns, exchanges and misprints work?",
         "Because each item is made to order, returns and exchanges are handled by the partner that "
         "printed it, under the policy shown at its checkout. If something arrives misprinted, "
         "damaged or wrong, send a photo and your order number via the contact form and we will "
         "raise it with the partner for you."),
    ]
    faq_html = "".join(f"<h3>{esc(q)}</h3><p>{esc(a)}</p>" for q, a in faqs)
    faq_schema = {"@context": "https://schema.org", "@type": "FAQPage",
                  "mainEntity": [{"@type": "Question", "name": q,
                                  "acceptedAnswer": {"@type": "Answer", "text": a}}
                                 for q, a in faqs]}
    title = "How Ordering Works"
    desc = ("How ordering at Gridiron Locker works: who prints and ships, who charges you, delivery "
            "estimates, returns and order help. The full, honest explainer.")
    art = {"@context": "https://schema.org", "@type": "Article",
           "headline": title, "description": desc,
           "datePublished": TODAY, "dateModified": DATA_DATE,
           "author": {"@type": "Organization", "name": BRAND},
           "publisher": {"@type": "Organization", "name": BRAND},
           "mainEntityOfPage": DOMAIN + path}
    body = f"""{cb}<section style="padding-top:6px"><div class="wrap prose">
<h1>{esc(title)}</h1>
<p>Gridiron Locker is an independent, fan-made design store. We make the original artwork and this
website; our print-on-demand partners make the physical product, charge for it and ship it. If you
have ever wondered exactly what happens when you tap <strong>Shop Now</strong>, this page is the
whole story - no small print.</p>
<h2>The three steps</h2>
<ol>
<li><strong>Pick a design here.</strong> Every product page lists the design, garment styles,
colourways, sizes, price guide and the name of the partner that prints it.</li>
<li><strong>Tap Shop Now.</strong> You land on the partner's page for that exact campaign, where you
choose garment style, colour and size and pay at their secure checkout. That is the only place an
order is placed.</li>
<li><strong>They print and ship.</strong> The item is printed after the order and dispatched with
tracking.</li>
</ol>
<h2>Who does what</h2>
<ul>
<li><strong>Gridiron Locker:</strong> original designs, this website, buying guides, and order
support - if anything goes wrong we chase the partner with you.</li>
<li><strong>{partner_names}:</strong> garment stock, printing, the checkout, payment, shipping
rates and the return policy shown at their checkout.</li>
</ul>
<h2>Prices, shipping costs and discounts</h2>
<p>Prices on this site are listed in USD as a guide. The final product price, shipping cost and
applicable taxes are confirmed at the partner's checkout, in its own currency. Any discount or
promotion is whatever the partner is actually running - we do not fabricate sales, countdowns or
coupon codes.</p>
<h2>Delivery expectations</h2>
<p>Nothing here is pre-printed. The working estimate is 5-12 business days for US delivery after
the order, with longer international transit possible; the current estimate for your address is
shown at checkout. Treat delivery as an estimate, not a guarantee for a specific game date - and if
you are buying a gift, order as early as you can. Full detail is on the
<a href="/shipping/">shipping &amp; returns page</a>.</p>
<h2>Returns, misprints and order help</h2>
<p>Returns and exchanges are handled by the printing partner under the policy at its checkout. If
an item arrives misprinted, damaged, or the wrong size was sent, send a photo and your order number
via the <a href="/contact/">contact form</a> and we will raise it with the partner for you. For
sizing - the biggest cause of avoidable exchanges - use the <a href="/size-guide/">size guide</a>
and size up if you are between sizes.</p>
<h2>Where is my order?</h2>
<p>The partner's confirmation email has your order number and, once dispatched, your tracking link.
If it is late or something looks wrong, <a href="/contact/">contact us with the order number</a> -
chasing it is part of our job.</p>
<h2>Ordering FAQ</h2>
{faq_html}
<p class="muted" style="font-size:.82rem">Independent fan store. Gridiron Locker is not affiliated
with, endorsed by, sponsored by or licensed by the National Football League, any NFL club, the NCAA,
any university or any player. Team and city names are used descriptively. All artwork is original,
fan-created work.</p>
</div></section>"""
    URLS.append((DOMAIN + path, "0.8", "monthly"))
    write("how-ordering-works/index.html",
          head(f"{title} | {BRAND}", desc, path, "/img/hero-home.jpg?v=5", [cbs, art, faq_schema],
               ["how does gridiron locker work", "gridiron locker shipping",
                "gridiron locker returns", "where is my order", "print on demand order help",
                "gridiron locker order help"])
          + header() + body + footer())


# ------------------------------------------------------- theme landing pages
# Shoppable "vibe" pages: funny football shirts and vintage football shirts.
# Search purpose (2026-11-08 competitor research, COMPETITOR-SEO-STRATEGY-
# 2026-11-08.md): both phrases are proven fan-apparel demand with commercial
# intent (Etsy/CrazyDog/TeePublic bestseller lists are full of them), and
# neither is served by a team collection page. The grids are computed from
# the live catalogue at build time - a retired slug simply drops out - and
# every design shown is a real listing with a real price. Copy describes the
# designs only: no licensed marks, no resale-vintage claims, no invented
# reviews or stock stories.

VIBE_FUNNY = [
    "limited-edition-grb2", "limited-edition-cleveland-football-copy",
    "doomsday-defense-tee", "dawg-life",
    "limited-edition-cleveland-football-beware-of-the-dawgs",
    "limited-edition-grb20", "limited-edition-grb7", "limited-edition-grb28",
    "vintage-country", "limited-edition-grb30", "limited-edition-grb8",
    "sunday-funday",
]

VIBE_VINTAGE = [
    "cleveland-football-est-1946", "classic-1946", "limited-edition-grb16",
    "dallas-football-vintage-style-tee", "dallas-football-vintage-athletic-style-f",
    "limited-edition-grb13", "second-act-qb19-vintage-football",
    "dallas-texas-vintage-athletic-style-t-sh", "michigan-bet-vintage",
    "limited-edition-grb12", "dallas-texas-vintage-athletic-sports",
    "limited-edition-grb14",
]


def page_vibe_pages():
    """Build /funny-football-shirts/ and /vintage-football-shirts/."""
    by = {it["slug"]: it for it in ALL}

    def grid(slugs):
        picks = [by[s] for s in slugs if s in by]
        return f'<div class="grid">{"".join(card(i) for i in picks)}</div>', picks

    def itemlist(name, picks):
        return {"@context": "https://schema.org", "@type": "ItemList",
                "name": name,
                "itemListElement": [
                    {"@type": "ListItem", "position": n,
                     "url": abs_url(p["url"])}
                    for n, p in enumerate(picks, 1)]}

    def faq_block(faqs):
        html = "".join(f"<h3>{esc(q)}</h3>\n<p>{a}</p>" for q, a in faqs)
        schema = {"@context": "https://schema.org", "@type": "FAQPage",
                  "mainEntity": [{"@type": "Question", "name": q,
                                  "acceptedAnswer": {"@type": "Answer",
                                                     "text": a}}
                                 for q, a in faqs]}
        return html, schema

    # ---------------- funny football shirts ----------------
    fgrid, fpicks = grid(VIBE_FUNNY)
    ffaqs = [
        ("Are these shirts printed with team logos?",
         "No. Every design is original fan artwork - team and city names appear as "
         "text, never as official marks, logos or player numbers. The full "
         '<a href="/trademark-notice/">trademark notice</a> explains the stance.'),
        ("Is a funny shirt a good gift?",
         "Humor is the most gifted category in fan apparel because it works off the "
         "field - watch parties, tailgates, office banter. Match the joke to the fan: "
         "Sunday Funday for the ritual crowd, Dawg Pound wit for Cleveland die-hards, "
         "cheesehead gags for Green Bay. Sizes and garment options are on each product "
         "page, and our "
         '<a href="/guides/football-fan-gift-guide-2026/">gift guide</a> '
         "picks by budget."),
        ("What sizes do the funny shirts come in?",
         "Most designs print on tees in sizes S-5XL; a few run on hoodies, "
         "sweatshirts or mugs. Each product page lists exactly what that design "
         "offers. Measurements live in the "
         '<a href="/size-guide/">size guide</a>.'),
        ("How long does a printed-to-order shirt take?",
         "Printing starts after you order - there is no warehouse stock. Allow a few "
         "business days for production plus shipping; the checkout shows the live "
         "estimate for your address. Details on "
         '<a href="/how-ordering-works/">how ordering works</a>.'),
    ]
    ffhtml, ffschema = faq_block(ffaqs)
    fbody = f"""
<p>Funny football shirts do the hardest job in fan apparel: they have to land the joke
<em>and</em> look right on game day. The designs below are the humor side of the locker -
Sunday Funday rituals, Dawg Pound wit, cheesehead gags and the kind of mild sarcasm that
gets a nod across a parking lot. All original fan artwork, printed on demand when you
order.</p>
<h2>The humor styles</h2>
<p><strong>Weekend ritual.</strong> Sunday Funday and Victory Monday designs name the
weekly ceremony rather than a punchline - the joke is that everyone already knows it.</p>
<p><strong>Dawg Pound wit.</strong> Cleveland humor runs loud and loyal: Beware Dawgs,
Dawg Life, and the running argument the fanbase has with its own Sundays.</p>
<p><strong>Game-day sarcasm.</strong> Defense-section chants, cheese-and-beer
self-awareness, and rivalry-adjacent jabs that stay on the right side of the line -
original phrases only, never protected marks.</p>
{fgrid}
<h2>Why these land better than a generic joke tee</h2>
<p>A generic joke tee could belong to any fan of any team. These are built from the
specific rituals our four fanbases actually have - the muni-lot energy, the cheesehead
pride, the Texas swagger - which is why the same design reads as an inside joke in the
right stadium parking lot and as ordinary humor everywhere else. Pick the fan first,
then the joke.</p>
<p class="muted small">Looking for old-school instead of funny? Browse the
<a href="/vintage-football-shirts/">vintage football shirts</a>. Gifts by budget live in
the <a href="/guides/football-fan-gift-guide-2026/">2026 gift guide</a>. Got a joke
only your group would get? <a href="/custom-t-shirts/">We will design it</a>.</p>
<h2>Funny shirt FAQ</h2>
{ffhtml}
"""
    simple_page("funny-football-shirts", "Funny Football Shirts",
                "Funny football shirts: Sunday Funday, Dawg Pound humor and game-day "
                "sarcasm for Cleveland, Green Bay, Dallas and Michigan fans. Fan-made "
                "tees, sizes S-5XL.",
                "Funny Football Shirts", fbody, "0.7",
                [ffschema, itemlist("Funny football shirts", fpicks)])

    # ---------------- vintage football shirts ----------------
    vgrid, vpicks = grid(VIBE_VINTAGE)
    vfaqs = [
        ("Are these real vintage shirts?",
         "No - and we will never pretend otherwise. Every shirt here is brand new and "
         "printed to order; the <em>designs</em> are vintage-inspired: founding-year "
         "lettering, retro athletic type and old-program artwork. For actual second-hand "
         "vintage, the resale market is where to look."),
        ("What do the years on these designs mean?",
         "The founding years fans wear as heritage - 1946 for Cleveland, 1919 for Green "
         "Bay - come from club history and appear as text in original artwork. They are "
         "used descriptively; no official logos or marks are printed."),
        ("Will a retro design fade like an old shirt?",
         "Prints are modern direct-to-garment transfers, so they wash like new apparel - "
         "the faded look lives in the artwork, not the ink. Wash inside out in cold water "
         "to keep it sharp."),
        ("Can I get a vintage-style shirt in a hoodie?",
         "Many designs print on sweatshirts and hoodies as well as tees. The product page "
         "shows every garment style that design offers, with the "
         '<a href="/size-guide/">size guide</a> for fit.'),
    ]
    vfhtml, vfschema = faq_block(vfaqs)
    vbody = f"""
<p>Vintage is fan apparel's fastest-growing style lane - retro sports designs now sit at
the center of everyday streetwear, not just memorabilia tables. This is our old-school
shelf: founding-year lettering, retro athletic type and classic program-cover artwork
across Cleveland, Green Bay, Dallas and Michigan. All of it brand new and printed on
demand - the vintage is in the design, never a false claim about the shirt.</p>
<h2>What vintage means here</h2>
<p><strong>Heritage years.</strong> Est. 1946 Cleveland and Est. 1919 Green Bay
lettering wears a founding date like a varsity patch - the reference fans read
instantly.</p>
<p><strong>Retro athletic type.</strong> Stacked repeats, wavy grooves and 1960s helmet
line work borrowed from old pennants and warm-up graphics.</p>
<p><strong>Texas and campus pride.</strong> State-flag script and vintage collegiate
vibes for the Dallas and Michigan faithful.</p>
{vgrid}
<h2>New shirts, honest promise</h2>
<p>Every piece is printed after you order it by our fulfilment partners, so nothing here
is a used garment repurposed with a story. What you get is modern fabric and print with
designs that look like they have been in the family since the Eisenhower era. Pair with
the <a href="/funny-football-shirts/">funny football shirts</a> for the full locker, or
read the <a href="/guides/">buying guides</a> for sizing and garment picks.</p>
<h2>Vintage style FAQ</h2>
{vfhtml}
"""
    simple_page("vintage-football-shirts", "Vintage Football Shirts",
                "Vintage football shirts - old-school 1946, 1919 and retro athletic "
                "designs for Cleveland, Green Bay, Dallas and Michigan fans. Printed "
                "on demand, sizes S-5XL.",
                "Vintage Football Shirts", vbody, "0.7",
                [vfschema, itemlist("Vintage football shirts", vpicks)])


def page_football_gifts():
    """Shoppable gift landing (Phase 5 'Football Gifts for Fans' collection):
    shop-by-fan-type grids over the live catalogue, complementing - not
    duplicating - the editorial gift guide (which organises by budget and
    advises; this page organises by the fan receiving the gift and sells).
    Build-time slug resolution: a retired design simply drops out. Honest
    delivery language only (printed after ordering, no guaranteed dates),
    no invented gift wrap, cards or stock claims."""
    by = {it["slug"]: it for it in ALL}

    def grid(slugs):
        picks = [by[s] for s in slugs if s in by]
        return f'<div class="grid">{"".join(card(i) for i in picks)}</div>'

    groups = [
        ("Gifts for Cleveland Browns fans", [
            "sunday-funday", "dawg-life",
            "limited-edition-cleveland-football-beware-of-the-dawgs",
            "cleveland-football-est-1946", "the-wall"],
         "/cleveland-browns-shirts/", "all Browns designs"),
        ("Gifts for Michigan fans", [
            "limited-edition-go-blue", "michigan-revenge-tour", "legacy",
            "second-act", "respond-nothing-given-everything-earned"],
         "/michigan-wolverines-shirts/", "all Michigan designs"),
        ("Gifts for Green Bay Packers fans", [
            "limited-edition-grb2", "limited-edition-grb33",
            "limited-edition-grb32", "limited-edition-grb35",
            "limited-edition-grb31"],
         "/green-bay-packers-shirts/", "all Packers designs"),
        ("Gifts for Dallas Cowboys fans", [
            "doomsday-defense-tee", "dallas-football-vintage-style-tee",
            "vintage-texas-pride", "girly-vintage-texas-pride"],
         "/dallas-cowboys-shirts/", "all Cowboys designs"),
    ]
    blocks = ""
    for h3, slugs, href, label in groups:
        blocks += (f'<h2>{esc(h3)}</h2>\n{grid(slugs)}\n'
                   f'<p><a href="{href}">See {label} &rarr;</a></p>\n')
    faqs = [
        ("What makes a good football gift?",
         "Match the gift to the fan, not the standings: a Browns fan laughs at Dawg "
         "Pound wit, a Michigan fan wears the rivalry, a Packers fan takes the cheese "
         "jokes. If you know their team but not their humor, the vintage-style "
         '<a href="/vintage-football-shirts/">classic designs</a> are the safest bet. '
         "The <a href=\"/guides/football-fan-gift-guide-2026/\">budget gift guide</a> "
         "has the longer version."),
        ("Can you deliver by a specific game or holiday date?",
         "No promises - and anyone who guarantees a date on printed-to-order gear is "
         "guessing. Printing starts after the order and shipping time depends on the "
         "address; the partner's checkout shows the live estimate. Order as early as "
         "you can and the odds are firmly in your favor."),
        ("What size should I gift?",
         "Each product page lists the sizes that design actually offers - most run "
         "S-5XL on unisex tees. When in doubt between two sizes, size up: relaxed "
         "fits better as a gift. The "
         '<a href="/size-guide/">size guide</a> has garment measurements.'),
        ("Are these officially licensed team products?",
         "No. Everything here is original, fan-created artwork made by fans for fans - "
         "team and city names appear as text, never official marks. The full story is "
         'in the <a href="/trademark-notice/">trademark notice</a>.'),
    ]
    ffhtml = "".join(f"<h3>{esc(q)}</h3>\n<p>{a}</p>" for q, a in faqs)
    ffschema = {"@context": "https://schema.org", "@type": "FAQPage",
                "mainEntity": [{"@type": "Question", "name": q,
                                "acceptedAnswer": {"@type": "Answer", "text": a}}
                               for q, a in faqs]}
    ilist = {"@context": "https://schema.org", "@type": "ItemList",
             "name": "Football gifts for fans",
             "itemListElement": [
                 {"@type": "ListItem", "position": n,
                  "url": abs_url(by[s]["url"])}
                 for n, s in enumerate(
                     [s for g in groups for s in g[1] if s in by], 1)]}
    body = f"""
<p>Gifts for football fans, sorted by the person you are buying for. Every pick below
is a live design with a real price, fan-made and printed on demand after you order -
no warehouses, no gift-wrap promises, no mystery. Want deeper picks by team
personality? Read the team gift guides: <a
href="/guides/gifts-for-cleveland-browns-fans/">Browns</a>, <a
href="/guides/michigan-wolverines-gift-ideas/">Michigan</a>, <a
href="/guides/green-bay-packers-gift-ideas/">Packers</a> and <a
href="/guides/dallas-cowboys-gift-ideas/">Dallas</a>. Buying on a budget? The
<a href="/guides/football-fan-gift-guide-2026/">2026 gift guide</a> organises picks
by price instead of person.</p>
{blocks}
<h2>Gifts for the funny fan and the vintage fan</h2>
<p>Some fans are defined by their humor, not just their team - start at
<a href="/funny-football-shirts/">Funny Football Shirts</a>. Others want something
that looks like it has been in the family since the stadium was built - start at
<a href="/vintage-football-shirts/">Vintage Football Shirts</a>. Both pages ship the
same honest way: original artwork, printed to order, worldwide shipping with
tracking.</p>
<h2>Gifting FAQ</h2>
{ffhtml}
"""
    path = "/football-gifts/"
    cb, cbs = crumbs([("Home", "/"), ("Football Gifts for Fans", None)], path)
    URLS.append((DOMAIN + path, "0.8", "weekly"))
    write("football-gifts/index.html",
          head("Football Gifts for Fans | " + BRAND,
               "Football gifts for fans - Cleveland, Green Bay, Dallas and Michigan "
               "picks from funny tees to vintage classics. Fan-made, printed on "
               "demand, sizes S-5XL.",
               path, "/img/hero-home.jpg?v=5", [cbs, ffschema, ilist],
               ["football gifts", "gifts for football fans", "browns gift ideas",
                "michigan gift ideas", "packers gifts", "game day gifts"])
          + header() + cb + f"""<main id="main"><section style="padding-top:6px">
<div class="wrap prose">
 <h1>Football Gifts for Fans</h1>{body}
</div></section></main>""" + footer())


def page_team_gift_guides():
    """Team-by-team gift guides (Phase 8 content calendar, buyer-intent
    long-tails: 'gifts for cleveland browns fans', 'michigan wolverines gift
    ideas', ...). Archetype-led - distinct from the budget-led gift guide and
    the shop-by-fan /football-gifts/ grid. Picks resolve from the live
    catalogue at build time; copy never invents prices, dates or stock."""
    by = {it["slug"]: it for it in ALL}

    def grid(slugs):
        picks = [by[s] for s in slugs if s in by]
        return f'<div class="grid">{"".join(card(i) for i in picks)}</div>'

    guides = [
        {
            "slug": "guides/gifts-for-cleveland-browns-fans",
            "title": "Best Gifts for Cleveland Browns Fans",
            "meta": ("Best gifts for Cleveland Browns fans: Dawg Pound shirts, "
                     "vintage 1946 tees and Sunday Funday picks. Fan-made "
                     "designs, printed on demand, sizes S-5XL."),
            "team": "Browns",
            "intro": ("A Browns fan does not need another bandwagon gift. They need "
                      "something that says <em>I was there for the 1-31 years and I "
                      "am still here</em>. These picks are sorted by the kind of "
                      "Browns fan you are buying for - the lifer, the Sunday "
                      "ritualist, the history buff and the eternal optimist."),
            "archetypes": [
                ("For the Dawg Pound lifer",
                 "Loud, loyal, and fluent in the Dawg Pound vocabulary. These are "
                 "the designs that read as membership cards in the muni lot.",
                 ["dawg-life", "limited-edition-cleveland-football-beware-of-the-dawgs",
                  "be-awar-of-dawg", "dwag"]),
                ("For the Sunday ritualist",
                 "The fan whose week bends around the game. Sunday Funday energy, "
                 "Victory Monday hopes.",
                 ["sunday-funday", "limited-edition-cleveland-football-copy",
                  "cleveland-victory-monday"]),
                ("For the history buff",
                 "1946 is not just a year - it is the whole personality. Heritage "
                 "lettering and classic script for the fan who knows the AAFC "
                 "chapter by heart.",
                 ["cleveland-football-est-1946", "classic-1946",
                  "cleveland-1946-tshirt"]),
                ("For the eternal optimist",
                 "Playoffs talk starts in August in this house. Belief slogans for "
                 "the fan who always thinks this is the year.",
                 ["playoffs", "go-browns", "make-them-know-your-name", "the-wall"]),
            ],
            "faqs": [
                ("What size should I buy as a gift?",
                 "Most designs print on unisex tees in sizes S-5XL - each product "
                 "page lists exactly what that design offers. If the fan is between "
                 "sizes, size up: relaxed reads better as a gift. The "
                 '<a href="/size-guide/">size guide</a> has garment measurements.'),
                ("Is Browns gear like this officially licensed?",
                 "No - and that is the point. Everything here is original, "
                 "fan-created artwork: team and city names appear as text, never "
                 'official marks. The <a href="/trademark-notice/">trademark '
                 'notice</a> explains the stance.'),
                ("When should I order for the holidays?",
                 "Everything is printed after the order, so order as early as you "
                 "can - nobody can honestly guarantee a delivery date on "
                 "print-on-demand gear. The partner checkout shows the live "
                 "shipping estimate for the address."),
            ],
        },
        {
            "slug": "guides/michigan-wolverines-gift-ideas",
            "title": "Michigan Wolverines Gift Ideas",
            "meta": ("Michigan Wolverines gift ideas for every kind of fan - Go "
                     "Blue classics, rivalry tees and belief slogans. Fan-made "
                     "designs, printed on demand, sizes S-5XL."),
            "team": "Michigan",
            "intro": ("Michigan fans run on belief and rivalry. The right gift lands "
                      "the specific frequency of the fan you are buying for - the "
                      "Go Blue classicist, the rivalry historian, the believer, or "
                      "the fan reliving the greatest moments in the program's "
                      "memory. (Shopping near the November rivalry game? Order "
                      "early - the whole sport does.)"),
            "archetypes": [
                ("For the Go Blue classicist",
                 "Maize and blue, no explanation needed. The designs that look "
                 "right at the Big House, at a watch party, or at a graduation "
                 "brunch in Ann Arbor.",
                 ["limited-edition-go-blue", "maize-out", "michigan"]),
                ("For the rivalry historian",
                 "'Vs Everybody' energy in wearable form - for the fan whose "
                 "favorite holiday is the last Saturday in November.",
                 ["m-vs-everybody", "michigan-v-everybody", "michigan-revenge-tour"]),
                ("For the believer",
                 "The mantra shelf: nothing given, everything earned, second acts "
                 "and bet-on-yourself energy.",
                 ["respond-nothing-given-everything-earned", "legacy", "second-act",
                  "michigan-bet", "bet-m"]),
                ("For the moment fan",
                 "The plays that still get brought up at every tailgate - rendered "
                 "as slogans and numbers, never as official broadcasts.",
                 ["limited-edition-h-a-i-l-mary", "one-second", "bryce-19"]),
            ],
            "faqs": [
                ("What makes a good Michigan gift over a generic one?",
                 "Phrasing. Michigan fans respond to the specific language of the "
                 "fanbase - Go Blue, Vs Everybody, the belief slogans - not a "
                 "generic block M. Every pick above carries that language as "
                 "original artwork."),
                ("Do you have Michigan gear for women?",
                 "Several designs print on women's and relaxed-fit garments as "
                 "well as unisex tees - the product page shows every garment style "
                 "available for that design, and the "
                 '<a href="/size-guide/">size guide</a> covers measurements.'),
                ("Can something arrive before the rivalry game?",
                 "No honest store guarantees that on printed-to-order gear. "
                 "Production plus shipping is address-dependent; the partner "
                 "checkout shows the live estimate. Order weeks ahead, not days."),
            ],
        },
        {
            "slug": "guides/green-bay-packers-gift-ideas",
            "title": "Green Bay Packers Gift Ideas",
            "meta": ("Green Bay Packers gift ideas - cheesehead humor, Sunday "
                     "Funday tailgate tees and vintage 1919 designs. Fan-made, "
                     "printed on demand, sizes S-5XL."),
            "team": "Packers",
            "intro": ("Packers fandom is a lifestyle with its own food groups - "
                      "cheese, beer and frozen tundra. The picks below are sorted "
                      "by the kind of Packers fan you are buying for, from the "
                      "cheesehead comedian to the 10VE believer."),
            "archetypes": [
                ("For the cheesehead comedian",
                 "The fan who has leaned all the way in. Cheese beer, game-day "
                 "cheeseheads and heart-shaped cheese - a couple of these print on "
                 "mugs and beanies too, which is as close to a cheat code as "
                 "gift shopping gets.",
                 ["limited-edition-grb7", "limited-edition-grb28",
                  "limited-edition-grb8", "limited-edition-grb32",
                  "limited-edition-grb35"]),
                ("For the Sunday tailgater",
                 "Make Me Drink energy - the fan whose tailgate has a soundtrack "
                 "and a theme. Sunday Funday designs for the ritual crowd.",
                 ["limited-edition-grb2", "limited-edition-grb20",
                  "limited-edition-grb21"]),
                ("For the vintage lover",
                 "Est. 1919 lettering and retro stacked type for the fan who "
                 "treats the franchise like a century-long story - because it is.",
                 ["limited-edition-grb16", "limited-edition-grb13",
                  "limited-edition-grb12"]),
                ("For the 10VE believer",
                 "The number says everything. Helmet graphics, flag numbers and "
                 "one warm hoodie for the cold months.",
                 ["limited-edition-grb33", "limited-edition-grb30",
                  "limited-edition-grb31"]),
            ],
            "faqs": [
                ("What do Packers fans actually want as gifts?",
                 "Humor that shows you know the culture beats generic green and "
                 "gold every time. Cheesehead wit, Sunday Funday tailgate humor "
                 "and 1919 heritage covers almost every Packers personality."),
                ("Any gift that is not a t-shirt?",
                 "Yes - a couple of designs in this guide print on mugs and "
                 "knit beanies, and several print on hoodies and sweatshirts. "
                 "Each product page lists the full garment range for that design."),
                ("Is this officially licensed Packers merchandise?",
                 "No. It is original fan artwork - names and cities appear as "
                 "text only, never official logos. Full details in the "
                 '<a href="/trademark-notice/">trademark notice</a>.'),
            ],
        },
        {
            "slug": "guides/dallas-cowboys-gift-ideas",
            "title": "Dallas Cowboys Gift Ideas",
            "meta": ("Dallas Cowboys gift ideas for the Texas-proud fan - "
                     "Doomsday Defense, vintage 1960 helmet tees and flag "
                     "pride. Fan-made, printed on demand, sizes S-5XL."),
            "team": "Cowboys",
            "intro": ("Cowboys fandom runs bigger than football - it is Texas "
                      "itself. The safest gifts lean into that: defense-section "
                      "mythology, vintage helmet glory and Lone Star pride. The "
                      "locker here is deliberately tight; every design earns its "
                      "place."),
            "archetypes": [
                ("For the defense-section loyalist",
                 "Doomsday is a promise, not a slogan. For the fan who watches "
                 "the game from behind the couch on third down.",
                 ["doomsday-defense-tee"]),
                ("For the Texas-proud fan",
                 "Flag pride and state swagger - designs where the star is a "
                 "lone star of the state kind.",
                 ["vintage-texas-pride", "dallas-flag-tee", "vintage-country"]),
                ("For the vintage fan",
                 "1960 helmet line work and lightning-star retro graphics: the "
                 "look of programs and pennants from the early dynasty years.",
                 ["dallas-football-vintage-style-tee",
                  "dallas-football-vintage-athletic-style-f",
                  "dallas-texas-vintage-athletic-style-t-sh",
                  "dallas-texas-vintage-athletic-sports"]),
                ("For the fan who likes it girly",
                 "Retro-glam team spirit - the design that pairs with game-day "
                 "jewelry rather than replacing it.",
                 ["girly-vintage-texas-pride"]),
            ],
            "faqs": [
                ("What is a good Cowboys gift that is not another star logo tee?",
                 "Vintage-athletic designs and Texas pride pieces. They read as "
                 "style first and fandom second, which is exactly why people who "
                 "'already have enough Cowboys stuff' still wear them."),
                ("Do the vintage Dallas designs come in women's sizes?",
                 "Several designs print on women's fits - check the product page "
                 "for that design's full garment and size list before ordering."),
                ("How fast can a gift ship?",
                 "Printing starts after the order; shipping time depends on the "
                 "destination. The partner checkout shows the live estimate - we "
                 "do not make delivery promises nobody can keep."),
            ],
        },
    ]
    tail = ('<h2>More gift help</h2>\n<p>Shopping by budget instead of by team? The '
            '<a href="/guides/football-fan-gift-guide-2026/">2026 football fan gift '
            'guide</a> sorts picks by price. Prefer to browse by vibe? Start with '
            '<a href="/funny-football-shirts/">Funny Football Shirts</a>, '
            '<a href="/vintage-football-shirts/">Vintage Football Shirts</a> or the '
            'full <a href="/football-gifts/">Football Gifts</a> shop page. Other '
            'teams: '
            + " · ".join(
                f'<a href="/{g["slug"]}/">{esc(g["team"])} gift guide</a>'
                for g in guides)
            + '.</p>')
    for n, g in enumerate(guides):
        blocks = ""
        for h2, blurb, slugs in g["archetypes"]:
            blocks += (f'<h2>{esc(h2)}</h2>\n<p>{blurb}</p>\n{grid(slugs)}\n')
        others = "".join(
            f'<h3>{esc(o["title"])}</h3>\n<p><a href="/{o["slug"]}/">{esc(o["title"])} '
            '&rarr;</a></p>' for o in guides if o is not g)
        faq_html = "".join(f"<h3>{esc(q)}</h3>\n<p>{a}</p>" for q, a in g["faqs"])
        faq_schema = {"@context": "https://schema.org", "@type": "FAQPage",
                      "mainEntity": [{"@type": "Question", "name": q,
                                      "acceptedAnswer": {"@type": "Answer",
                                                         "text": a}}
                                     for q, a in g["faqs"]]}
        picks = [by[s] for a in g["archetypes"] for s in a[2] if s in by]
        ilist = {"@context": "https://schema.org", "@type": "ItemList",
                 "name": g["title"],
                 "itemListElement": [
                     {"@type": "ListItem", "position": n2,
                      "url": abs_url(p["url"])}
                     for n2, p in enumerate(picks, 1)]}
        body = (f'<p>{g["intro"]}</p>\n{blocks}\n'
                f'<h2>{esc(g["team"])} gift FAQ</h2>\n{faq_html}\n{tail}\n'
                f'<h2>Other team gift guides</h2>\n{others}')
        simple_page(g["slug"], g["title"], g["meta"], g["title"], body, "0.7",
                    [faq_schema, ilist], crumb_label=g["title"])


def page_custom_t_shirts():
    """SEO landing page for the custom-design service, targeting the rising
    generic query cluster ("custom t shirts" +2.4% in the Merchant Center
    trends report 2026-11-09, US, last 7 days) and the long-tail around it
    ("custom football shirts", "design your own football shirt"). The
    homepage section keeps the in-page anchor; this page exists so the
    service can rank and so sitewide Custom Design links point at a real
    URL instead of a homepage fragment. Commercial route: the same free-
    inquiry form - we reply with a proof and a price. Nothing on this page
    invents a price, a turnaround guarantee or an order minimum."""
    path = "/custom-t-shirts/"
    cb, cbs = crumbs([("Home", "/"), ("Custom T Shirts", None)], path)
    faqs = [
        ("How much does a custom t shirt cost?",
         "The inquiry is free. Pricing depends on the garment and the scope of "
         "the design, so we reply with a proof and a price before anything is "
         "made - you approve both before there is any order."),
        ("Can I order just one custom shirt?",
         "Yes. Custom designs are printed on demand, so there is no minimum "
         "order - one shirt is a normal order, and the same file can go on "
         "hoodies, sweatshirts, mugs or beanies later."),
        ("How long does a custom design take?",
         "We usually reply by email within 1-2 days with the first proof. "
         "After you approve it, printing is made to order and ships with "
         "tracking - allow production plus shipping time for delivery."),
        ("What should I put in my request?",
         "The phrase or idea is the heart of it, then the team or theme, your "
         "colors and anything behind the story - a family motto, a group "
         "slogan, a running joke. The more specific the brief, the closer the "
         "first proof lands."),
        ("Is custom work officially licensed team merchandise?",
         "No - and nothing we make is. Custom designs are original artwork in "
         "the same fan-made style as the shop: names and cities as text, never "
         "official marks. The "
         '<a href="/trademark-notice/">trademark notice</a> explains the stance.'),
    ]
    faq_html = "".join(f"<h3>{esc(q)}</h3>\n<p>{a}</p>" for q, a in faqs)
    faq_schema = {"@context": "https://schema.org", "@type": "FAQPage",
                  "mainEntity": [{"@type": "Question", "name": q,
                                  "acceptedAnswer": {"@type": "Answer", "text": a}}
                                 for q, a in faqs]}
    body = f"""
<p>Custom t shirts for football fans: your phrase, your colors, your game day. Send
the idea and we turn it into an original football graphic - one you can buy a single
copy of, printed on demand and shipped with tracking. It starts as a free inquiry
with a proof and a price before anything is made.</p>
<h2>How a custom shirt happens</h2>
<p><strong>01 - Your idea.</strong> A phrase, a nickname, a family motto, a group
slogan or a running joke, plus the team and the colors.</p>
<p><strong>02 - Our design.</strong> We turn the brief into an original football
graphic in the same hand-drawn spirit as the shop, and send a proof with a price.</p>
<p><strong>03 - Your shirt.</strong> Approve both and it prints on demand - tees,
hoodies, sweatshirts, long sleeves, mugs or beanies, one at a time, no minimum.</p>
<h2>What makes a great brief</h2>
<p>The strongest requests name the exact words you want on the shirt and who they
are for. "DAWG POUND FOREVER in orange and brown" beats "something for a Browns
fan" every time - but the story behind the words matters too: the best custom
designs come from jokes only one group of people would get.</p>
{custom_design()}
<h2>Custom design FAQ</h2>
{faq_html}
<p class="muted small">Not after something custom? Browse the live designs in
<a href="/collections/">all collections</a>, start with
<a href="/funny-football-shirts/">Funny Football Shirts</a> or
<a href="/vintage-football-shirts/">Vintage Football Shirts</a>, and check the
<a href="/size-guide/">size guide</a> before you order.</p>
"""
    URLS.append((DOMAIN + path, "0.8", "weekly"))
    write("custom-t-shirts/index.html",
          head("Custom T Shirts for Football Fans | " + BRAND,
               "Custom t shirts from your idea: send the phrase, team and colors "
               "- we design an original football graphic you buy one at a time. "
               "Free inquiry, fast reply.",
               path, "/img/custom-tee1.jpg", [cbs, faq_schema],
               ["custom t shirts", "custom football shirts",
                "design your own football shirt", "custom team shirt",
                "custom fan apparel"])
          + header() + cb + f"""<main id="main"><section style="padding-top:6px">
<div class="wrap prose">
 <h1>Custom T Shirts for Football Fans</h1>{body}
</div></section></main>""" + footer(popup=False))


GIFT_GUIDE_PATH = "/guides/football-fan-gift-guide-2026/"


def page_gift_guide():
    """Seasonal gift landing (Q4): budget bands and team picks computed from
    the live catalogue at build time, so nothing here can go stale against a
    delisting. Delivery language stays estimate-only (qa shipping-claims) and
    no wrap, no guaranteed dates and no invented stock claims."""
    path = GIFT_GUIDE_PATH
    cb, cbs = crumbs([("Home", "/"), ("Guides", "/guides/"),
                      ("Football Fan Gift Guide 2026", None)], path)

    def pick(team, slugs):
        by = {x["slug"]: x for x in MODEL[team]}
        return [by[s] for s in slugs if s in by]

    sayings = {
        "playoffs": "The fan conversation in one word - the gift for the eternal optimist.",
        "dawg-life": "Funny, loud and unmistakably Cleveland.",
        "cleveland-victory-monday": "For the Monday-after ritual.",
        "classic-1946": "Vintage heritage lettering for the fan who likes the history.",
        "second-act": "The phrase of the moment - the next chapter, in two words.",
        "legacy": "One word that works on any Michigan fan.",
        "maize-out": "Game-day colour-out energy, wearable anywhere.",
        "m-vs-everybody": "Us-against-the-world, set in type.",
        "limited-edition-grb29": "Two words, gold stripes - the safe win for any Pack fan.",
        "limited-edition-grb22": "The Monday-after ritual, in green and gold.",
        "limited-edition-grb32": "A cheese wedge shaped like a heart. That is the gift.",
        "limited-edition-grb15": "Retro property-of lettering - the heritage pick.",
        "limited-edition-grb35": "A mug, not a shirt - the size-proof gift.",
        "doomsday-defense-tee": "Retro skull lettering for the defence nerd.",
        "vintage-country": "The funny one. Texas energy in four words.",
        "dallas-flag-tee": "Distressed flag styling - the understated pick.",
        "vintage-texas-pride": "State-flag pride for the fan who wears it everywhere.",
    }
    groups = [
        ("Cleveland fans", "cleveland-browns", "Cleveland",
         ("playoffs", "dawg-life", "cleveland-victory-monday", "classic-1946"),
         "/cleveland-browns-shirts/", "/guides/cleveland-browns-shirts-buying-guide/"),
        ("Michigan fans", "michigan", "Michigan",
         ("second-act", "legacy", "maize-out", "m-vs-everybody"),
         "/michigan-wolverines-shirts/", "/guides/michigan-wolverines-shirts-buying-guide/"),
        ("Green Bay fans", "green-bay-packers", "Green Bay",
         ("limited-edition-grb29", "limited-edition-grb22", "limited-edition-grb32",
          "limited-edition-grb15", "limited-edition-grb35"),
         "/green-bay-packers-shirts/", "/guides/green-bay-packers-shirts-buying-guide/"),
        ("Dallas fans", "dallas-cowboys", "Dallas",
         ("doomsday-defense-tee", "vintage-country", "dallas-flag-tee", "vintage-texas-pride"),
         "/dallas-cowboys-shirts/", "/guides/dallas-cowboys-shirts-buying-guide/"),
    ]
    blocks = []
    for heading, team, col_name, slugs, col_url, guide_url in groups:
        items = pick(team, slugs)
        lis = "".join(
            f'<li><strong><a href="{esc(store_href(i))}">{esc(i["name"])}</a></strong> '
            f'(${i["price"]:.2f}) - {esc(sayings.get(i["slug"], "What it says on the shirt: " + i["art"]))}</li>'
            for i in items)
        blocks.append(
            f'<h2>Gifts for {esc(heading)}</h2><ul>{lis}</ul>'
            f'<p><a class="link" href="{esc(col_url)}">All {esc(col_name)} designs</a> &middot; '
            f'<a class="link" href="{esc(guide_url)}">full buying guide</a></p>')
    team_blocks = "".join(blocks)
    cheap = sorted((x for items in MODEL.values() for x in items
                    if x["price"] <= 21.99 and x["theme"] != "player"),
                   key=lambda x: x["price"])[:4]
    cheap_grid = "".join(card(i) for i in cheap)
    prices = sorted({x["price"] for items in MODEL.values() for x in items})
    faqs = [
        ("What is a good football fan gift under $25?",
         f"Most of the locker lands under $25: slogan tees at ${prices[1]:.2f}-${prices[3]:.2f} and "
         f"mugs from ${prices[0]:.2f}. The budget row above is picked from the live catalogue, and "
         "every product page shows its own price guide."),
        ("How do I pick a size for a gift?",
         "Measure a shirt the person already owns flat across the chest and match the numbers on "
         "the size guide - or use the hoodie hint: fleece styles run roomier than tees. If you are "
         "between sizes or unsure, order one size up."),
        ("Will a gift arrive in time?",
         "Everything is printed after the order is placed. The working estimate is 5-12 business "
         "days for US delivery plus any international transit, shown at checkout - that is an "
         "estimate, not a guaranteed date. For gifting, order as early as you can."),
        ("Can I return a gift that is the wrong size?",
         "Returns and exchanges are handled by the print partner under the policy at its checkout. "
         "If something goes wrong, send the order number and a photo via the contact form and we "
         "will raise it with the partner for you."),
        ("Are these officially licensed products?",
         "No. Every design is independent fan art made by an independent designer. We are not "
         "affiliated with, endorsed by or licensed by any league, club or university."),
    ]
    faq_html = "".join(f"<h3>{esc(q)}</h3><p>{esc(a)}</p>" for q, a in faqs)
    faq_schema = {"@context": "https://schema.org", "@type": "FAQPage",
                  "mainEntity": [{"@type": "Question", "name": q,
                                  "acceptedAnswer": {"@type": "Answer", "text": a}}
                                 for q, a in faqs]}
    title = "Football Fan Gift Guide 2026"
    desc = ("Gifts for football fans by budget and team: slogan tees and mugs from "
            f"${prices[0]:.2f}, sizing help for gifting, and honest delivery estimates.")
    art = {"@context": "https://schema.org", "@type": "Article",
           "headline": title, "description": desc,
           "datePublished": TODAY, "dateModified": DATA_DATE,
           "author": {"@type": "Organization", "name": BRAND},
           "publisher": {"@type": "Organization", "name": BRAND},
           "mainEntityOfPage": DOMAIN + path,
           "image": DOMAIN + "/img/hero-home.jpg?v=5"}
    body = f"""{cb}<section style="padding-top:6px"><div class="wrap prose">
<h1>{esc(title)}</h1>
<p class="muted">Updated {TODAY} &middot; {N_DESIGNS} designs &middot; 4 teams &middot; from
${prices[0]:.2f}</p>
<p>Buying for a football fan beats buying for a fashion fan: the rules are simple, the phrases are
known, and nobody has ever been upset about a game-day tee. Everything here is picked from the live
catalogue - original, fan-made designs, printed after the order and shipped worldwide.</p>
<h2>Stocking stuffers under $22</h2>
<p>Small budget, real gift: mugs and tees from the value end of the locker.</p>
<div class="grid" style="margin:16px 0">{cheap_grid}</div>
{team_blocks}
<h2>Gifting without knowing their size</h2>
<p>The single best trick: measure a shirt they already like flat across the chest and match the
numbers on the <a href="/size-guide/">size guide</a>. Fleece (hoodies, crewnecks) runs roomier than
tees; if you are unsure or between sizes, order one size up. Every product page lists the exact
sizes that design offers.</p>
<h2>Order early - the honest version</h2>
<p>Everything is printed after the order is placed: the working estimate is 5-12 business days for
US delivery plus any international transit, and the current estimate for the address is shown at
the partner's checkout. That is an estimate, not a guaranteed date - so for gifting, order as early
as you can. How the whole flow works is explained on the
<a href="/how-ordering-works/">how ordering works</a> page, and returns are covered on
<a href="/shipping/">shipping &amp; returns</a>.</p>
<h2>Gift guide FAQ</h2>
{faq_html}
<p><a class="btn" href="/collections/">Browse all collections &rarr;</a></p>
<p class="muted" style="font-size:.82rem">Independent fan store. Gridiron Locker is not affiliated
with, endorsed by, sponsored by or licensed by the National Football League, any NFL club, the NCAA,
any university or any player. Team and city names are used descriptively. All artwork is original,
fan-created work.</p>
</div></section>"""
    URLS.append((DOMAIN + path, "0.7", "monthly"))
    write("guides/football-fan-gift-guide-2026/index.html",
          head(f"{title} | {BRAND}", desc, path, "/img/hero-home.jpg?v=5", [cbs, art, faq_schema],
               ["football fan gifts", "gifts for football fans", "nfl fan gifts",
                "football shirt gift", "football gifts under 25", "sports fan gifts 2026"])
          + header() + body + footer())


MVE_PATH = "/guides/michigan-vs-everybody-shirts/"


def page_michigan_vs_everybody():
    """Editorial guide for the "Vs Everybody" slogan family - the largest query
    cluster in the GSC export without dedicated content ("michigan vs everybody
    shirt / gear / sweatshirt / crewneck", "michigan against everybody shirt",
    "michigan vs the world shirt"). Same house rules as the Second Act guide:
    every design claim reads the live catalogue, empty-picks guard retires the
    page with the designs, slogan-first copy, player references stay text-only."""
    path = MVE_PATH
    by_slug = {x["slug"]: x for x in MODEL["michigan"]}
    picks = [by_slug[s] for s in ("m-vs-everybody", "michigan-v-everybody")
             if s in by_slug]
    if not picks:
        return
    cb, cbs = crumbs([("Home", "/"), ("Guides", "/guides/"),
                      ("Michigan Vs Everybody Shirts", None)], path)
    sayings = {
        "m-vs-everybody": ("The shorthand version - what fans actually type when they "
                           "mean it fast. Two words, one team."),
        "michigan-v-everybody": ("The full-name version - reads like a fixture list and "
                                 "means exactly the same thing."),
    }
    prices = sorted(x["price"] for x in picks)
    garments = sorted({g for i in picks for g in i["styles"]})
    garment_line = ", ".join(garments) if garments else "tees and more"
    notes = "".join(
        f'<li><strong><a href="{esc(store_href(i))}">{esc(i["name"])}</a></strong> '
        f'(${i["price"]:.2f}, {esc(i["garment"])}) - {esc(sayings.get(i["slug"], i["art"]))}</li>'
        for i in picks)
    grid = "".join(card(i) for i in picks)
    faqs = [
        ("What does Vs Everybody mean to Michigan fans?",
         "It is the us-against-the-world phrase: one team, everyone else, no middle "
         "ground. Fans say it before big games, after bad calls and on shirts all year - "
         "and unlike a score or a roster, the phrase never goes out of date."),
        ("Are these shirts officially licensed?",
         "No. Gridiron Locker is an independent, fan-made store. Designs are original "
         "artwork that uses team and city words descriptively to say who a design is for. "
         "We are not affiliated with, endorsed by or licensed by any league, club or "
         "university."),
        ("Which design should I pick - M vs Everybody or Michigan v Everybody?",
         "They say the same thing in two registers. M vs Everybody is the shorthand - "
         "shorter on the chest, faster to read. Michigan v Everybody spells it out and "
         "reads more like a fixture. Both are lettering designs: no faces, no likenesses."),
        ("What sizes do the Vs Everybody shirts come in?",
         f"Apparel size ranges vary by design ({SIZE_RANGE_TO} overall) and each product "
         "page lists its exact sizes. Measure a shirt you own flat across the chest and "
         "match the size guide; between sizes, go up one."),
        ("How long does a Vs Everybody shirt take to arrive?",
         "Everything is printed after you order it. Delivery is an estimate: 5-12 "
         "business days in the US, with longer international transit possible; arrival "
         "before a specific game is not guaranteed."),
    ]
    faq_html = "".join(f"<h3>{esc(q)}</h3><p>{esc(a)}</p>" for q, a in faqs)
    faq_schema = {"@context": "https://schema.org", "@type": "FAQPage",
                  "mainEntity": [{"@type": "Question", "name": q,
                                  "acceptedAnswer": {"@type": "Answer", "text": a}}
                                 for q, a in faqs]}
    title = "Michigan Vs Everybody Shirts: The Phrase Explained"
    desc = ("What Vs Everybody means to Michigan fans and the shirts that carry it: the "
            "two live designs, the garment styles they print on, sizing and lead times.")
    art = {"@context": "https://schema.org", "@type": "Article",
           "headline": title, "description": desc,
           "datePublished": TODAY, "dateModified": DATA_DATE,
           "author": {"@type": "Organization", "name": BRAND},
           "publisher": {"@type": "Organization", "name": BRAND},
           "mainEntityOfPage": DOMAIN + path,
           "image": DOMAIN + "/img/hero-michigan.jpg?v=4"}
    body = f"""{cb}<section style="padding-top:6px"><div class="wrap prose">
<h1>{esc(title)}</h1>
<p class="muted">Updated {TODAY} &middot; {len(picks)} live designs &middot; from
${prices[0]:.2f}</p>
<p>Every fanbase has one phrase that needs no explanation inside the room and all the
explanation outside it. For Michigan it is two words. This is what fans mean when they say
Vs Everybody - and the designs in the locker that carry it.</p>
<h2>What Vs Everybody means</h2>
<p>The phrase names a mood, not a matchup: one team against everyone else, proudly. It is
why the same three words show up in searches in every possible spelling - vs everybody,
against everybody, vs the world - and why they work on a shirt long after any single game
is forgotten. A chant celebrates what happened; Vs Everybody announces who you are.</p>
<h2>The designs in the locker</h2>
<ul>{notes}</ul>
<div class="grid" style="margin:16px 0">{grid}</div>
<h2>The garments it prints on</h2>
<p>Both designs are lettering-first and print across {esc(garment_line)} - the same phrase
on a tee for September and on a crewneck or hoodie for December. Styles, colourways and
exact sizes are listed on each product page, and everything is printed after you order it,
so nothing sells out.</p>
<h2>Sizing, garments and lead times</h2>
<p>Standard fan-apparel sizing applies; apparel size ranges vary by design
({SIZE_RANGE_TO} overall) and each product page lists its exact sizes - see the
<a href="/size-guide/">size guide</a> before you order. Delivery is an estimate: 5-12
business days in the US plus any international transit, not a guarantee for a specific
game date.</p>
<h2>Where it fits in the Michigan locker</h2>
<p>The locker carries {len(MODEL['michigan'])} Michigan designs in total. For gift picks
and garment comparisons read the
<a href="/guides/michigan-wolverines-shirts-buying-guide/">Michigan buying guide</a>, for
the year-two story see the
<a href="/guides/michigan-second-act-shirts/">Second Act guide</a>, and for what is
trending across the roster right now see the
<a href="/2026-season/">2026 season hub</a>.</p>
<p><a class="btn" href="/michigan-wolverines-shirts/">All Michigan designs &rarr;</a></p>
<h2>Vs Everybody shirts FAQ</h2>
{faq_html}
<p class="muted" style="font-size:.82rem">Independent fan store. Gridiron Locker is not affiliated
with, endorsed by, sponsored by or licensed by the National Football League, any NFL club, the NCAA,
any university or any player. Team and city names are used descriptively. All artwork is original,
fan-created work.</p>
</div></section>"""
    URLS.append((DOMAIN + path, "0.7", "monthly"))
    write("guides/michigan-vs-everybody-shirts/index.html",
          head(f"{title} | {BRAND}", desc, path, "/img/hero-michigan.jpg?v=4",
               [cbs, art, faq_schema],
               ["michigan vs everybody shirt", "michigan vs everybody gear",
                "michigan vs everybody sweatshirt", "michigan vs everybody crewneck",
                "michigan against everybody shirt", "michigan vs the world shirt",
                "michigan football shirt"], col="michigan")
          + header("michigan") + body + footer(collection="michigan"))


def page_guides():
    week1_card = ('<div class="panel" style="margin-bottom:14px;border-top:3px solid var(--ink)">'
                  '<h3><a href="/guides/2026-week-1-shirts/">2026 Week 1 Fan Shirts: '
                  'Kickoff Fits &amp; Slogan Tees</a></h3>'
                  '<p class="muted" style="margin:0">Every Week 1 kickoff date, the slogan direction '
                  f'for each team and the graphics to order now  -  {esc(season_recap_short())}</p></div>')
    second_act_card = ('<div class="panel" style="margin-bottom:14px;border-top:3px solid var(--ink)">'
                       '<h3><a href="/guides/michigan-second-act-shirts/">'
                       'Michigan Second Act Shirts: The Slogan Explained</a></h3>'
                       '<p class="muted" style="margin:0">What fans mean when they say "Second Act", '
                       'the live designs that carry it, sizing and lead times.</p></div>')
    gift_card = ('<div class="panel" style="margin-bottom:14px;border-top:3px solid var(--ink)">'
                 '<h3><a href="/guides/football-fan-gift-guide-2026/">'
                 'Football Fan Gift Guide 2026</a></h3>'
                 '<p class="muted" style="margin:0">Gifts by budget and team: stocking stuffers, '
                 'slogan picks for all four collections, sizing help and honest delivery '
                 'estimates.</p></div>')
    vs_card = ('<div class="panel" style="margin-bottom:14px;border-top:3px solid var(--ink)">'
               '<h3><a href="/guides/michigan-vs-everybody-shirts/">'
               'Michigan Vs Everybody Shirts: The Phrase Explained</a></h3>'
               '<p class="muted" style="margin:0">What "Vs Everybody" means to Michigan fans, '
               'the two live designs that carry it, the garments they print on and sizing.</p>'
               '</div>')
    funny_card = ('<div class="panel" style="margin-bottom:14px"><h3>'
                  '<a href="/funny-football-shirts/">Funny Football Shirts</a></h3>'
                  '<p class="muted" style="margin:0">The shoppable humor page: Sunday Funday, '
                  'Dawg Pound wit and game-day sarcasm across all four teams.</p></div>')
    vintage_card = ('<div class="panel" style="margin-bottom:14px"><h3>'
                    '<a href="/vintage-football-shirts/">Vintage Football Shirts</a></h3>'
                    '<p class="muted" style="margin:0">The shoppable old-school page: heritage '
                    'years, retro athletic type and classic program-cover vibes.</p></div>')
    gifts_card = ('<div class="panel" style="margin-bottom:14px"><h3>'
                  '<a href="/football-gifts/">Football Gifts for Fans</a></h3>'
                  '<p class="muted" style="margin:0">The shoppable gift page: picks '
                  'sorted by the fan you are buying for, across all four teams.</p></div>')
    team_gift_cards = "".join(
        f'<div class="panel" style="margin-bottom:14px"><h3>'
        f'<a href="/guides/{s}/">{t}</a></h3>'
        f'<p class="muted" style="margin:0">{d}</p></div>'
        for s, t, d in [
            ("gifts-for-cleveland-browns-fans",
             "Best Gifts for Cleveland Browns Fans",
             "Gift picks by the kind of Browns fan: Dawg Pound lifer, Sunday "
             "ritualist, history buff, eternal optimist."),
            ("michigan-wolverines-gift-ideas",
             "Michigan Wolverines Gift Ideas",
             "Go Blue classics, rivalry tees and belief slogans, sorted by fan "
             "personality."),
            ("green-bay-packers-gift-ideas",
             "Green Bay Packers Gift Ideas",
             "Cheesehead humor, tailgate picks and vintage 1919 designs for "
             "every kind of Packers fan."),
            ("dallas-cowboys-gift-ideas",
             "Dallas Cowboys Gift Ideas",
             "Doomsday Defense, Texas flag pride and vintage helmet styles for "
             "the Texas-proud fan."),
        ])
    custom_card = ('<div class="panel" style="margin-bottom:14px"><h3>'
                   '<a href="/custom-t-shirts/">Custom T Shirts</a></h3>'
                   '<p class="muted" style="margin:0">Your phrase, your colors: '
                   'the free custom-design service explained, with the request '
                   'form.</p></div>')
    cards = (week1_card + second_act_card + vs_card + gift_card + funny_card
             + vintage_card + gifts_card + team_gift_cards + custom_card)
    for k in ORDER:
        c = COLLECTIONS[k]
        cards += (f'<div class="panel" style="margin-bottom:14px"><h3><a href="/guides/{c["slug"]}-buying-guide/">'
                  f'The {esc(c["short"])} Fan Apparel Buying Guide</a></h3>'
                  f'<p class="muted" style="margin:0">How to pick between {len(MODEL[k])} designs: sizing, '
                  f'garment styles, gift picks and what each graphic actually says.</p></div>')
    simple_page("guides", "Football Fan Apparel Buying Guides",
        "Buying guides for football fan apparel: how to choose sizes, garment styles and designs for "
        "Cleveland, Green Bay, Dallas and Michigan supporters.",
        "Buying Guides", f"""
<p>Practical guides for picking the right fan piece - written for people buying for themselves and
people buying gifts.</p>
<h2 class="sr-only">Team Buying Guides</h2>{cards}""", "0.6")

    for k in ORDER:
        c = COLLECTIONS[k]
        items = MODEL[k]
        prices = sorted(x["price"] for x in items)
        by_theme = {}
        for i in items:
            by_theme.setdefault(i["theme"], []).append(i)
        secs = ""
        theme_titles = {"player": "Player tribute designs", "funny": "Funny designs",
                        "retro": "Vintage and retro designs", "playoff": "Playoff and big-game designs",
                        "city": "City and state pride designs", "classic": "Classic everyday designs",
                        "family": "Gift designs for family and partners",
                        "halloween": "All-over print statement designs"}
        for t, lst in sorted(by_theme.items(), key=lambda x: -len(x[1])):
            links = "".join(f'<li><a href="{esc(store_href(i))}">{esc(i["name"])}</a> - {esc(i["art"][:90])} '
                            f'(${i["price"]:.2f})</li>' for i in lst[:8])
            secs += f"<h2>{theme_titles.get(t, t.title())}</h2><ul>{links}</ul>"
        qb1_sec = ""
        dearborn_sec = ""
        related_sec = ""
        if k == "cleveland-browns":
            # seo_engine seed opportunity QB1 BATTLE (2026-10-28): guide
            # addendum, slogan-only. The player-specific designs are retired,
            # so the section maps the QB1 search to slogans that outlast a
            # depth chart (house rule: no player-number art, DESIGN-BLUEPRINT
            # SS1). Picks read the live catalogue; nothing is hard-coded.
            qb_names = {"playoffs": "The expectation, in one word - the fan conversation about a "
                                    "quarterback always ends here.",
                        "make-them-know-your-name": "The other side of the QB1 argument: the job is "
                                                    "earned, not announced.",
                        "no-fly-zone": "The defense's answer to whatever the offense is doing.",
                        "dawg-life": "The culture around the team, not any single player in it.",
                        "lets-go-cle-copy": "The chant - game day, any score, any quarterback.",
                        "go-browns": "Two words that have survived every roster in the stadium's "
                                     "lifetime."}
            qb_items = [next((x for x in items if x["slug"] == sl), None)
                        for sl in qb_names]
            qb_items = [i for i in qb_items if i is not None]
            qb_li = "".join(
                f'<li><a href="{esc(store_href(i))}"><strong>{esc(i["name"])}</strong></a> '
                f'- {esc(qb_names[i["slug"]])} (${i["price"]:.2f})</li>'
                for i in qb_items)
            qb1_sec = f"""<h2>Browns QB1 shirts: what fans are searching for</h2>
<p>"Browns QB1 shirt" spikes with every depth-chart story, and it is the fastest phrase in this
fanbase to go out of date - a shirt that names a quarterback ages with the room. The designs here
take the other road: the words fans say in the stands, set in type, with no name, face or number
on them. They mean the same thing in September and in January, whoever takes the snap.</p>
<ul>{qb_li}</ul>
<p>Buying for someone who follows the QB story week to week? A slogan tee is the version that is
still wearable after the story changes - and the <a href="/2026-season/">2026 season hub</a>
tracks what is changing on the roster right now.</p>"""
        if k == "michigan":
            # GSC demand: "dearborn michigan t-shirts / apparel / sweatshirts" is a
            # recurring geo cluster with no supporting content (2026-10-29 export).
            dearborn_sec = """<h2>Michigan shirts for Dearborn &amp; Southeast Michigan fans</h2>
<p>Fans around Dearborn look for gear a little differently - "dearborn michigan t-shirts",
"dearborn michigan apparel", "dearborn michigan sweatshirts" - and the honest answer here is
the same as everywhere else: nothing is warehoused locally. Every order is printed
after it is placed and ships to you, with the working estimate at 5-12 business days for US delivery.</p>
<p>Buying for a household rather than one fan? Measure a shirt each person already owns flat
across the chest and match the <a href="/size-guide/">size guide</a> per person - hoodies and
crewnecks run roomier than tees. The <a href="/guides/football-fan-gift-guide-2026/">gift
guide</a> covers budget picks, and <a href="/how-ordering-works/">how ordering works</a>
explains the print-and-ship model in full.</p>"""
            related_sec = ('<p>Looking for a specific slogan line? Read what the phrases mean '
                           'in the <a href="/guides/michigan-second-act-shirts/">Second Act '
                           'guide</a> and the <a href="/guides/michigan-vs-everybody-shirts/">'
                           'Michigan Vs Everybody guide</a>.</p>')
        path = f"/guides/{c['slug']}-buying-guide/"
        cb, cbs = crumbs([("Home", "/"), ("Guides", "/guides/"), (c["short"], None)], path)
        title = f"{c['short']} Fan Apparel Buying Guide {YEAR}"
        desc = (f"How to choose from {len(items)} {c['short']} fan designs: sizing, garment styles, "
                f"gift picks and price ranges from ${prices[0]:.2f}.")
        art = {"@context": "https://schema.org", "@type": "Article", "headline": title,
               "description": desc, "datePublished": TODAY, "dateModified": DATA_DATE,
               "author": {"@type": "Organization", "name": BRAND},
               "publisher": {"@type": "Organization", "name": BRAND},
               "mainEntityOfPage": DOMAIN + path, "image": DOMAIN + c["hero"]}
        body = f"""{cb}<section style="padding-top:6px"><div class="wrap prose">
<h1>{esc(title)}</h1>
<p class="muted">Updated {TODAY} &middot; {len(items)} designs reviewed &middot; from ${prices[0]:.2f}</p>
<img src="{c['hero']}" alt="{esc(c['name'])}" style="border-radius:14px;margin:18px 0" loading="lazy" width="1200" height="500">
<p>{esc(c['intro'].format(**c))}</p>{related_sec}
<h2>Start with the garment, not the graphic</h2>
<p>The single most common mistake is falling for a design and then picking the wrong garment. If you
will wear it into a stadium in December, buy the crewneck or hoodie. If it is a September opener or
a watch party indoors, the ring-spun cotton tee is the better call. Mugs and beanies are the safest
gifts because sizing cannot go wrong.</p>
<h2>Then get the size right</h2>
<p>Apparel size ranges vary by design across the catalogue ({SIZE_RANGE_TO} overall). Each product page
lists its exact sizes. Measure a shirt you already own flat across the chest and match the number - see
the full <a href="/size-guide/">size guide</a>. Between sizes? Go up, especially on fleece.</p>
{secs}
{qb1_sec}{dearborn_sec}<h2>Price range</h2>
<p>This collection runs from <strong>${prices[0]:.2f}</strong> to <strong>${prices[-1]:.2f}</strong>.
Tees sit at the low end, hoodies and all-over prints at the top. Everything is printed after you
order, so there is no clearance rack and no sold-out sizes.</p>
<h2>Buying as a gift</h2>
<p>Pick a design that is not tied to a single player - player-specific graphics age with the roster,
while city, mascot and slogan designs stay wearable for years. If you are unsure of size, a beanie
or mug removes the risk entirely.</p>
<h2>Shop the collection</h2>
<p><a class="btn" href="/{c['slug']}/">Browse all {len(items)} {esc(c['short'])} designs &rarr;</a></p>
</div></section>"""
        URLS.append((DOMAIN + path, "0.7", "monthly"))
        write(f"guides/{c['slug']}-buying-guide/index.html",
              head(f"{title} | {BRAND}", desc, path, c["hero"], [cbs, art], c["keywords"], col=k)
              + header(k) + body + footer(collection=k))




def page_season():
    path = "/2026-season/"
    cb, cbs = crumbs([("Home", "/"), ("2026 Season", None)], path)
    blocks = ""
    for k in ORDER:
        c, se = COLLECTIONS[k], SEASON[k]
        played = se["kickoff"][:10] < TODAY
        picks = [x for x in MODEL[k] if x.get("trend") == "hot"][:4] or MODEL[k][:4]
        note = ('<p class="muted">' + esc(se["legacy_note"]) + "</p>") if se["legacy_note"] else ""
        status_line = (f"<p><strong>{esc(se['headline'])}</strong> {esc(se['status'])}.</p>"
                       if not played else
                       f"<p><strong>Final.</strong> {esc(se.get('result') or (se['headline'] + ' ' + se['status']))}</p>")
        blocks += f"""<div class="panel reveal" style="margin-bottom:20px;border-top:3px solid var(--ca);{theme_vars(k)}">
 <h2 style="color:var(--ca-ink)">{esc(c['short'])} &middot; {esc(se['opener'].replace('&middot;','-'))}</h2>
 {status_line}
 {note}
 <p class="muted" style="font-size:.85rem">Searched this week: {", ".join(esc(x) for x in se['hot'])}</p>
{fti_block(k, 5)}
{moments_block(k, limit=4)}
{headline_block(k, 3)}
 <div class="grid" style="margin-top:14px">{''.join(card(i) for i in picks)}</div>
 <p style="margin-top:16px"><a class="link" href="/{c['slug']}/">All {len(MODEL[k])} {esc(c['short'])} designs &rarr;</a></p>
</div>"""
    desc = ("2026 football season hub: Week 1 dates, what changed on each roster, and the fan shirts "
            "trending right now for Cleveland, Green Bay, Dallas and Michigan supporters.")
    logo = {"@type": "ImageObject", "url": DOMAIN + "/img/hero-home.jpg?v=5"}
    schema = [cbs, {"@context": "https://schema.org", "@type": "Article",
                    "headline": "2026 Season Fan Apparel Hub",
                    "description": desc, "image": DOMAIN + "/img/hero-home.jpg?v=5",
                    "datePublished": TODAY, "dateModified": DATA_DATE,
                    "author": {"@type": "Organization", "name": f"{BRAND} Fan Desk",
                               "url": DOMAIN + path},
                    "publisher": {"@type": "Organization", "name": BRAND, "logo": logo},
                    "mainEntityOfPage": DOMAIN + path}]
    body = f"""{ticker()}<main id="main"><div class="light">{cb}
<section style="padding-top:6px"><div class="wrap">
 <h1>The 2026 Season <span class="accentword">Fan Shirt Hub</span></h1>
 <p class="muted" style="font-size:.85rem;margin-top:8px">By the {BRAND} Fan Desk &middot;
 updated {DATA_DATE}</p>
 <p class="muted" style="max-width:72ch">Updated {DATA_DATE}. {esc(season_recap_long())}
 Here is what changed on each roster this
 year, and which designs fans are buying because of it.
 See the <a class="link" href="/fan-trend-index/">Fan Trend Index</a> for the 0-100 score behind
 every Trending tag.</p>
 {fti_block(None, 8, heading="Fan Trend Index · all four fanbases", level=2)}
 <div style="margin-top:26px">{blocks}</div>
 <div class="prose" style="margin-top:34px">
  <h2>Why roster changes matter when you buy a fan shirt</h2>
  <p>Player-name graphics are the fastest-moving part of any fan wardrobe. A quarterback change can
  turn a best-seller into a closet piece overnight - which is exactly why we retire designs the
  moment a player or coach leaves the roster, and label the live ones <strong>Trending</strong>
  instead of quietly leaving them undated. If you want something that stays wearable for a decade,
  buy city, mascot or slogan artwork: Dawg Pound, Go Pack Go, Michigan vs Everybody and Dallas
  Texas designs never expire.</p>
  <h2>Order timing for Week 1</h2>
  <p>Everything is printed on demand, so allow a few business days for production plus shipping. To
  wear something for the opener, order roughly a week to ten days out. After that, aim for the
  following home game.</p>
  <p><a class="btn" href="/collections/">Shop all collections &rarr;</a></p>
 </div>
</div></section></div></main>"""
    URLS.append((DOMAIN + path, "0.9", "weekly"))
    write("2026-season/index.html",
          head(f"2026 Season Fan Shirt Hub | {BRAND}", desc, path, "/img/hero-home.jpg?v=5", schema,
               [x for k in ORDER for x in SEASON[k]["hot"]])
          + header() + body + footer())


def page_fti():
    """Public Fan Trend Index + live player moments — the news pipeline, scored."""
    path = "/fan-trend-index/"
    cb, cbs = crumbs([("Home", "/"), ("Fan Trend Index", None)], path)
    fti = TRENDS.get("fan_trend_index") or {}
    # fti_rows() applies the people.json retirement filter; reading TRENDS
    # directly here would re-publish retired names on the public page.
    rows = fti_rows(None)
    peak = fti.get("peak_mentions") or 0
    window = fti.get("window_days", 10)
    board = ""
    for i, r in enumerate(rows, 1):
        ckey = r.get("collection")
        c = COLLECTIONS.get(ckey, {})
        tv = theme_vars(ckey) if ckey in COLLECTIONS else ""
        picks = products_for_entity(ckey, r["name"], 2)
        if picks:
            shop = "".join(
                f'<a class="moment-shop" href="{esc(store_href(p))}">{esc(p["name"])} · ${p["price"]:.2f}</a>'
                for p in picks)
        elif r.get("gap"):
            shop = ('<span class="fti-gap">Trending, but no design in the locker yet. '
                    '<a href="/contact/">Request a custom</a></span>')
        else:
            shop = '<span class="muted">No matching design</span>'
        board += (
            f'<article class="fti-card reveal" style="{tv}">'
            f'<div class="fti-rank">#{i}</div>'
            f'<div class="fti-body">'
            f'<h3>{esc(pretty_name(r["name"]))}</h3>'
            f'<p class="muted">{esc(c.get("short") or ckey)} · {esc(r.get("status") or "")} · '
            f'{int(r["mentions"])} headline mentions</p>'
            f'<div class="fti-bar lg"><i style="width:{int(r["index"])}%"></i></div>'
            f'<div class="fti-scoreline"><b>{int(r["index"])}</b> <span>FTI</span></div>'
            f'<div class="fti-shop">{shop}</div>'
            f'</div></article>')
    gaps = [r for r in rows if r.get("gap")]
    gap_html = ""
    if gaps:
        items = "".join(
            f'<li><strong>{esc(pretty_name(g["name"]))}</strong> '
            f'({esc(COLLECTIONS.get(g.get("collection"), {}).get("short") or "")}) · '
            f'FTI {int(g["index"])}, {int(g["mentions"])} mentions</li>'
            for g in gaps)
        gap_html = (f'<div class="panel" style="margin:22px 0">'
                    f'<h2>Names trending that we do not have a design for yet</h2>'
                    f'<p class="muted">These names are all over the headlines right now and we '
                    f'do not have a matching design in the locker yet. Want one? '
                    f'<a class="link" href="/contact/">Request a custom design</a>.</p>'
                    f'<ul>{items}</ul></div>')
    moments_html = moments_block(None, limit=16)
    desc = (f"Fan Trend Index for Cleveland, Green Bay, Dallas and Michigan: a 0-100 score of "
            f"who the last {window} days of headlines are about, plus shoppable player moments.")
    license_url = DOMAIN + path + "#license"
    schema = [cbs, {
        "@context": "https://schema.org", "@type": "Dataset",
        "name": f"{BRAND} Fan Trend Index",
        "description": desc,
        "url": DOMAIN + path,
        "dateModified": DATA_DATE,
        "creator": {"@type": "Organization", "name": BRAND, "url": DOMAIN},
        "license": license_url,
        "variableMeasured": "Fan Trend Index (0-100 vs peak headline mentions)",
        "measurementTechnique": FTI_FORMULA,
    }, {
        "@context": "https://schema.org", "@type": "ItemList",
        "name": "Fan Trend Index leaderboard",
        "numberOfItems": len(rows),
        "itemListElement": [
            {"@type": "ListItem", "position": n + 1,
             "name": pretty_name(r["name"]),
             "description": f"FTI {int(r['index'])} · {int(r['mentions'])} mentions"}
            for n, r in enumerate(rows[:20])
        ],
    }]
    body = f"""{cb}<main id="main"><div class="light">
<section style="padding-top:6px"><div class="wrap">
 <span class="eyebrow"><span class="dot"></span> Live · {esc(DATA_DATE)} · {window}-day window</span>
 <h1>Fan <span class="accentword">Trend Index</span></h1>
 <p class="muted" style="max-width:72ch">Who the football headlines are actually about.
 Every day we read the public headlines for Cleveland, Green Bay, Dallas and Michigan, count how
 often each tracked player or coach is named, and turn that count into a 0-100 score against
 the hottest name in the window (peak this run: <strong>{peak} mentions</strong>). The same signal
 tags designs <strong>Trending</strong> - here it reads as a leaderboard, with the headlines
 (live player moments) attached.</p>
 <div class="stats" style="margin:26px 0 8px">
  <div class="stat"><b>{len(rows)}</b><span>Tracked names</span></div>
  <div class="stat"><b>{peak}</b><span>Peak mentions</span></div>
  <div class="stat"><b>{len(TRENDS.get("moments") or [])}</b><span>Player moments</span></div>
  <div class="stat"><b>{len(gaps)}</b><span>No design yet</span></div>
 </div>
 <h2 style="margin-top:28px">This window&rsquo;s leaderboard</h2>
 <div class="fti-grid" style="margin-top:10px">{board}</div>
 {gap_html}
 <div style="margin-top:28px">{moments_html}</div>
 <div class="prose" style="margin-top:34px">
  <h2>How to read this</h2>
  <p><strong>100</strong> is whoever the headlines named most in the window - not a claim they
  are the best player, the most searched, or the most bought. It is a share-of-voice score
  from the public headlines we read. Quiet names score 0. Names that clear the trending bar
  get a Trending tag.</p>
  <p>Linked stories belong to their publishers. {esc(BRAND)} is independent fan-made apparel,
  not affiliated with any team, league, university or player.</p>
  <h2 id="license">Dataset license</h2>
  <p>The summary Fan Trend Index scores on this page are published by {esc(BRAND)} and may be
  linked to or cited with attribution to this page. Bulk republication, resale, or use as a
  standalone data product requires written permission. Source headlines remain owned by their
  publishers.</p>
  <p><a class="link" href="/2026-season/">Back to the 2026 season hub →</a></p>
 </div>
</div></section></div></main>"""
    URLS.append((DOMAIN + path, "0.8", "daily"))
    write("fan-trend-index/index.html",
          head(f"Fan Trend Index | {BRAND}", desc, path, "/img/hero-home.jpg?v=5", schema,
               ["fan trend index", "nfl player trends 2026", "browns trending players",
                "packers trending players", "michigan football trends"])
          + header() + body + footer())


# ---------------------------------------------------------------- drops — live benefit engine
def page_drops():
    """Public /drops/ page - the customer-facing "Trending Now" storefront.

    Shows the live drops (headline-scored products) with a short, human
    description per design. The page body lives in src/drops_page.py.
    """
    try:
        from drops_page import page_drops_html
    except Exception as e:
        print(f"drops page generation failed: {e}")
        return
    path = "/drops/"
    cb, cbs = crumbs([("Home", "/"), ("Live Drops", None)], path)

    # Build lookup for full product data
    lookup = {it["slug"]: it for it in ALL}

    drops_body = page_drops_html(COLLECTIONS, ORDER, lookup)

    desc = (f"Trending fan drops - fan-made designs inspired by the football stories fans are "
            f"talking about now, for Cleveland, Green Bay, Dallas and Michigan.")

    # Load drops for schema. Same dead-link guard as drops_page.py: only drops
    # whose product page the build actually published may enter the ItemList —
    # schema URLs must never point at delisted pages that 404.
    try:
        drops_data = read_json("data", "live_drops.json")
        queued = drops_data.get("drops", [])
        drops_list = [d for d in queued if d.get("slug") in lookup][:12]
        # Make the silent loss LOUD. drops_page.py guards against dead links by
        # discarding drops with no published page, which is right for customers
        # but meant a third of the queue could vanish with no trace anywhere
        # (2026-09-18: 24 queued, 16 rendered). Now the build prints it and
        # records it where qa_deep.py and the refresh gate can see it.
        dropped = [d.get("slug") for d in queued if d.get("slug") not in lookup]
        if dropped:
            print(f"WARNING /drops/: {len(dropped)} of {len(queued)} queued drops have "
                  f"no published page and were discarded: {dropped}")
        eligible = [d.get("slug") for d in queued if d.get("slug") in lookup]
        with open(os.path.join(ROOT, "data", "drops-dropped.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({
                "generated": DATA_DATE,
                "queued": len(queued),
                # eligible = has a published product page; shown = the first 12
                # of those the page renders; dropped = queued with no page.
                # queued == eligible + dropped always holds.
                "eligible": len(eligible),
                "shown": len(drops_list),
                "dropped": dropped,
            }, fh, indent=1)
            fh.write("\n")
    except Exception:
        drops_list = []

    schema = [
        cbs,
        {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": "Today's Trending Fan Drops",
            "description": desc,
            "url": DOMAIN + path,
            "dateModified": TODAY,
            "isPartOf": {"@type": "WebSite", "name": BRAND, "url": DOMAIN},
            "mainEntity": {
                "@type": "ItemList",
                "numberOfItems": len(drops_list),
                "itemListElement": [
                    {"@type": "ListItem", "position": n+1, "url": DOMAIN + f"/shop/{d['slug']}/", "name": d["name"]}
                    for n, d in enumerate(drops_list)
                ],
            },
        },
    ]

    body = f"""{ticker()}<div class="light">{cb}{drops_body}</div>"""

    URLS.append((DOMAIN + path, "0.95", "daily"))
    write("drops/index.html",
          head(f"Today's Trending Fan Drops - Live | {BRAND}", desc, path,
               "/img/hero-home.jpg?v=5", schema,
               ["trending fan shirts", "live drops", "shedeur sanders shirt",
                "browns roster shirt", "michigan miracle shirt", "packers trending",
                "dallas trending shirt", "today's drops", "fan gear trending"])
          + header() + body + footer())


# ---------------------------------------------------------------- extras
def page_404():
    body = """<main id="main"><section><div class="wrap center" style="padding:70px 0">
<h1>Fourth &amp; Long</h1><p class="muted">That page does not exist. Try a collection instead.</p>
<div class="btnrow" style="justify-content:center">
<a class="btn" href="/collections/">All Collections</a>
<a class="btn ghost" href="/">Home</a></div></div></section></main>"""
    write("404.html", head("Page not found | " + BRAND, "The page you requested could not be found. Browse fan-made football apparel across Cleveland, Green Bay, Dallas and Michigan collections at Gridiron Locker.", "/404.html", noindex=True)
          + header() + body + footer())


def retired_slugs():
    """Every /shop/<slug>/ URL that used to exist and no longer has a product.

    Three sources, all in data/ so a re-crawl cannot lose them:
      * data/delisted.json - designs retired because the player or coach left.
      * data/fulfillment.json "hold" - Cleveland designs withheld when the
        collection moved to Mayzing, because they have no Mayzing equivalent
        yet. They were live on Viralstyle, so their URLs are indexed and
        externally linked.
      * data/published.json - the manifest of every product URL any build has
        ever served. The two sources above are curated by hand, and the
        2026-09-12 Mayzing migrations showed what happens when a drop misses
        them: the page vanished with no stub and the URL 404ed for weeks
        (GSC "Not found (404)", 2026-09-20). The manifest closes that hole -
        whatever the curated lists miss, the URL history catches.
    Anything that has since come back into the catalogue is excluded, so
    relaunching a design automatically stops redirecting its own URL.
    """
    out = OrderedDict()
    for slug, meta in DELISTED.items():
        out[slug] = meta.get("collection") or "cleveland-browns"
    for slug in FUL_HOLD:
        out.setdefault(slug, _FUL.get("collection") or "cleveland-browns")
    for slug, ckey in PUBLISHED.items():
        out.setdefault(slug, ckey)
    live = {it["slug"] for it in ALL}
    return OrderedDict((s, c) for s, c in out.items()
                       if s not in live and c in COLLECTIONS)


def redirect_target(slug, ckey):
    """Closest ACTIVE destination for a retired product URL.

    A retired design is not re-listed under a new slug, so the honest target
    is the collection it belonged to - the closest relevant active page, and
    never a blanket bounce to the homepage. If a live product later carries
    the same design name, that product becomes the target instead.
    """
    f = FACTS.get(slug)
    if f:
        want = re.sub(r"[^a-z0-9]+", "", f.get("name", "").lower())
        if want:
            for it in ALL:
                if it["col"] == ckey and \
                        re.sub(r"[^a-z0-9]+", "", it["name"].lower()) == want:
                    return it["url"], it["name"]
    return f"/{COLLECTIONS[ckey]['slug']}/", COLLECTIONS[ckey]["name"]


def page_redirects():
    """Publish a redirect stub at every retired product URL and moved page.

    Covers retired /shop/<slug>/ URLs (delisted designs, fulfillment holds,
    the published-URL manifest), the /shop/<slug>/<style>/ garment-variant
    tombstones from the reverted 2026-09-05 scheme
    (data/retired-variants.json) and any creator locker that has moved
    (``page_slug_moved_from`` in data/creators.json).

    GitHub Pages has no server-side 301, so a retired /shop/<slug>/ URL used
    to fall through to 404.html - a dead end for an indexed, externally
    linked page. Each stub is a real file that sends the visitor straight to
    the closest active page and tells crawlers the same thing two ways: an
    instant meta refresh (Googlebot treats a 0-second refresh as a permanent
    redirect) and a visible link fallback for anyone with refresh disabled.
    Stubs are noindex so they never compete with the page they point at, and
    they stay crawlable so Google can follow the redirect. A companion
    _redirects file gives a true 301 on any host that reads it (Netlify,
    Cloudflare Pages), per the deploy options in README.md.

    A stub carries NO <link rel="canonical">. A retired product page and the
    collection it forwards to are not duplicates, so a canonical pointing from
    one to the other is a misuse of the tag; worse, pairing that cross-page
    canonical with noindex feeds Google two contradictory signals on the same
    URL. Google resolves the conflict by honouring the canonical over the
    noindex, which parks the stub under Search Console's "Alternate page with
    proper canonical tag" - and that status refused to clear no matter how many
    times the fix was validated (some pages flip to "Excluded by noindex",
    some stay "alternate", none ever settle). Google's own guidance is to never
    combine noindex with rel=canonical and to use a redirect - not a canonical -
    for a page that has genuinely moved. The stub now sends exactly one signal:
    a redirect. og:url self-references so no crawler treats the stub as an
    alternate of another URL either.
    """
    retired = retired_slugs()
    lines = []
    for slug, ckey in retired.items():
        target, tname = redirect_target(slug, ckey)
        turl = abs_url(target)
        name = esc(FACTS[slug]["name"]) if slug in FACTS else esc(slug)
        disp = _stub_display_name(name)
        generic = f"{esc(COLLECTIONS[ckey]['short'])} design moved | {esc(BRAND)}"
        # Keep the tab title inside a SERP-safe length even for the longest
        # design names; the page body carries the full explanation. A crawled
        # name that is not clean prose is not echoed at all.
        stub_title = f"{disp} - Moved | {esc(BRAND)}" if disp else generic
        if len(html.unescape(stub_title)) > 60:
            stub_title = generic
        meta_who = f"{disp} is" if disp else "This design is"
        body_who = f"<strong>{disp}</strong> is" if disp else "This design is"
        path = f"/shop/{slug}/"
        doc = f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{stub_title}</title>
<meta name="description" content="{meta_who} no longer listed on its own page. Browse the current {esc(COLLECTIONS[ckey]['name'])} at {esc(BRAND)}.">
<meta name="robots" content="noindex,follow">
<meta http-equiv="refresh" content="0;url={turl}">
<meta property="og:type" content="website">
<meta property="og:title" content="{stub_title}">
<meta property="og:description" content="{meta_who} no longer listed on its own page. Browse the current {esc(COLLECTIONS[ckey]['name'])}.">
<meta property="og:image" content="{abs_url(COLLECTIONS[ckey]['hero'])}">
<meta property="og:url" content="{abs_url(path)}">
<meta property="og:site_name" content="{esc(BRAND)}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{stub_title}">
<meta name="twitter:image" content="{abs_url(COLLECTIONS[ckey]['hero'])}">
<link rel="icon" href="/img/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/assets/style.css?v={STYLE_VERSION}">
<script>location.replace({json.dumps(turl)});</script>
</head><body>
<main data-gl-redirect="{target}"><section><div class="wrap center" style="padding:70px 0">
<h1>This design moved</h1>
<p class="muted" style="max-width:60ch;margin:0 auto 22px">{body_who} no longer
sold on its own page. Taking you to the {esc(COLLECTIONS[ckey]['name'])}  -  the current
{esc(COLLECTIONS[ckey]['short'])} designs.</p>
<div class="btnrow" style="justify-content:center">
<a class="btn" href="{target}">Go to {esc(COLLECTIONS[ckey]['short'])} designs</a>
<a class="btn ghost" href="/collections/">All collections</a></div>
<p class="muted small" style="margin-top:26px">Not redirected automatically?
<a href="{target}">Continue to {esc(tname)}</a>.</p>
</div></section></main>
</body></html>"""
        write(f"shop/{slug}/index.html", doc)
        lines.append(f"/shop/{slug}/ {target} 301!")

    # ---- garment-variant tombstones -------------------------------------
    # /shop/<slug>/<style>/ URLs from the reverted variant scheme. A variant
    # of a LIVE design forwards to that design's page: since the revert, all
    # garment styles are chosen on the design page, so that is where the
    # shopper's intent now lives. A variant of a RETIRED design skips the
    # chain (stub -> stub -> collection) and goes straight to the same target
    # the design's own stub uses. Same shape as a design stub: noindex,follow,
    # instant meta refresh, NO canonical, self-referencing og:url. The
    # Pinterest claim tag ships on these because the domain-claim test only
    # exempts the slug-level stubs in retired_slugs().
    live_slugs = {it["slug"] for it in ALL}
    for vpath, ckey in RETIRED_VARIANTS.items():
        slug, style = vpath.split("/", 1)
        if slug in live_slugs:
            vname = (FACTS.get(slug) or {}).get("name") or "the design"
            target, tname = f"/shop/{slug}/", vname
            lead = (f"The {esc(style)} version of <strong>{esc(vname)}</strong> no longer has "
                    f"its own page. Every garment style is chosen on the design page.")
        else:
            target, tname = redirect_target(slug, ckey)
            lead = (f"The {esc(style)} version of this design no longer has its own page. "
                    f"Taking you to the {esc(COLLECTIONS[ckey]['name'])} designs.")
        vurl = abs_url(target)
        vtitle = f"{esc(style.capitalize())} version moved | {esc(BRAND)}"
        vmeta = (f"The {esc(style)} version of this design no longer has its own page. "
                 f"Browse the current {esc(COLLECTIONS[ckey]['name'])} at {esc(BRAND)}.")
        vdoc = f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{vtitle}</title>
<meta name="description" content="{vmeta}">
<meta name="robots" content="noindex,follow">
<meta http-equiv="refresh" content="0;url={vurl}">
<meta name="p:domain_verify" content="{esc(PINTEREST_VERIFY)}">
<meta property="og:type" content="website">
<meta property="og:title" content="{vtitle}">
<meta property="og:description" content="{vmeta}">
<meta property="og:image" content="{abs_url(COLLECTIONS[ckey]['hero'])}">
<meta property="og:url" content="{abs_url('/shop/' + vpath + '/')}">
<meta property="og:site_name" content="{esc(BRAND)}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{vtitle}">
<meta name="twitter:image" content="{abs_url(COLLECTIONS[ckey]['hero'])}">
<link rel="icon" href="/img/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/assets/style.css?v={STYLE_VERSION}">
<script>location.replace({json.dumps(vurl)});</script>
</head><body>
<main data-gl-redirect="{target}"><section><div class="wrap center" style="padding:70px 0">
<h1>This style moved</h1>
<p class="muted" style="max-width:60ch;margin:0 auto 22px">{lead}</p>
<div class="btnrow" style="justify-content:center">
<a class="btn" href="{target}">Go to {esc(tname)}</a>
<a class="btn ghost" href="/collections/">All collections</a></div>
<p class="muted small" style="margin-top:26px">Not redirected automatically?
<a href="{target}">Continue to {esc(tname)}</a>.</p>
</div></section></main>
</body></html>"""
        write(f"shop/{vpath}/index.html", vdoc)
        lines.append(f"/shop/{vpath}/ {target} 301!")

    # ---- moved creator pages ----------------------------------------------
    # A creator locker can move to a shorter address (Crystal Marie's page went
    # from /browns/crystal-marie/ to /crystal/). The old URL is the one already
    # printed on stickers, bios and shared links, and GitHub Pages has no 301,
    # so it keeps a stub with the same single redirect signal as a retired
    # product: meta refresh, noindex,follow, no canonical, self-referencing
    # og:url. The move is declared in data/creators.json
    # (``page_slug_moved_from``), so the next move needs no code change.
    for cre in CREATORS.values():
        old_slug = str(cre.get("page_slug_moved_from") or "").strip("/")
        if not old_slug:
            continue
        target = f"/{cre['page_slug']}/"
        turl = abs_url(target)
        pname = esc(cre["page_name"])
        moved_title = f"{pname} moved | {esc(BRAND)}"
        moved_desc = (f"{pname} now lives at {DOMAIN}{target} - the same locker, "
                      f"a shorter address.")
        moved_doc = f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{moved_title}</title>
<meta name="description" content="{esc(moved_desc)}">
<meta name="robots" content="noindex,follow">
<meta http-equiv="refresh" content="0;url={turl}">
<meta name="p:domain_verify" content="{esc(PINTEREST_VERIFY)}">
<meta property="og:type" content="website">
<meta property="og:title" content="{moved_title}">
<meta property="og:description" content="{esc(moved_desc)}">
<meta property="og:image" content="{abs_url(cre['hero'])}">
<meta property="og:url" content="{abs_url('/' + old_slug + '/')}">
<meta property="og:site_name" content="{esc(BRAND)}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{moved_title}">
<meta name="twitter:image" content="{abs_url(cre['hero'])}">
<link rel="icon" href="/img/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/assets/style.css?v={STYLE_VERSION}">
<script>location.replace({json.dumps(turl)});</script>
</head><body>
<main data-gl-redirect="{target}"><section><div class="wrap center" style="padding:70px 0">
<h1>This page moved</h1>
<p class="muted" style="max-width:60ch;margin:0 auto 22px">{pname} now lives at
<strong>{target}</strong> - the same locker, a shorter address. Taking you there now.</p>
<div class="btnrow" style="justify-content:center">
<a class="btn" href="{target}">Go to {pname}</a>
<a class="btn ghost" href="/collections/">All collections</a></div>
<p class="muted small" style="margin-top:26px">Not redirected automatically?
<a href="{target}">Continue to {pname}</a>.</p>
</div></section></main>
</body></html>"""
        write(f"{old_slug}/index.html", moved_doc)
        lines.append(f"/{old_slug}/ {target} 301!")

    # Netlify / Cloudflare Pages read this and answer with a real 301, which
    # is strictly better than a client-side redirect; GitHub Pages ignores it.
    # The '!' force flag is required: without it both hosts skip the rule
    # whenever a file exists at the source path - and the noindex stub
    # built at that very path would shadow every rule in this file.
    write("_redirects", "# Retired / migrated URLs -> the current page.\n"
                        "# Covers delisted designs, the fulfillment hold list, the\n"
                        "# garment-variant tombstones from the reverted 2026-09-05 scheme\n"
                        "# and the creator lockers that have moved address.\n"
                        "# Honoured as a true 301 by Netlify and Cloudflare Pages;\n"
                        "# GitHub Pages ignores this file and serves the noindex\n"
                        "# redirect stubs built at the same paths instead.\n"
          + "\n".join(lines) + "\n"
          + "\n# Canonical cleanup: /path/index.html -> /path/. The 3-month GSC\n"
            "# export (2026-11-08) showed Google indexing directory/index.html\n"
            "# variants as separate URLs - the Michigan hub alone split 293\n"
            "# impressions onto its variant, and retired designs kept showing\n"
            "# on page 1 through theirs. These rules consolidate every variant\n"
            "# onto the canonical URL; force (!) is required because a file\n"
            "# exists at each source path.\n"
            "/index.html / 301!\n"
            "/:a/index.html /:a/ 301!\n"
            "/:a/:b/index.html /:a/:b/ 301!\n"
            "/:a/:b/:c/index.html /:a/:b/:c/ 301!\n")
    return len(lines)


def _stub_display_name(name):
    """A retired design's name, or "" when the crawled name is not clean prose.

    Redirect stubs echo the old product name in the title, the meta description
    and the visible sentence. Those names come from partner campaign crawls, so
    some are mangled English ("It S Not A Team Logo Browns It S A Family Crest
    EST 1946 Shirt"). Echoing one reads as broken English on a page we still
    serve, so fall back to "This design" instead (2026-09-18 audit)."""
    n = html.unescape(name)
    if (len(n) > 48
            or re.search(r"\b\w S \w", n)
            or re.search(r"\bEST \d{4}\b", n)
            or re.search(r"\b(Its|Dont|Wont|Cant|Thats|Lets|Isnt|Wasnt)\b", n)):
        return ""
    return name


def sitemap_lastmod(url):
    """Return the meaningful, deterministic last modification date for a URL.

    A URL is never stamped with the build clock. Product URLs use their source
    record/manifest date; dynamic hubs use the date of the data file they
    visibly render; pages without a trustworthy page-level date use the stable
    fallback documented in data/content_dates.json. In particular, a product
    date does not fan out to every hub, so changing one product's metadata only
    changes that product's sitemap entry.
    """
    path = url[len(DOMAIN):] if url.startswith(DOMAIN) else url
    if not path.startswith("/"):
        path = "/" + path
    path = "/" + path.lstrip("/")

    product_date = PRODUCT_LASTMODS.get(path)
    if product_date:
        return product_date

    explicit = valid_content_date((SITEMAP_DATES.get("pages") or {}).get(path))
    if explicit:
        return explicit

    # These pages visibly include the corresponding generated data.  Using the
    # source file's generated date is accurate and still deterministic because
    # the refresh pipeline writes that date before build.py runs.
    if path in ("/", "/2026-season/", "/fan-trend-index/"):
        return record_content_date(TRENDS) or SITEMAP_DATE_FALLBACK
    if path == "/drops/":
        try:
            drops = read_json("data", "live_drops.json")
        except Exception:
            drops = {}
        return record_content_date(drops) or SITEMAP_DATE_FALLBACK
    if path == "/michigan/joe/":
        return CREATOR_SOURCE_DATE

    for ckey in ORDER:
        if path == f"/{COLLECTIONS[ckey]['slug']}/":
            return collection_content_date(ckey)

    # Search, guides and evergreen/static pages have no reliable source-data
    # modification field today.  Their stable baseline is preferable to a
    # false "changed today" signal; a verified page date can be added to the
    # manifest without changing URL architecture.
    return SITEMAP_DATE_FALLBACK


def lockup_svg(c):
    """An ORIGINAL type-only crest for a collection, drawn from scratch.

    Replaces the downloaded official team marks (browns-logo1.webp etc.) that
    /collections/ used as icons until 2026-09-18. DESIGN-BLUEPRINT.md §2 lists
    "team logos, wordmarks, helmet marks" under *Never print this* and points at
    "original geometry + colour" instead - which is exactly this: an eight-sided
    badge of our own geometry, the city name, a short geographic abbreviation
    and the founding year (all unprotectable facts), set in the collection's own
    palette. No helmet, no oval, no star, no block letterform copied from any
    club.
    """
    a, a2 = c["accent"], c["accent2"]
    tint, ink = c.get("accent_tint", "#ffffff"), c.get("accent_ink", a)
    abbr = c.get("abbr", c["short"][:4].upper())
    city = c["city"].split(",")[0].upper()
    est = c.get("est", "")
    big = 92 if len(abbr) <= 3 else 74
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" role="img">
<defs><clipPath id="oct"><path d="M74 8h108l66 66v108l-66 66H74L8 182V74z"/></clipPath></defs>
<path d="M74 8h108l66 66v108l-66 66H74L8 182V74z" fill="{a2}"/>
<g clip-path="url(#oct)">
<rect x="0" y="150" width="256" height="34" fill="{a}" opacity="0.9"/>
<rect x="0" y="188" width="256" height="6" fill="{tint}" opacity="0.55"/>
<circle cx="128" cy="66" r="30" fill="none" stroke="{a}" stroke-width="6"/>
<path d="M128 44v44M106 66h44" stroke="{tint}" stroke-width="6" stroke-linecap="round"/>
</g>
<path d="M74 8h108l66 66v108l-66 66H74L8 182V74z" fill="none" stroke="{a}" stroke-width="8"/>
<text x="128" y="132" text-anchor="middle" font-family="Arial, Helvetica, sans-serif" font-size="{big}" font-weight="800" letter-spacing="2" fill="{tint}">{abbr}</text>
<text x="128" y="176" text-anchor="middle" font-family="Arial, Helvetica, sans-serif" font-size="21" font-weight="700" letter-spacing="4" fill="#111418">{city}</text>
<text x="128" y="222" text-anchor="middle" font-family="Arial, Helvetica, sans-serif" font-size="15" font-weight="600" letter-spacing="3" fill="{tint}" opacity="0.85">FAN MADE &#183; EST {est}</text>
</svg>"""


# ---------------------------------------------------------------- Pinterest
# Pinterest Catalogs "data source": one CSV Pinterest fetches daily over
# HTTPS from a direct-download link. Field names, value vocabularies and
# formats follow the retail catalogue spec (help.pinterest.com, "Get started
# with retail catalogs") exactly - a wrong header or an unknown availability
# value fails the WHOLE ingestion, not one row.
#
# Why this is written straight into site/ by the build and not published from
# marketing/: sync_marketing() deliberately withholds every .csv (PUBLISH_EXT),
# which is what made /marketing/pinterest_feed.csv 404 when Pinterest tried
# to fetch it. That file was also built from the stale crawl (viralstyle.com
# links, 60 rows, dead slugs - see qa_deep H3). This feed is derived from the
# same ALL/MODEL that renders the product pages, so it can never list a design
# without a live page and it regenerates on every daily rebuild.
PINTEREST_FEED_PATH = "feeds/pinterest.csv"
PINTEREST_FEED_COLUMNS = [
    # required by Pinterest
    "id", "title", "description", "link", "image_link", "price", "availability",
    # optional, recommended
    "additional_image_link", "condition", "brand", "google_product_category",
    "product_type", "gender", "age_group", "custom_label_0", "custom_label_1",
]
# Google Product Taxonomy paths (Pinterest accepts the text path or the id).
# Keyed by the catalogue's garment vocabulary; anything new falls back to the
# generic Clothing node rather than to a wrong leaf.
_PIN_GPC = {
    "T-Shirt": "Apparel & Accessories > Clothing > Shirts & Tops",
    "Hoodie": "Apparel & Accessories > Clothing > Shirts & Tops",
    "Beanie": "Apparel & Accessories > Clothing Accessories > Hats & Caps > Beanies",
    "Mug": "Home & Garden > Kitchen & Dining > Tableware > Drinkware > Mugs",
    "Phone Case": "Electronics > Communications > Telephony > Mobile Phone Accessories > Mobile Phone Cases",
}
_PIN_GPC_DEFAULT = "Apparel & Accessories > Clothing"


def pinterest_image_url(path):
    """Absolute, Pinterest-safe image URL.

    Pinterest cannot process an image_link that contains a comma ("encode or
    remove commas" in the spec) - and every Mayzing mockup URL is a
    comma-separated parameter list (id:..,sig:..,c:..). Percent-encoding the
    commas keeps the URL pointing at the same object (RFC 3986 path
    semantics) while giving Pinterest a value it will ingest. Local Viralstyle
    mockups (/img/p/...) are simply made absolute on the storefront domain.
    """
    u = abs_url(path)
    return u.replace(",", "%2C") if u else u


def pinterest_feed_rows(items=None):
    """One catalogue row per live design, in PINTEREST_FEED_COLUMNS order.

    Pure: reads the model, touches no files. tests/test_pinterest.py calls it
    directly so the feed contract is checked without a rebuild.
    """
    rows = []
    for it in (items if items is not None else ALL):
        c = COLLECTIONS[it["col"]]
        garment = it["garment"]
        # Same duplicate-name qualification the product page's <title> uses,
        # so the feed title matches the landing page (Pinterest checks that).
        name = it["name"]
        if name in _DUP_NAMES and it.get("colour"):
            name = f"{name} - {it['colour']}"
        title = f"{name} - Fan-Made {c['short']} {garment}"
        desc = _l.meta_description(it["slug"], name, c, garment,
                                   f"{it['price']:.2f}", it.get("styles") or [],
                                   it.get("colours") or 0, it.get("sizes_avail") or [],
                                   art=it.get("art", ""))
        desc = html.unescape(re.sub(r"<[^>]+>", " ", desc))
        desc = re.sub(r"\s+", " ", desc).strip()
        front = pinterest_image_url(it["front"])
        back = pinterest_image_url(it.get("back") or "")
        extra = back if back and back != front else ""
        rows.append({
            "id": it["slug"],
            "title": title[:500],
            "description": desc[:10000],
            "link": DOMAIN + it["url"],
            "image_link": front,
            "price": f"{it['price']:.2f} {CFG.get('currency', 'USD')}",
            "availability": "in stock",          # printed on demand, never sells out
            "additional_image_link": extra,
            "condition": "new",
            "brand": BRAND,
            "google_product_category": _PIN_GPC.get(garment, _PIN_GPC_DEFAULT),
            "product_type": f"Fan Apparel > {c['short']} > {garment}",
            "gender": "" if garment in ("Mug", "Phone Case") else "unisex",
            "age_group": "" if garment in ("Mug", "Phone Case") else "adult",
            "custom_label_0": it["partner"],       # Mayzing / Viralstyle
            "custom_label_1": it["col"],           # collection key
        })
    return rows


def pinterest_feed_csv(rows=None):
    """Render the feed as UTF-8 CSV text (every value quoted, \\n line ends)."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=PINTEREST_FEED_COLUMNS,
                       quoting=csv.QUOTE_ALL, lineterminator="\n")
    w.writeheader()
    for r in (rows if rows is not None else pinterest_feed_rows()):
        w.writerow(r)
    return buf.getvalue()


# ------------------------------------------------------- Google Merchant
# Google Merchant Center "scheduled fetch" data source: one RSS 2.0 XML file
# (the Google Shopping product-data spec, support.google.com/merchants/answer/
# 7052112) that Merchant Center downloads daily from
#   https://gridironlocker.store/feeds/google-merchant.xml
# The attribute vocabulary is the same one pinterest_feed_rows() already
# emits - Pinterest's retail-catalogue spec is a copy of Google's - so the
# rows are derived from that function and stay in lockstep with it: one item
# per live design in ALL, never a retired slug, never a held design.
#
# Two Google-specific additions:
#   identifier_exists=no - print-on-demand fan apparel has no GTIN/MPN and no
#       manufacturer brand; without this flag Google disapproves every item
#       for "missing GTIN". ("no" is the spec's value, not "false".)
#   shipping            - partner-scoped, same rule as the page schema above:
#       Viralstyle publishes a $4.95 US standard rate, so its items carry it;
#       Mayzing publishes no rate, so its items carry none and rely on the
#       Merchant Center account-level shipping setting.
GOOGLE_FEED_PATH = "feeds/google-merchant.xml"
_GOOGLE_ID_MAX = 50


def google_item_id(slug):
    if len(slug) <= _GOOGLE_ID_MAX:
        return slug
    digest = hashlib.sha1(slug.encode("utf-8")).hexdigest()[:8]
    return f"{slug[:_GOOGLE_ID_MAX - 9]}-{digest}"


def google_feed_items(rows=None):
    """Google Shopping item dicts, one per live design.

    Pure: derives from pinterest_feed_rows(), touches no files.
    tests/test_google_merchant.py calls it directly.
    """
    items = []
    for r in (rows if rows is not None else pinterest_feed_rows()):
        g = dict(r)
        g["id"] = google_item_id(r["id"])
        # item_group_id keeps the stable pre-hash design slug: Google groups
        # variants by it and the 50-char-truncated id could one day collide
        # while the slug itself never changes.
        g["item_group_id"] = r["id"]
        g["identifier_exists"] = "no"
        # custom_label_0 is the fulfilment partner (see pinterest_feed_rows).
        if g.get("custom_label_0") == "Viralstyle":
            g["shipping"] = {"country": "US", "service": "Standard",
                             "price": "4.95 USD"}
        items.append(g)
    return items


# Attribute order in each <item>. Everything is namespaced g: except <link>,
# which the RSS flavour of the spec keeps un-namespaced.
_GOOGLE_FEED_FIELDS = [
    "id", "item_group_id", "title", "description", "link", "image_link",
    "additional_image_link",
    "price", "availability", "condition", "brand", "google_product_category",
    "product_type", "gender", "age_group", "identifier_exists",
    "custom_label_0", "custom_label_1",
]


def google_feed_xml(items=None):
    """Render the feed as UTF-8 RSS 2.0 XML text."""
    esc = lambda s: html.escape(str(s), quote=False)  # noqa: E731
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<rss version="2.0" xmlns:g="http://base.google.com/ns/1.0">',
           "<channel>",
           f"<title>{esc(BRAND)}</title>",
           f"<link>{esc(DOMAIN + '/')}</link>",
           f"<description>{esc(CFG.get('tagline', ''))}</description>"]
    for it in (items if items is not None else google_feed_items()):
        out.append("<item>")
        for f in _GOOGLE_FEED_FIELDS:
            v = it.get(f, "")
            if not v:
                continue
            tag = "link" if f == "link" else f"g:{f}"
            out.append(f"<{tag}>{esc(v)}</{tag}>")
        ship = it.get("shipping")
        if ship:
            out.append("<g:shipping>"
                       f"<g:country>{esc(ship['country'])}</g:country>"
                       f"<g:service>{esc(ship['service'])}</g:service>"
                       f"<g:price>{esc(ship['price'])}</g:price>"
                       "</g:shipping>")
        out.append("</item>")
    out += ["</channel>", "</rss>", ""]
    return "\n".join(out)


def assets():
    # Pinterest Catalogs data source - see pinterest_feed_rows(). Written
    # here, with the other machine-readable outputs (search index, feed.xml,
    # llms.txt), so it exists after every build and every daily refresh.
    pin_rows = pinterest_feed_rows()
    write(PINTEREST_FEED_PATH, pinterest_feed_csv(pin_rows))
    print(f"pinterest feed: {len(pin_rows)} products -> /{PINTEREST_FEED_PATH}")

    # Google Merchant Center scheduled-fetch feed - see google_feed_items().
    # Derived from the same rows, so the two catalogues can never disagree.
    g_items = google_feed_items(pin_rows)
    write(GOOGLE_FEED_PATH, google_feed_xml(g_items))
    print(f"google merchant feed: {len(g_items)} products -> /{GOOGLE_FEED_PATH}")

    # The stylesheet is a SOURCE file (src/style.css) copied out on every
    # build. It used to live in site/assets/ and be hand-edited, which meant
    # the only copy of the design lived in the generated directory the refresh
    # workflow rewrites. Emitting it here keeps site/ fully disposable.
    with open(os.path.join(ROOT, "src/style.css"), encoding="utf-8") as fh:
        write("assets/style.css", fh.read())

    # Search index for the sitewide header autocomplete and the /search/
    # catalogue. One compact row per live design, built from the same MODEL
    # that feeds the grids, so re-crawls and delistings propagate on every
    # build. Image paths are root-absolute; the client prefixes the page's
    # data-root (GitHub Pages project URLs included).
    srows = []
    for it in ALL:
        c = COLLECTIONS[it["col"]]
        blob = " ".join([it["name"], it["art"], " ".join(it["kw"] or []),
                         c["name"], c["short"], c["city"], it["garment"], it["theme"]])
        srows.append({"n": it["name"], "u": it["url"], "i": it["front"],
                      "s": store_href(it),
                      "b": it.get("buy") or it.get("source_url") or "",
                      "t": it["col"], "ts": c["short"], "g": it["garment"],
                      "p": it["price"], "h": 1 if it.get("trend") == "hot" else 0,
                      "k": blob.lower()})
    write("assets/search-index.json", json.dumps(srows, separators=(",", ":")))

    # Google Search Console HTML verification must be emitted by every build.
    # Keep this alongside the generated assets so a rebuild cannot remove it.
    write("googleae06215486ed6c17.html", "google-site-verification: googleae06215486ed6c17.html")
    # Search-engine verification files belong at the web root ONLY. An older
    # build stranded a copy inside /2026-season/, where it was publicly served
    # with no title, no meta and no sitemap entry. Prune any stray copy so it
    # cannot come back: the root files above are the sanctioned ones.
    _VERIFY = ("googleae06215486ed6c17.html", "google7e05d1ab221dce85.html",
               "a7f3c19b84e2456d90b7c15e3f8a2d64.txt", "BingSiteAuth.xml")
    for dp, _dn, fn in os.walk(SITE):
        for f in fn:
            if f in _VERIFY and os.path.dirname(os.path.join(dp, f)) != SITE:
                os.remove(os.path.join(dp, f))
                print(f"pruned stray verification file: {os.path.relpath(os.path.join(dp, f), SITE)}")
    # Shopping crawlers (Merchant Center, free listings) must not read
    # retired product URLs - each retired /shop/ path answers with a redirect
    # stub and no price, and every time Google's Shopping crawler re-reads one
    # it strips the price off the legacy Merchant Center item ("Missing
    # product price" ghost items: 21 on 2026-11-05, 24 on 2026-11-08, all
    # retired design slugs). The list is generated from the retired catalogue
    # on every build so a new retirement is fenced automatically. Two lines
    # per path: "/shop/<slug>/" blocks the trailing-slash URL and everything
    # under it; the "$" line blocks the bare form GitHub Pages redirects
    # from - with no prefix bleed onto live slugs that share a stem (a
    # retired /shop/x/ must never fence a live /shop/x2/).
    _retired = retired_slugs()
    _shop_paths = [f"/shop/{s}/" for s in sorted(_retired)]
    _shop_paths += [f"/shop/{v}/" for v in sorted(RETIRED_VARIANTS)
                    if v.split("/", 1)[0] not in _retired]
    shopping_block = "\n".join(
        ln for p in _shop_paths
        for ln in (f"Disallow: {p}", f"Disallow: {p[:-1]}$"))
    write("robots.txt", f"""# {BRAND} - independent fan apparel storefront
# Everything here is meant to be crawled and indexed.

User-agent: *
# marketing/ and ops/ are the owner's internal planning + control rooms -
# they are noindex, never in the sitemap and never linked from public nav.
Disallow: /marketing/
Disallow: /ops/
# Internal search: the ?q=/?st=/?g=/?t= parameter space is unbounded and the
# GSC crawl report (2026-11-09) showed Googlebot burning budget on it - and
# even fetching the schema SearchAction template literally
# (/collections/?q=search_term_string, the literal template). Nothing here needs crawling: every
# design is reachable from the collections, team hubs and the sitemap. The
# /search/ page itself carries noindex,follow for engines that reach it
# through links; this block is the crawl-budget half of the same decision.
Disallow: /search/
Disallow: /collections/?q=
Disallow: /collections?q=
Allow: /

# Product imagery is a ranking asset - let image crawlers in
User-agent: Googlebot-Image
Allow: /img/

User-agent: Bingbot
Allow: /

# AI answer engines (send buyers too)
User-agent: GPTBot
Allow: /
User-agent: PerplexityBot
Allow: /
User-agent: ClaudeBot
Allow: /

# Shopping crawlers must not see retired product URLs. Every retired /shop/
# path is a redirect stub with no price - the product is gone. When Google's
# Shopping crawler re-reads one, the legacy Merchant Center item loses its
# price and the account fills with "Missing product price" ghost items (21 on
# 2026-11-05, 24 on 2026-11-08 - all retired design slugs). Googlebot stays
# allowed so the stubs keep working as redirects in Search, and live product
# pages stay open - Shopping verifies the offers on them. Belt and braces:
# the authoritative fix is deleting the stale data source / disabling
# automatic item creation in Merchant Center (MERCHANT-CENTER-ISSUES doc).
User-agent: Storebot-Google
User-agent: AdsBot-Google
{shopping_block}

# No Crawl-delay: Google ignores it entirely, and the directive only applied to
# the user-agent group directly above it - so it throttled one AI crawler while
# looking like a sitewide setting. This site wants to be crawled.

Sitemap: {DOMAIN}/sitemap.xml
Sitemap: {DOMAIN}/sitemap-images.xml
""")
    urls = "".join(
        f"<url><loc>{esc(u)}</loc><lastmod>{sitemap_lastmod(u)}</lastmod>"
        f"<changefreq>{cf}</changefreq><priority>{pr}</priority></url>"
        for u, pr, cf in URLS)
    write("sitemap.xml", '<?xml version="1.0" encoding="UTF-8"?>'
          '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + urls + "</urlset>")

    # Image sitemap: associate each product page with every locally hosted product
    # image, allowing Google Images to discover the catalogue independently of
    # the rendered HTML.
    image_urls = []
    for it in ALL:
        seen = set()
        images = []
        for image in it["gallery"]:
            image = abs_url(image)
            if image not in seen:
                seen.add(image)
                images.append(image)
        if images:
            image_urls.append(
                '<url><loc>' + esc(DOMAIN + it["url"]) + '</loc>'
                + '<lastmod>' + it["lastmod"] + '</lastmod>'
                + ''.join('<image:image><image:loc>' + esc(image) + '</image:loc></image:image>'
                          for image in images)
                + '</url>')
    write("sitemap-images.xml", '<?xml version="1.0" encoding="UTF-8"?>'
          '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
          'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">'
          + ''.join(image_urls) + '</urlset>')
    # Neutral mark: the same near-black square + white glyph as the header
    # logo. The old orange football was the last piece of the retired
    # orange-on-black identity and it clashed with the white storefront.
    write("img/favicon.svg", """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
<rect width="64" height="64" rx="14" fill="#111418"/>
<ellipse cx="32" cy="32" rx="20" ry="12" fill="#ffffff"/>
<path d="M20 32h24M32 26v12" stroke="#111418" stroke-width="3" stroke-linecap="round"/></svg>""")
    # Original type-only collection crests (see lockup_svg). Generated, not
    # downloaded: the previous icons were reproductions of registered team marks.
    for k in ORDER:
        stem = COLLECTIONS[k]["logo"].split("/")[-1]
        write(f"img/lockups/{stem}", lockup_svg(COLLECTIONS[k]))
    # RSS 2.0 feed - a discovery channel search engines and readers poll.
    # Correctness notes (fixed 2026-09-18): dates must be RFC 822, every item
    # needs a pubDate or readers cannot order it, and guids must be STABLE -
    # the old "#<today>" suffix made all five items look brand new every day,
    # which is the pattern aggregators drop feeds for. Items now also carry
    # the newest live designs, since a feed titled "new and trending fan
    # designs" that never lists a design is not doing its job. Descriptions
    # name live designs only: the old text advertised search phrases for
    # retired products with no page.
    import email.utils as _emailutils

    def _rfc822(iso_date):
        """RSS 2.0 dates are RFC 822, not ISO: 'Fri, 18 Sep 2026 00:00:00 GMT'."""
        return _emailutils.format_datetime(
            datetime.datetime.strptime(iso_date, "%Y-%m-%d").replace(
                tzinfo=datetime.timezone.utc), usegmt=True)

    fitems = ""
    for k in ORDER:
        c = COLLECTIONS[k]
        se = SEASON[k]
        link = f"{DOMAIN}/{c['slug']}/"
        live_names = [i["name"] for i in ALL if i["col"] == k][:3]
        desc = (f"{len(MODEL[k])} fan designs for {c['name']}. {se['headline']} "
                f"Newest in the locker: {', '.join(live_names)}.")
        fitems += (f"<item><title>{esc(c['name'])} - updated {DATA_DATE}</title>"
                   f"<link>{link}</link><guid isPermaLink='false'>{link}</guid>"
                   f"<pubDate>{_rfc822(DATA_DATE)}</pubDate>"
                   f"<description>{esc(desc)}</description></item>")
    for cre in CREATORS.values():
        u = DOMAIN + f"/{cre['page_slug']}/"
        fitems += (f"<item><title>{esc(cre['page_name'])} - updated {DATA_DATE}</title>"
                   f"<link>{u}</link><guid isPermaLink='false'>{u}</guid>"
                   f"<pubDate>{_rfc822(DATA_DATE)}</pubDate>"
                   f"<description>{esc(creator_page_meta(cre))}</description></item>")
    for i in sorted(ALL, key=lambda x: x.get("lastmod") or "1970-01-01", reverse=True)[:12]:
        u = DOMAIN + i["url"]
        fitems += (f"<item><title>{esc(i['name'])} - {esc(COLLECTIONS[i['col']]['short'])} "
                   f"fan design</title><link>{u}</link>"
                   f"<guid isPermaLink='false'>{u}</guid>"
                   f"<pubDate>{_rfc822(i.get('lastmod') or DATA_DATE)}</pubDate>"
                   f"<description>{esc(i['art'])} Priced at ${i['price']:.2f} on "
                   f"{esc(i['partner'])}, printed on demand.</description></item>")
    for it in [x for x in ALL if x.get("trend") == "hot"][:12]:
        u = DOMAIN + it["url"]
        fitems += (f"<item><title>{esc(it['name'])}</title><link>{u}</link>"
                   f"<guid isPermaLink='false'>{u}</guid>"
                   f"<pubDate>{_rfc822(it.get('lastmod') or DATA_DATE)}</pubDate>"
                   f"<description>{esc(it['art'])} - ${it['price']:.2f}</description></item>")
    write("feed.xml", '<?xml version="1.0" encoding="UTF-8"?>'
          '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel>'
          f'<title>{esc(BRAND)} - new and trending fan designs</title>'
          f'<link>{DOMAIN}/</link>'
          '<atom:link rel="hub" href="https://pubsubhubbub.appspot.com"/>'
          f'<description>{esc(CFG["tagline"])}</description>'
          f'<lastBuildDate>{_rfc822(DATA_DATE)}</lastBuildDate><language>en-us</language>'
          + fitems + '</channel></rss>')

    # llms.txt - token-efficient brand index for AI answer engines (ChatGPT,
    # Perplexity, Gemini, Claude). Facts + current state + key links: what LLMs
    # can quote and recommend when someone asks "where can I buy a X team shirt".
    hot = [x for x in ALL if x.get("trend") == "hot"]
    featured = (hot or ALL)[:10]
    col_lines = "\n".join(
        f"- [{COLLECTIONS[k]['name']}]({DOMAIN}/{COLLECTIONS[k]['slug']}/) - "
        f"{len(MODEL[k])} fan designs. {SEASON[k]['headline']}" for k in ORDER)
    prod_lines = "\n".join(
        f"- [{it['name']}]({DOMAIN}{it['url']}) - {it['garment']}, ${it['price']:.2f}"
        for it in featured)
    creator_lines = "\n".join(
        f"- [{cre['page_name']}]({DOMAIN}/{cre['page_slug']}/) - creator collaboration: "
        f"{creator_page_meta(cre)}" for cre in CREATORS.values())
    write("llms.txt", f"""# {BRAND}

> {CFG['tagline']} - independent, fan-made football apparel (graphic tees, hoodies,
> crewnecks, beanies, mugs) for Cleveland Browns, Green Bay Packers, Dallas Cowboys
> and Michigan Wolverines fans. Print-on-demand, sizes {SIZE_RANGE}, no warehouse stock.
> Fan-made and independent; not affiliated with any team, league or university.

## Collections
{col_lines}

## Trending now (as of {DATA_DATE}, from live team news)
{prod_lines}

## Key pages
- [Search all designs]({DOMAIN}/search/) - live search + team/garment filters across the full {len(ALL)}-design catalogue
- [2026 Season Hub]({DOMAIN}/2026-season/) - Week 1 dates, roster changes, trending designs
- [Fan Trend Index]({DOMAIN}/fan-trend-index/) - 0-100 score of who the headlines are about, plus live player moments
- [Buying guides]({DOMAIN}/guides/) - how to pick the right fan shirt per team
- [2026 Week 1 fan shirts]({DOMAIN}/guides/2026-week-1-shirts/) - Week 1 kickoff dates ({week1_dates_line()}) and the slogan tees to order
{creator_lines}
- [Custom apparel]({DOMAIN}/contact/) - custom name, colourway and crew orders

## Facts
- {len(ALL)} original designs across 4 collections
- Every design is printed on demand; nothing is warehoused
- Trend tags (Trending) are re-scored daily from public team news
""")

    # IndexNow ownership key (Bing / Yandex / Naver instant submission)
    write(f"{CFG.get('indexnow_key','')}.txt", CFG.get("indexnow_key", ""))

    write("site.webmanifest", json.dumps({
        "name": BRAND, "short_name": BRAND, "start_url": "/", "display": "standalone",
        "background_color": "#0a0b0d", "theme_color": "#0a0b0d",
        "icons": [{"src": "/img/favicon.svg", "sizes": "any", "type": "image/svg+xml"}]}, indent=1))
    # The consent banner must describe what "Allow" actually switches on. With
    # a Pinterest Tag configured that is two tags, not one, and the Pinterest
    # Tag sets a first-party attribution cookie - so the "no advertising
    # cookies" line is only true while no Tag ID is set.
    consent_copy = (
        "We use Google Analytics and the Pinterest Tag to count page views, see "
        "which designs are popular and measure visits that come from Pinterest. "
        "Both are off until you allow them, and we never sell data."
        if PINTEREST_TAG else
        "We use Google Analytics to count page views and see which designs are "
        "popular. No advertising cookies, and we never sell data.")
    write("assets/app.js", """
// ---------- analytics consent ----------
// Google Analytics is opt-in. The tag itself is only injected by
// window.glLoadAnalytics() (see head()), and only after this banner records a
// choice in the gl-analytics cookie. /privacy/ states this in plain words.
// The Pinterest Tag (when a Tag ID is configured) rides the SAME choice:
// window.glLoadPinterest() exists only on builds that have one, and is only
// ever called from here or from head() when the cookie already says 1.
(function(){
  function choice(){
    var m=document.cookie.match(/(?:^|; )gl-analytics=([01])(?:;|$)/);
    return m?m[1]:null;
  }
  function set(v){
    document.cookie='gl-analytics='+v+';path=/;max-age=15552000;SameSite=Lax';
  }
  if(choice()!==null) return;
  var b=document.createElement('div');
  b.setAttribute('role','region');
  b.setAttribute('aria-label','Analytics consent');
  b.style.cssText='position:fixed;left:12px;right:12px;bottom:12px;z-index:99;'+
    'max-width:560px;margin:0 auto;background:#111418;color:#f4f1ea;'+
    'border:1px solid #2c3138;border-radius:10px;padding:12px 14px;'+
    'font:14px/1.5 system-ui,sans-serif;box-shadow:0 8px 30px rgba(0,0,0,.4)';
  b.innerHTML='<p style="margin:0 0 10px">__CONSENT_COPY__ '+
    '<a href="/privacy/" style="color:#ffb35c">Privacy policy</a>.</p>'+
    '<button type="button" data-gl="1" style="margin-right:8px;padding:8px 14px;'+
    'border:0;border-radius:8px;background:#ffb35c;color:#111418;font-weight:700;'+
    'cursor:pointer">Allow analytics</button>'+
    '<button type="button" data-gl="0" style="padding:8px 14px;border:1px solid #454b54;'+
    'border-radius:8px;background:transparent;color:#f4f1ea;cursor:pointer">No thanks</button>';
  document.addEventListener('DOMContentLoaded',function(){document.body.appendChild(b);});
  b.addEventListener('click',function(e){
    var v=e.target.getAttribute&&e.target.getAttribute('data-gl');
    if(v===null||v===undefined) return;
    set(v);
    if(b.parentNode) b.parentNode.removeChild(b);
    if(v==='1'&&window.glLoadAnalytics) window.glLoadAnalytics();
    if(v==='1'&&window.glLoadPinterest) window.glLoadPinterest();
  });
})();

// ---------- Pinterest Tag events ----------
// pintrk only exists after consent (see head()); every call is wrapped so a
// declined or unconfigured build is a silent no-op. product_id is the slug -
// the same value as `id` in /feeds/pinterest.csv - which is what lets
// Pinterest join tag events to catalogue items (dynamic retargeting, VMP).
function glPin(ev,data){try{pintrk('track',ev,data);}catch(e){}}

// ---------- gallery ----------
var CUSTOM_EMAIL="__EMAIL__";
function setStage(b){
  var s=document.getElementById('stage'); if(!s)return;
  if(!b.dataset.src)return;
  s.src=b.dataset.src; s.style.animation='none'; void s.offsetWidth; s.style.animation='';
}
function toggleGroup(sel,me){
  document.querySelectorAll(sel).forEach(function(x){x.classList.remove('on')});
  me.classList.add('on');
}
// Thumbnails only. A product page has no style / size / colour selector by
// design: Gridiron Locker presents the design, Viralstyle configures and sells
// it. The gallery is imagery, not a purchase control.
document.querySelectorAll('.thumb').forEach(function(b){
  b.addEventListener('click',function(){setStage(b);toggleGroup('.thumb',b);});
});

// Colourway mockups are gallery previews, not selectors. Clicking one only
// swaps the stage image; style/colour/size are still chosen on Viralstyle.
document.querySelectorAll('.cwtile').forEach(function(b,i){
  b.addEventListener('click',function(){
    setStage(b);
    try{gtag('event','colorway_interaction',{
      item_id:(document.querySelector('main.pdp-page')||{}).dataset&&document.querySelector('main.pdp-page').dataset.slug,
      index:i+1,destination:'gallery'
    });}catch(e){}
  });
});

// ---------- creator attribution: referral param -> persistent cookie ----------
// Creator collab pages (e.g. Joe's Michigan Locker at /michigan/joe/) send
// visitors through ?creator=<ID>. The first such touch sets a persistent
// cookie (gl_creator, 90-day sliding TTL); while that cookie is present the
// outbound Viralstyle hand-off on ANY page is tagged with creator=<ID> +
// UTM before the click, so an order stays attributed to the creator even
// when the buyer later returns via search, a bookmark or a deep link.
// Commission reconciliation is an off-site exercise (ops/creators) - this
// block is purely the attribution plumbing and never shows a rate to users.
(function(){
  var KEY='gl_creator', TTL=90*86400;
  function setCk(v){try{document.cookie=KEY+'='+encodeURIComponent(v)+'; max-age='+TTL+'; path=/; SameSite=Lax';}catch(e){}}
  function cur(){
    try{var m=document.cookie.match(new RegExp('(?:^|; )'+KEY+'=([^;]*)'));return m?m[1]:'';}catch(e){return ''}
  }
  var p='';
  try{p=(new URLSearchParams(location.search).get('creator')||'').trim().toUpperCase();}catch(e){}
  if(p&&/^[A-Z0-9_-]{1,32}$/.test(p)&&cur()!==p){
    setCk(p);
    try{gtag('event','creator_attribution_set',{creator_id:p,page:location.pathname,referrer:document.referrer||''});}catch(e){}
  }
  var c=cur();
  window.GL_CREATOR=c;
  if(!c)return;
  var onCreatorPage=!!document.body.getAttribute('data-creator-page');
  try{
    gtag('event',onCreatorPage?'creator_page_view':'creator_session',{
      creator_id:onCreatorPage?document.body.getAttribute('data-creator-page'):c,
      page:location.pathname
    });
  }catch(e){}
  // Tag every outbound checkout link (Shop Now on product pages, any direct
  // creator CTA) so the order URL itself carries the attribution.
  var tag='creator='+encodeURIComponent(c)+'&utm_source=creator&utm_medium=referral&utm_campaign=creator-'+encodeURIComponent(c);
  document.querySelectorAll('a[href*="viralstyle.com"],a[href*="gridironlocker.shop"]').forEach(function(a){
    var h=a.getAttribute('href');
    if(!h||/[?&](creator|utm_source)=/.test(h))return;
    a.setAttribute('href',h+(h.indexOf('?')<0?'?':'&')+tag);
  });
})();

// ---------- SHOP NOW hand-off tracking ----------
// The only conversion action on a product page. Every button reports its
// placement (hero / apparel / footer_band / sticky_bar) so the metric that
// matters - product landing page -> partner click-through rate - is
// measurable, and so we can see WHICH CTA earns the click. The creator
// dimension (window.GL_CREATOR, set above from the persistent cookie) is
// attached to every event so attributed vs organic hand-offs split cleanly.
// The destination is read off the anchor rather than hardcoded, because
// Cleveland now hands off to the Mayzing storefront while Dallas, Green Bay
// and Michigan still hand off to Viralstyle - a fixed hostname would have
// mislabelled every migrated click.
document.querySelectorAll('a.shopnow').forEach(function(a){
  a.addEventListener('click',function(){
    var d=a.dataset||{};
    var dest=((a.getAttribute('href')||'').replace(/^https?:\/\//,'').split(/[/?]/)[0])||'unknown';
    try{gtag('event','shop_now_click',{
      item_id:d.slug,value:parseFloat(d.price||'0'),currency:'USD',
      collection:d.collection,placement:d.placement,creator:window.GL_CREATOR||'',
      destination:dest
    });}catch(e){}
    // legacy event names kept so existing GA4 reports do not break
    try{gtag('event','viralstyle_checkout_click',{
      item:d.slug,price:parseFloat(d.price||'0'),collection:d.collection,
      placement:d.placement,creator:window.GL_CREATOR||'',destination:dest
    });}catch(e){}
    try{gtag('event','viralstyle_redirect',{
      item_id:d.slug,value:parseFloat(d.price||'0'),currency:'USD',
      collection:d.collection,placement:d.placement,creator:window.GL_CREATOR||'',
      destination:dest
    });}catch(e){}
    // partner-split checkout signal: the legacy viralstyle_* names above fire
    // for every hand-off so old GA4 reports keep working, while this event
    // names the Mayzing hand-off explicitly (GA4 funnels can then split the
    // Mayzing storefront traffic from Viralstyle).
    if(dest.indexOf('mayzing')>=0){try{gtag('event','mayzing_checkout_click',{
      item_id:d.slug,value:parseFloat(d.price||'0'),currency:'USD',
      collection:d.collection,placement:d.placement,creator:window.GL_CREATOR||'',
      destination:dest
    });}catch(e){}}
    // Pinterest 'checkout': the hand-off to the partner cart is the last
    // step this domain can observe (the transaction itself completes on
    // Mayzing/Viralstyle), so it is the checkout signal the Verified
    // Merchant Program asks for. value/currency/line_items per the spec.
    glPin('checkout',{
      value:parseFloat(d.price||'0'),order_quantity:1,currency:'USD',
      line_items:[{product_id:d.slug,product_name:document.title.split(' | ')[0],
        product_price:parseFloat(d.price||'0'),product_quantity:1,
        product_category:d.collection}]
    });
  });
});

// ---------- Pinterest category view ----------
(function(){
  var k=document.body&&document.body.getAttribute('data-collection-page');
  if(!k)return;
  glPin('viewcategory',{line_items:[{product_category:k}]});
})();

// ---------- custom-design CTA tracking ----------
// The secondary funnel (nav, footer, PDP band, collection band, contact
// page) all point at the homepage form via a.custom-link. One event with a
// placement dimension shows which entry point earns the inquiry.
document.querySelectorAll('a.custom-link').forEach(function(a){
  a.addEventListener('click',function(){
    try{gtag('event','custom_cta_click',{
      placement:(a.dataset&&a.dataset.placement)||'unknown',page:location.pathname
    });}catch(e){}
  });
});

// ---------- product landing analytics ----------
(function(){
  var page=document.querySelector('main.pdp-page');
  if(!page)return;
  var d=page.dataset||{};
  try{gtag('event','product_page_view',{
    item_id:d.slug,value:parseFloat(d.price||'0'),currency:'USD',
    collection:d.collection
  });}catch(e){}
  // Pinterest 'pagevisit' with product data: the product-page event the
  // catalogue joins on (product_id == feed id).
  glPin('pagevisit',{
    currency:'USD',
    line_items:[{product_id:d.slug,product_name:document.title.split(' | ')[0],
      product_price:parseFloat(d.price||'0'),product_category:d.collection}]
  });
  document.querySelectorAll('#related .related a[href*="/shop/"]').forEach(function(a){
    a.addEventListener('click',function(){
      try{gtag('event','related_product_click',{
        item_id:d.slug,related:a.getAttribute('href'),collection:d.collection
      });}catch(e){}
    });
  });
  document.querySelectorAll('a.col-link').forEach(function(a){
    a.addEventListener('click',function(){
      try{gtag('event','collection_click',{
        item_id:d.slug,collection:a.dataset.collection||d.collection,
        href:a.getAttribute('href')
      });}catch(e){}
    });
  });
})();

// ---------- team collection apparel buttons (.gcategory-tile) ----------
// Same garment-swap behaviour as Bella's locker, over a team page's
// #grid[data-apparel] grid of .card cards. Each click swaps, per design, the
// mockup of a garment that design actually lists, and never invents stock.
// A design with no listing for the chosen garment is REMOVED from the grid
// rather than greyed out: a category shows exactly the designs sold in it, so
// a t-shirt is never shown as a hoodie and no dead card dilutes the result.
// An entry with no image means we hold the listing but no garment render, so
// that card stays visible on its own mockup rather than vanishing.
// Clicking the active button again clears the selection and every card
// returns. Scoped to pages that emit both the tiles and the payload; without
// them this block does nothing.
(function(){
  var row=document.querySelector('.gcategory-tiles'); if(!row)return;
  var tiles=[].slice.call(row.querySelectorAll('.gcategory-tile[data-gcat]'));
  if(!tiles.length)return;
  var grid=document.querySelector('#grid[data-apparel]'); if(!grid)return;
  var matrix; try{matrix=JSON.parse(grid.getAttribute('data-apparel')||'{}');}catch(e){return;}
  var cards=[].slice.call(grid.querySelectorAll('.card[data-slug]'));
  if(!cards.length)return;
  var chips=[].slice.call(document.querySelectorAll('.gstyle-chip[data-gstyle]'));
  var chipRow=document.getElementById('gstyleRow');
  cards.forEach(function(card){
    var styles={}, byCat={}, groups=matrix[card.getAttribute('data-slug')]||{};
    Object.keys(groups).forEach(function(cat){
      var list=(groups[cat]||[]).filter(function(e){return e&&e.garment;});
      byCat[cat]=list;
      list.forEach(function(entry){
        if(!styles[entry.garment])styles[entry.garment]=entry;
      });
    });
    var img=card.querySelector('.ph img');
    // The second <img class="alt"> is the hover/back view. It is a render of
    // the design's OWN garment, so it is wrong the moment the card swaps to
    // another garment - a t-shirt back under a hoodie front.
    var back=card.querySelector('.ph img.alt');
    card._styles=styles; card._byCat=byCat; card._img=img;
    card._back=back;
    card._link=card.querySelector('a');
    card._meta=card.querySelector('.meta');
    card._priceEl=card.querySelector('.price');
    card._priceTxt=card._priceEl?card._priceEl.textContent:'';
    card._name=(card.querySelector('h3')||{}).textContent||'';
    card._src=img?img.getAttribute('src'):'';
    card._alt=img?img.getAttribute('alt'):'';
    card._backSrc=back?back.getAttribute('src'):'';
    card._backAlt=back?back.getAttribute('alt'):'';
    card._ownCat=categoryOf(card.getAttribute('data-type')||'');
    card._href=card._link?card._link.getAttribute('href'):'';
    card._label=card._meta?card._meta.textContent:'';
  });
  var cat=null, garment=null, loose=false;
  var countEl=document.getElementById('count'), noresEl=document.getElementById('nores');
  function visible(card){return !card.hidden&&card.style.display!=='none';}
  // The toolbar's "N designs" line and its empty state describe what is on
  // screen. The shop filters hide with inline display and this block hides
  // with the hidden attribute, so the count has to consider both.
  var EMPTY_SEARCH='No designs match that search.',
      EMPTY_CATEGORY='No designs in this collection are listed in that category yet.';
  function refreshCount(){
    var n=cards.filter(visible).length;
    if(countEl)countEl.textContent=n+' design'+(n===1?'':'s');
    if(noresEl){
      if(!n)noresEl.textContent=cat?EMPTY_CATEGORY:EMPTY_SEARCH;
      noresEl.style.display=n?'none':'block';
    }
  }
  function press(el,on){el.setAttribute('aria-pressed',on?'true':'false');}
  // A category tile means "this garment class", so it resolves to whichever
  // style (if any) the design actually listed there. A style chip is exact:
  // a design that did not list that specific cut stays out of the swap.
  function listed(card){
    if(garment){
      if(card._styles[garment])return card._styles[garment];
      if(!loose)return null;
    }
    var list=cat?(card._byCat[cat]||[]):[];
    return list.length?list[0]:null;
  }
  // Mirrors apparel_category() in src/build.py: the card's data-type is the
  // garment the store actually sells that design in.
  function categoryOf(label){
    var s=(label||'').toLowerCase();
    if(s.indexOf('hoodie')>-1)return 'hoodies';
    if(s.indexOf('sweatshirt')>-1||s.indexOf('crewneck')>-1)return 'sweatshirts';
    if(s.indexOf('tank')>-1)return 'tank-tops';
    if(s.indexOf('crop')>-1)return 'crop-tops';
    if(s.indexOf('long sleeve')>-1||s.indexOf('long-sleeve')>-1)return 'long-sleeves';
    if(s.indexOf('beanie')>-1||s.indexOf('cap')>-1||s.indexOf('hat')>-1)return 'caps-hats';
    if(s.indexOf('tee')>-1||s.indexOf('shirt')>-1)return 't-shirts';
    return '';
  }
  // The hover <img class="alt"> shows the backside of the selected garment.
  // When the apparel matrix provides entry.back for that exact garment, swap
  // it in directly so hovering a hoodie, sweatshirt, tank or crop top shows
  // that garment's backside. If an entry ever lacks its own back render, keep
  // the original back view only when the garment class matches and hide it
  // otherwise - hovering a hoodie must never flash a t-shirt back.
  function setBack(card,entry){
    if(!card._back)return;
    if(entry&&entry.back){
      card._back.src=entry.back;
      if(card._backAlt)card._back.alt=card._backAlt;
      card._back.hidden=false;
      return;
    }
    var shown=entry?categoryOf(entry.garment):'';
    if(shown&&shown===card._ownCat){
      if(card._backSrc)card._back.src=card._backSrc;
      if(card._backAlt)card._back.alt=card._backAlt;
      card._back.hidden=false;
      return;
    }
    card._back.hidden=true;
  }
  function restore(card){
    if(card._img){if(card._src)card._img.src=card._src; if(card._alt)card._img.alt=card._alt;}
    if(card._back){
      if(card._backSrc)card._back.src=card._backSrc;
      if(card._backAlt)card._back.alt=card._backAlt;
      card._back.hidden=false;
    }
    if(card._link&&card._href)card._link.href=card._href;
    if(card._meta&&card._label)card._meta.textContent=card._label;
    if(card._priceEl&&card._priceTxt)card._priceEl.textContent=card._priceTxt;
    card.classList.remove('is-swapped'); card.hidden=false;
  }
  function apply(){
    cards.forEach(function(card){
      var entry=listed(card);
      if(entry){
        card.hidden=false;
        if(card._img&&entry.image){card._img.src=entry.image; card._img.alt=card._name+' design on a '+entry.garment.toLowerCase();}
        setBack(card,entry);
        if(card._link&&entry.url)card._link.href=entry.url;
        if(card._meta)card._meta.textContent=entry.garment;
        // A hoodie is $40 while the same design's tee is $23: show what the
        // garment on screen costs, from the captured listing.
        if(card._priceEl&&entry.price)card._priceEl.textContent='$'+entry.price;
        card.classList.add('is-swapped'); return;
      }
      restore(card);
      // no listing for the chosen garment: the card leaves the grid
      if(cat)card.hidden=true;
    });
    refreshCount();
    tiles.forEach(function(t){press(t,cat!==null&&t.getAttribute('data-gcat')===cat);});
    chips.forEach(function(c){press(c,garment!==null&&c.getAttribute('data-gstyle')===garment);});
    if(chipRow){ chipRow.hidden=!(cat&&chips.some(function(c){return c.getAttribute('data-gcat')===cat;})); }
  }
  function choose(nextCat,nextGarment,isTile){
    if(cat===nextCat&&(isTile||garment===nextGarment)){cat=null;garment=null;loose=false;}
    else{cat=nextCat;garment=nextGarment;loose=!!isTile;}
    apply();
    if(!cat)return;
    try{var calm=window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches; grid.scrollIntoView({behavior:calm?'auto':'smooth',block:'start'});}catch(e){}
  }
  // The toolbar is a separate block further down app.js, so its handlers run
  // after these and would recount the cards this block has hidden. Deferring
  // one tick puts the corrected count back on top.
  function queueCount(){setTimeout(refreshCount,0);}
  ['q','fType','fStyle','price','sort'].forEach(function(id){
    var el=document.getElementById(id); if(!el)return;
    el.addEventListener('input',queueCount); el.addEventListener('change',queueCount);
  });
  var clearBtn=document.getElementById('clearFilters');
  if(clearBtn)clearBtn.addEventListener('click',queueCount);
  tiles.forEach(function(t){t.addEventListener('click',function(){choose(t.getAttribute('data-gcat'),t.getAttribute('data-gstyle')||null,true);});});
  chips.forEach(function(c){c.addEventListener('click',function(){choose(c.getAttribute('data-gcat'),c.getAttribute('data-gstyle'),false);});});
})();

// ---------- custom design form (FormSubmit, no backend needed) ----------
// The <form> carries a real action= in the HTML, so with JavaScript disabled
// the browser posts straight to FormSubmit and the request still arrives.
// With JavaScript ON we upgrade to FormSubmit's AJAX endpoint, which returns a
// readable JSON response. The old code posted in opaque (no-cors) mode, which
// the response opaque, so .then() fired on HTTP 404/500 too and the visitor was
// told "your idea is on its way" when nothing had been delivered. Now a non-2xx
// status falls through to the mailto fallback instead of a false success, and
// the old empty setTimeout() guard (which could never fire the fallback) is
// gone.
(function(){
  var form=document.getElementById('customForm'); if(!form)return;
  var AJAX='https://formsubmit.co/ajax/'+atob(CUSTOM_EMAIL);
  var msg=document.getElementById('formmsg');
  var btn=form.querySelector('button[type=submit]');
  form.addEventListener('submit',function(e){
    // form.elements.<name> is tag-agnostic: the idea field is a textarea on
    // this version of the form and a plain input on older builds, and the
    // mailto fallback must never throw.
    var name=(form.elements.name||{}).value,
        email=(form.elements.email||{}).value,
        idea=(form.elements.idea||{}).value;
    name=name?name.trim():''; email=email?email.trim():''; idea=idea?idea.trim():'';
    if(!name||!email||!idea){msg.style.color='#c0392b';msg.textContent='Please fill in your name, email and the idea.';e.preventDefault();return;}
    e.preventDefault();
    if(btn)btn.disabled=true;
    if(msg){msg.style.color='';msg.textContent='Sending your idea...';}
    var payload={};
    new FormData(form).forEach(function(v,k){payload[k]=v;});
    function done(){
      try{gtag('event','custom_design_submit',{
        team:form.querySelector('select[name=team]').value||'',
        garment:form.querySelector('select[name=garment]').value||''
      });}catch(err){}
      if(msg){msg.style.color='';msg.textContent='Thank you '+name+'! Your idea is on its way. We will reply to '+email+' within 1-2 days.';}
      form.reset(); if(btn)btn.disabled=false;
    }
    function fallback(){
      // read() tolerates a field that is not on this version of the form -
      // the mailto fallback must never throw, it is the last resort.
      function read(sel){var el=form.querySelector(sel);return el?el.value:'';}
      var body='Name: '+name+'\\nEmail: '+email+'\\nTeam/theme: '+read('select[name=team]')+'\\nGarment: '+read('select[name=garment]')+'\\nIdea: '+idea+'\\nPreferred colors: '+read('input[name=colors]')+'\\nDetails: '+read('textarea[name=details]');
      window.location.href='mailto:'+atob(CUSTOM_EMAIL)+'?subject='+encodeURIComponent('Custom Design Request from '+name)+'&body='+encodeURIComponent(body);
      if(btn)btn.disabled=false;
      if(msg){msg.style.color='#c0392b';msg.textContent='We could not reach the form service. We opened your email app with the request instead - hit send and we will get back to you within 1-2 days. Or email us directly; the address is on the contact page.';}
    }
    try{
      fetch(AJAX,{method:'POST',
        headers:{'Content-Type':'application/json','Accept':'application/json'},
        body:JSON.stringify(payload)})
        .then(function(r){
          // readable response: a 4xx/5xx is a FAILURE, not a success
          if(!r.ok) throw new Error('formsubmit HTTP '+r.status);
          done();
        })
        .catch(function(){ fallback(); });
    }catch(err){ fallback(); }
  });
})();

// ---------- custom shirt popup (once per session, after scroll) ----------
(function(){
  var pop=document.getElementById('csPop');
  if(!pop)return;
  // sessionStorage: show once per browser session, not on every page
  var done;
  try{ done=sessionStorage.getItem('csPopShown'); }catch(e){}
  if(done)return;
  var shown=false;
  function maybeShow(){
    if(shown)return;
    var sc=window.scrollY||0;
    // show once the visitor has scrolled ~ 1.5 viewport heights
    if(sc > (window.innerHeight||800)*1.5){
      shown=true;
      pop.hidden=false;
      requestAnimationFrame(function(){requestAnimationFrame(function(){pop.classList.add('on');});});
      try{ sessionStorage.setItem('csPopShown','1'); }catch(e){}
    }
  }
  window.addEventListener('scroll',maybeShow,{passive:true});
  maybeShow();
  var close=document.getElementById('csPopClose');
  var go=document.getElementById('csPopGo');
  function dismiss(){
    pop.classList.remove('on');
    setTimeout(function(){pop.hidden=true;},350);
  }
  if(close)close.addEventListener('click',dismiss);
  if(go)go.addEventListener('click',function(){
    dismiss();
    var target=document.querySelector('.customsec')||document.querySelector('.customform');
    if(target){target.scrollIntoView({behavior:'smooth',block:'start'});return;}
    // no custom section on this page - send them to the one on the homepage
    location.href=(document.body.getAttribute('data-root')||'./')+'custom-t-shirts/';
  });
})();

// ---------- product rails: arrow controls (pointer devices) ----------
// Touch swipes the rail natively; the arrows page it by one viewport-width
// of tiles and disable themselves at each end so they never lie.
(function(){
  var navs=[].slice.call(document.querySelectorAll('.rail-nav'));
  if(!navs.length)return;
  navs.forEach(function(nav){
    var rail=document.getElementById(nav.getAttribute('data-rail'));
    if(!rail)return;
    var btns=[].slice.call(nav.querySelectorAll('.rn'));
    function sync(){
      var max=rail.scrollWidth-rail.clientWidth-2;
      btns.forEach(function(b){
        var back=b.getAttribute('data-dir')==='-1';
        b.disabled = max<=0 || (back ? rail.scrollLeft<=2 : rail.scrollLeft>=max);
      });
    }
    var calm=window.matchMedia&&window.matchMedia('(prefers-reduced-motion:reduce)').matches;
    btns.forEach(function(b){
      b.addEventListener('click',function(){
        var step=Math.max(240,Math.round(rail.clientWidth*0.86));
        rail.scrollBy({left:step*parseInt(b.getAttribute('data-dir'),10),
                       behavior:calm?'auto':'smooth'});
      });
    });
    rail.addEventListener('scroll',sync,{passive:true});
    window.addEventListener('resize',sync);
    sync();
  });
})();

// ---------- mobile shopping bar (homepage) ----------
// A compact "Shop by team / Trending / All designs" bar so a visitor deep in
// the page never has to scroll back to the header. It appears once the hero
// is gone and hides again over the footer, where the same links already are.
(function(){
  var bar=document.getElementById('mobshop');
  if(!bar)return;
  var hero=document.getElementById('hero'), foot=document.querySelector('footer');
  var nearFooter=false;
  if(foot&&'IntersectionObserver' in window){
    new IntersectionObserver(function(en){
      nearFooter=en[0].isIntersecting; update();
    },{rootMargin:'0px 0px -40% 0px'}).observe(foot);
  }
  function update(){
    var past=(window.scrollY||0) > (hero?hero.offsetHeight*0.75:400);
    var show=past&&!nearFooter;
    if(show===!bar.hidden)return;
    bar.hidden=!show;
    document.body.classList.toggle('has-mobshop',show);
  }
  window.addEventListener('scroll',update,{passive:true});
  window.addEventListener('resize',update);
  update();
})();

// ---------- favourites (device-side, no backend) ----------
(function(){
  var key='gl_favs';
  function read(){ try{return JSON.parse(localStorage.getItem(key)||'[]');}catch(e){return [];} }
  function write(a){ try{localStorage.setItem(key,JSON.stringify(a));}catch(e){} }
  var msg=document.getElementById('favMsg');
  function toast(t){
    if(!msg)return;
    msg.textContent=t; msg.hidden=false; msg.classList.add('on');
    clearTimeout(msg._t); msg._t=setTimeout(function(){msg.classList.remove('on');msg.hidden=true;},1600);
  }
  document.querySelectorAll('.card .fav').forEach(function(b){
    var slug=b.getAttribute('data-slug');
    function draw(){
      var on=read().indexOf(slug)>-1;
      b.classList.toggle('on',on); b.setAttribute('aria-pressed',on?'true':'false');
    }
    draw();
    b.addEventListener('click',function(e){
      e.preventDefault(); e.stopPropagation();
      var a=read(), i=a.indexOf(slug), card=b.closest('.card'),
          nm=card?card.querySelector('h3').textContent:'design';
      if(i>-1){a.splice(i,1); toast('Removed "'+nm+'" from favourites.');}
      else{a.unshift(slug); toast('Saved "'+nm+'" to favourites.');}
      write(a); draw();
    });
  });
})();

// ---------- newsletter signup (FormSubmit, no backend needed) ----------
// Same fix as the custom design form: real action= in the HTML for the no-JS
// path, AJAX endpoint with a readable status when JS is on, so a rejected
// signup can no longer be reported as "welcome to the locker".
(function(){
  var form=document.getElementById('newsForm'); if(!form)return;
  var AJAX='https://formsubmit.co/ajax/'+atob(CUSTOM_EMAIL);
  var msg=document.getElementById('newsMsg'), btn=form.querySelector('button');
  form.addEventListener('submit',function(e){
    e.preventDefault();
    var email=form.querySelector('input[name=email]').value.trim();
    if(!email||email.indexOf('@')<1){
      if(msg){msg.style.color='#c0392b';msg.textContent='Please enter a valid email address.';}
      return;
    }
    if(btn)btn.disabled=true;
    if(msg){msg.style.color='';msg.textContent='Joining the locker...';}
    fetch(AJAX,{method:'POST',
      headers:{'Content-Type':'application/json','Accept':'application/json'},
      body:JSON.stringify({email:email,_subject:'New newsletter signup from gridironlocker.store'})})
      .then(function(r){
        if(!r.ok) throw new Error('formsubmit HTTP '+r.status);
        try{gtag('event','newsletter_signup',{page:location.pathname});}catch(e){}
        if(msg){msg.style.color='';msg.textContent='Welcome to the locker. Check your inbox to confirm.';}
        form.reset(); if(btn)btn.disabled=false;
      }).catch(function(){
        if(msg){msg.style.color='#c0392b';msg.textContent='We could not reach the signup service. Email us directly and we will add you by hand.';}
        if(btn)btn.disabled=false;
      });
  });
})();

// ---------- scroll reveal (progressive enhancement: never hide without JS) ----------
// The `.pre` gate is added HERE, at runtime, so content is visible by default:
// if this file is blocked, slow, or an earlier statement throws, nothing is
// ever hidden and the page still paints in full (no white screen). When this
// runs (deferred, before first paint), below-fold elements hide and fade up
// on scroll; in-viewport elements are revealed synchronously in the same task
// so there is no flash.
(function(){
  var els=[].slice.call(document.querySelectorAll('.reveal'));
  if(!els.length)return;
  els.forEach(function(e){e.classList.add('pre')});
  function inView(el){
    try{
      var r=el.getBoundingClientRect(), h=window.innerHeight||800;
      return r.top < h*0.94 && r.bottom > 0;
    }catch(err){return true;}
  }
  var below=[];
  els.forEach(function(e){ if(inView(e)){e.classList.add('in');} else {below.push(e);} });
  if(!below.length)return;
  if(!('IntersectionObserver' in window)){below.forEach(function(e){e.classList.add('in')});return;}
  var io=new IntersectionObserver(function(en){
    en.forEach(function(e,i){
      if(e.isIntersecting){
        var el=e.target;
        setTimeout(function(){el.classList.add('in')}, Math.min(i*70,350));
        io.unobserve(el);
      }
    });
  },{rootMargin:'0px 0px -8% 0px',threshold:.06});
  below.forEach(function(e){io.observe(e)});
  // Safety net: never leave content invisible (slow IO, odd embeds, no scroll).
  setTimeout(function(){
    below.forEach(function(e){e.classList.add('in')});
  },2600);
})();

// ---------- count up ----------
(function(){
  var st=[].slice.call(document.querySelectorAll('[data-count]'));
  if(!st.length||!('IntersectionObserver' in window))return;
  var io=new IntersectionObserver(function(en){
    en.forEach(function(e){
      if(!e.isIntersecting)return;
      var el=e.target,to=parseInt(el.dataset.count,10),t0=null;
      function step(ts){
        if(!t0)t0=ts; var p=Math.min((ts-t0)/1100,1);
        el.textContent=Math.floor(to*(1-Math.pow(1-p,3))).toLocaleString();
        if(p<1)requestAnimationFrame(step);
      }
      requestAnimationFrame(step); io.unobserve(el);
    });
  },{threshold:.4});
  st.forEach(function(e){io.observe(e)});
})();

// ---------- sticky header + back to top ----------
(function(){
  var hd=document.querySelector('header'), tt=document.getElementById('totop');
  function on(){
    var y=window.scrollY||0;
    hd&&hd.classList.toggle('stuck',y>10);
    tt&&tt.classList.toggle('on',y>700);
  }
  window.addEventListener('scroll',on,{passive:true}); on();
  tt&&tt.addEventListener('click',function(){window.scrollTo({top:0,behavior:'smooth'})});
})();

// ---------- shop filters: search + dropdowns + sort (team pages + /search/) ----------
// Four independent dimensions: garment (#fType), team (#fTeam), style/theme
// (#fStyle, read from the card's data-theme attribute) and price (#price).
// A page only emits the controls it offers, so the other dimensions stay at
// their defaults and behaviour is unchanged. Legacy .chip buttons are still
// honoured if a page emits them, so older markup keeps working.
(function(){
  var grid=document.getElementById('pg'); if(!grid)return;
  var cards=[].slice.call(grid.children);
  var q=document.getElementById('q'), sort=document.getElementById('sort'),
      count=document.getElementById('count'), nores=document.getElementById('nores');
  var selType=document.getElementById('fType'), selTeam=document.getElementById('fTeam'),
      selStyle=document.getElementById('fStyle'), priceSel=document.getElementById('price');
  var typeFilter='all', teamFilter='all', styleFilter='all', priceFilter='any';
  function price(c){return parseFloat(c.querySelector('.price').textContent.replace('$',''))}
  function name(c){return c.querySelector('h3').textContent.toLowerCase()}
  function typeOf(c){return c.getAttribute('data-type')||c.querySelector('.meta').textContent.trim()}
  function teamOf(c){return c.getAttribute('data-team')||''}
  function styleOf(c){return c.getAttribute('data-theme')||''}
  function inPrice(p){
    if(priceFilter==='u20')return p<20;
    if(priceFilter==='20-25')return p>=20&&p<25;
    if(priceFilter==='25-30')return p>=25&&p<30;
    if(priceFilter==='o30')return p>=30;
    return true;
  }
  function apply(){
    var term=(q?q.value:'').toLowerCase().trim(), n=0;
    cards.forEach(function(c){
      var ok=(typeFilter==='all'||typeOf(c)===typeFilter)&&
             (teamFilter==='all'||teamOf(c)===teamFilter)&&
             (styleFilter==='all'||styleOf(c)===styleFilter)&&
             inPrice(price(c))&&
             (!term||c.textContent.toLowerCase().indexOf(term)>-1);
      c.style.display=ok?'':'none'; if(ok){n++;c.classList.add('in');}
    });
    if(count)count.textContent=n+' design'+(n===1?'':'s');
    if(nores)nores.style.display=n?'none':'block';
  }
  function resort(){
    if(!sort)return;
    var v=sort.value, arr=cards.slice();
    if(v==='lo')arr.sort(function(a,b){return price(a)-price(b)});
    if(v==='hi')arr.sort(function(a,b){return price(b)-price(a)});
    if(v==='az')arr.sort(function(a,b){return name(a)<name(b)?-1:1});
    arr.forEach(function(c){grid.appendChild(c)});
  }
  function markType(v){document.querySelectorAll('.chip[data-f]').forEach(function(x){
    x.classList.toggle('on',x.getAttribute('data-f')===v);});}
  function markTeam(v){document.querySelectorAll('.chip[data-team]').forEach(function(x){
    x.classList.toggle('on',x.getAttribute('data-team')===v);});}
  function markStyle(v){document.querySelectorAll('.chip[data-st]').forEach(function(x){
    x.classList.toggle('on',x.getAttribute('data-st')===v);});}
  function hasOpt(sel,v){
    if(!sel)return true;
    for(var i=0;i<sel.options.length;i++){if(sel.options[i].value===v)return true;}
    return false;
  }
  function syncSel(){
    if(selType&&hasOpt(selType,typeFilter))selType.value=typeFilter;
    if(selTeam&&hasOpt(selTeam,teamFilter))selTeam.value=teamFilter;
    if(selStyle&&hasOpt(selStyle,styleFilter))selStyle.value=styleFilter;
    if(priceSel&&hasOpt(priceSel,priceFilter))priceSel.value=priceFilter;
  }
  if(q)q.addEventListener('input',apply);
  if(sort)sort.addEventListener('change',resort);
  if(selType)selType.addEventListener('change',function(){typeFilter=selType.value;markType(typeFilter);apply();});
  if(selTeam)selTeam.addEventListener('change',function(){teamFilter=selTeam.value;markTeam(teamFilter);apply();});
  if(selStyle)selStyle.addEventListener('change',function(){styleFilter=selStyle.value;markStyle(styleFilter);apply();});
  document.querySelectorAll('.chip[data-f]').forEach(function(b){
    b.addEventListener('click',function(){typeFilter=b.getAttribute('data-f');markType(typeFilter);syncSel();apply();});
  });
  document.querySelectorAll('.chip[data-team]').forEach(function(b){
    b.addEventListener('click',function(){teamFilter=b.getAttribute('data-team');markTeam(teamFilter);syncSel();apply();});
  });
  document.querySelectorAll('.chip[data-st]').forEach(function(b){
    b.addEventListener('click',function(){styleFilter=b.getAttribute('data-st');markStyle(styleFilter);syncSel();apply();});
  });
  if(priceSel)priceSel.addEventListener('change',function(){priceFilter=priceSel.value;apply();});
  // Collection switcher: a plain dropdown that navigates (collection pages).
  var selCol=document.getElementById('fCollection');
  if(selCol)selCol.addEventListener('change',function(){if(selCol.value)location.href=selCol.value;});
  // Clear all: back to the full grid.
  var clear=document.getElementById('clearFilters');
  if(clear)clear.addEventListener('click',function(){
    typeFilter='all';teamFilter='all';styleFilter='all';priceFilter='any';
    if(q)q.value=''; if(sort)sort.value='feat';
    markType('all');markTeam('all');markStyle('all');syncSel();resort();apply();
    if(q)q.focus();
  });
  // Deep links: /search/?q=... (header search + SearchAction), ?t=team,
  // ?g=garment, ?st=style (the landing quick-finder chips deep-link styles)
  var u=new URLSearchParams(location.search), tu=u.get('t'), gu=u.get('g'),
      su=u.get('st'), uq=u.get('q');
  if(gu&&hasOpt(selType,gu))typeFilter=gu;
  if(tu&&hasOpt(selTeam,tu))teamFilter=tu;
  if(su&&hasOpt(selStyle,su))styleFilter=su;
  if(uq&&q)q.value=uq;
  markType(typeFilter); markTeam(teamFilter); markStyle(styleFilter); syncSel(); apply();
})();

// ---------- global design search: live suggestions for every .gsearch ----------
// One shared index (assets/search-index.json) powers the header search on
// every page, the landing-page quick finder and the /search/ page input.
// Suggestions link straight to product pages; "See all results" and Enter
// land on /search/?q=... with the term pre-applied - the same URL the
// SearchAction schema advertises.
(function(){
  var inputs=[].slice.call(document.querySelectorAll('.gsearch'));
  if(!inputs.length)return;
  var ROOT=document.body.getAttribute('data-root')||'./';
  var DATA=null, pend=null;
  function load(){
    if(pend)return pend;
    pend=fetch(ROOT+'assets/search-index.json',{cache:'force-cache'})
      .then(function(r){return r.json()})
      .catch(function(){return null;});
    pend.then(function(d){if(Array.isArray(d))DATA=d;});
    return pend;
  }
  function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;');}
  function imgFor(i){return /^https?:/.test(i)?i:ROOT+i;}
  function allUrl(term){return ROOT+'search/?q='+encodeURIComponent(term);}
  // A creator page never sends its own shopper to a product page on this site.
  // Its search suggestions open the shop's product page for that design -
  // creator-tagged, in a new tab - exactly like the design cards do.
  var CRE=document.body.getAttribute('data-creator-page')||'';
  var TAG=CRE?('creator='+encodeURIComponent(CRE)+'&utm_source=creator'
              +'&utm_medium=referral&utm_campaign=creator-'+encodeURIComponent(CRE))
             :'';
  // A search result is a product card, so it opens the product page that
  // takes the order (row.s, built by store_href in src/build.py) rather than
  // this site's own /shop/ record. A creator locker keeps its own tag so the
  // order stays attributed to that creator.
  function shopHref(it){
    if(CRE&&it.b)return it.b+(it.b.indexOf('?')<0?'?':'&')+TAG;
    return it.s||it.b||'';
  }
  function matches(term){
    if(!DATA)return [];
    term=term.toLowerCase();
    var out=[];
    for(var i=0;i<DATA.length;i++){
      var it=DATA[i], n=it.n.toLowerCase(), s=0;
      if(n.indexOf(term)===0)s=3;
      else if(n.indexOf(term)>-1)s=2;
      else if((it.k||'').indexOf(term)>-1)s=1;
      if(s>0)out.push([s,it]);
    }
    out.sort(function(a,b){return b[0]-a[0]||a[1].p-b[1].p;});
    return out.slice(0,8).map(function(x){return x[1];});
  }
  function render(dd,term){
    var list=matches(term);
    var html='';
    for(var i=0;i<list.length;i++){
      var it=list[i], ext=shopHref(it);
      html+='<a class="gs-item" href="'+(ext||ROOT+it.u)+'" data-i="'+i+'"'
           +(ext?' target="_blank" rel="noopener noreferrer"':'')+'>'
           +'<img src="'+imgFor(it.i)+'" alt="" role="presentation" width="40" height="48" loading="lazy">'
           +'<span class="gs-txt"><span class="gs-n">'+esc(it.n)
           +(it.h?' <span class="gs-hot">Trending</span>':'')
           +'</span><span class="gs-m">'+esc(it.ts)+' \u00b7 '+esc(it.g)+' \u00b7 $'+it.p.toFixed(2)+'</span></span></a>';
    }
    html+='<a class="gs-all" href="'+allUrl(term)+'">See all results for \u201c'+esc(term)+'\u201d &rarr;</a>';
    dd.innerHTML=html; dd.hidden=false;
  }
  var pairs=[];
  inputs.forEach(function(inp){
    var wrap=inp.closest('.gs, .navsearch')||inp.parentElement;
    var dd=document.createElement('div');
    dd.className='gs-dd'; dd.hidden=true; dd.setAttribute('role','listbox');
    wrap.appendChild(dd);
    var active=0, pair=null;
    function items(){return [].slice.call(dd.querySelectorAll('.gs-item'));}
    function close(){dd.hidden=true;}
    function markActive(){items().forEach(function(el,i){el.classList.toggle('on',i===active);});}
    function open(){
      var term=inp.value.trim();
      if(term.length<2){close();return;}
      render(dd,term); active=0; markActive();
    }
    function pairClose(){pair&&pair.close();}
    pair={close:close};
    inp.addEventListener('input',open);
    inp.addEventListener('focus',function(){load(); if(inp.value.trim().length>=2)open();});
    inp.addEventListener('keydown',function(e){
      if(e.key==='Escape'){close();return;}
      if(dd.hidden)return;
      if(e.key==='ArrowDown'||e.key==='ArrowUp'){
        e.preventDefault();
        var n=items().length; if(!n)return;
        active=(active+(e.key==='ArrowDown'?1:n-1))%n; markActive();
      } else if(e.key==='Enter'){
        var it=items()[active];
        if(it){e.preventDefault();window.location.href=it.getAttribute('href');}
        else if(inp.value.trim()){e.preventDefault();window.location.href=allUrl(inp.value.trim());}
      }
    });
    inp.addEventListener('blur',function(){setTimeout(function(){dd.hidden=true;},150);});
    dd.addEventListener('mousedown',function(e){e.preventDefault();});
    pairs.push(pair);
  });
  document.addEventListener('mousedown',function(e){
    pairs.forEach(function(p){p.close();});
  });
  // "/" jumps to the header search from anywhere on the page (except while
  // the visitor is already typing in a field).
  document.addEventListener('keydown',function(e){
    if(e.key!=='/')return;
    var t=document.activeElement&&document.activeElement.tagName;
    if(t==='INPUT'||t==='TEXTAREA'||t==='SELECT')return;
    var h=document.querySelector('.navsearch .gsearch')||document.querySelector('.gsearch');
    if(h){e.preventDefault();h.focus();}
  });
  load();
})();

// ---------- quick view: peek at a design without leaving the grid ----------
// Every card carries a .qv button (sibling of the card link, never nested
// inside it). One shared modal is built once and refilled from the card's
// own DOM, so no product data is duplicated across the 127 cards. The CTA
// hands off to the full product landing page; Viralstyle handles checkout.
(function(){
  var qs=[].slice.call(document.querySelectorAll('.card .qv'));
  if(!qs.length)return;
  var modal=document.createElement('div');
  modal.className='qvmodal'; modal.hidden=true;
  modal.innerHTML='<div class="qv-overlay"></div>'
    +'<div class="qv-box" role="dialog" aria-modal="true" aria-label="Quick view">'
    +'<button class="qv-close" type="button" aria-label="Close quick view">&#10005;</button>'
    +'<div class="qv-imgs"><img class="qv-front" alt="" role="presentation" width="150" height="178">'
    +'<img class="qv-back" alt="" role="presentation" width="150" height="178"></div>'
    +'<div class="qv-info"><span class="qv-team"></span><h3 class="qv-name"></h3>'
    +'<span class="qv-meta"></span><span class="qv-price"></span>'
    +'<a class="btn block qv-cta" href="#">See the full design &rarr;</a>'
    +'<p class="muted qv-note">The design story, apparel styles, colours and sizing are on the product page. Orders are completed on the fulfilment partner.</p>'
    +'</div></div>';
  document.body.appendChild(modal);
  var closeBtn=modal.querySelector('.qv-close');
  function pretty(s){return (s||'').replace(/-/g,' ').replace(/\\b\\w/g,function(ch){return ch.toUpperCase();});}
  function open(card){
    var a=card.querySelector('a'), front=card.querySelector('.ph > img'),
        back=card.querySelector('.ph img.alt'),
        name=card.querySelector('h3'), meta=card.querySelector('.meta'),
        priceEl=card.querySelector('.price');
    if(!a||!front)return;
    var b=modal.querySelector('.qv-back');
    modal.querySelector('.qv-front').src=front.getAttribute('src');
    if(back){b.src=back.getAttribute('src');b.hidden=false;}else{b.hidden=true;}
    modal.querySelector('.qv-name').textContent=name?name.textContent:'';
    modal.querySelector('.qv-team').textContent=pretty(card.getAttribute('data-team'));
    modal.querySelector('.qv-meta').textContent=meta?meta.textContent:'';
    modal.querySelector('.qv-price').textContent=priceEl?priceEl.textContent:'';
    modal.querySelector('.qv-cta').href=a.getAttribute('href');
    modal.hidden=false;
    requestAnimationFrame(function(){modal.classList.add('on');});
    document.body.style.overflow='hidden';
    closeBtn.focus();
  }
  function close(){
    modal.classList.remove('on');
    setTimeout(function(){modal.hidden=true;},220);
    document.body.style.overflow='';
  }
  qs.forEach(function(b){
    b.addEventListener('click',function(e){
      e.preventDefault(); e.stopPropagation();
      open(b.closest('.card'));
    });
  });
  closeBtn.addEventListener('click',close);
  modal.querySelector('.qv-overlay').addEventListener('click',close);
  document.addEventListener('keydown',function(e){
    if(e.key==='Escape'&&!modal.hidden)close();
  });
})();

// ---------- copyable promo code (.gpromobar-code) ----------
// The code stays visible in the button whether or not this runs: the click
// only copies it and flips the small "Copy" chip for a moment. A denied or
// unavailable clipboard leaves the page untouched (and the code selectable).
// .gpromobar-status is a visually hidden live region, so the confirmation is
// announced without adding visible noise to the banner.
(function(){
  var buttons=[].slice.call(document.querySelectorAll('.gpromobar-code[data-copy-code]'));
  if(!buttons.length)return;
  var status=document.querySelector('.gpromobar-status');
  function copied(btn,code,ok){
    if(!ok)return;
    var chip=btn.querySelector('.gpromobar-copy');
    if(chip&&!btn.getAttribute('data-copy-label')){
      btn.setAttribute('data-copy-label',chip.textContent);
    }
    btn.classList.add('is-copied');
    if(chip)chip.textContent='Copied';
    if(status)status.textContent='Promo code '+code+' copied.';
    if(btn._copyTimer)clearTimeout(btn._copyTimer);
    btn._copyTimer=setTimeout(function(){
      btn.classList.remove('is-copied');
      if(chip)chip.textContent=btn.getAttribute('data-copy-label')||'Copy';
    },2200);
  }
  function fallback(btn,code){
    var t=document.createElement('textarea');
    t.value=code;
    t.setAttribute('readonly','');
    t.style.position='fixed';
    t.style.left='-9999px';
    document.body.appendChild(t);
    t.select();
    var ok=false;
    try{ok=document.execCommand('copy');}catch(e){}
    document.body.removeChild(t);
    copied(btn,code,ok);
  }
  buttons.forEach(function(btn){
    btn.addEventListener('click',function(){
      var code=btn.getAttribute('data-copy-code')||'';
      if(!code)return;
      if(navigator.clipboard&&navigator.clipboard.writeText){
        navigator.clipboard.writeText(code).then(function(){copied(btn,code,true);},
                                                 function(){fallback(btn,code);});
      }else{
        fallback(btn,code);
      }
    });
  });
})();

// ---------- creator apparel-style buttons (.gcategory-tile) ----------
// Bella's category buttons are real garment swaps over the collection grid,
// driven by the grid's data-apparel payload: per design, ONLY the garments her
// live Silent Touch store actually listed when it was captured (2026-10-12),
// each with that listing's own signed mockup and product page. One click
// therefore lands on all seven designs and never invents stock:
//   * a design that listed the chosen style swaps its mockup and both links
//     to that listing (attribution parameters included);
//   * a design that did NOT is removed from the grid - not greyed out. A
//     style filter shows exactly the designs sold in that style, so a t-shirt
//     is never shown as a tank top and no dead card dilutes the result. This
//     is the same rule the team collection pages already follow;
//   * the five t-shirt listings get a second row of buttons, hidden until
//     one of their styles is chosen.
// There is deliberately no live status line and no per-card badge: the swap
// itself, the pressed button and each design's own product page say
// everything the shopper needs. Clicking the active style again clears the selection
// and every card returns to its own mockup. Everything is scoped to this
// page: without the tiles, or without the grid payload, the block does
// nothing at all.
(function(){
  var row=document.querySelector('.gcategory-tiles'); if(!row)return;
  var tiles=[].slice.call(row.querySelectorAll('.gcategory-tile[data-gcat]'));
  if(!tiles.length)return;
  var grid=document.querySelector('.ggrid[data-apparel]'); if(!grid)return;
  var matrix; try{matrix=JSON.parse(grid.getAttribute('data-apparel')||'{}');}catch(e){return;}
  var cards=[].slice.call(grid.querySelectorAll('.gproduct[data-slug]'));
  if(!cards.length)return;
  var chips=[].slice.call(document.querySelectorAll('.gstyle-chip[data-gstyle]'));
  var chipRow=document.getElementById('gstyleRow');
  // A category tile means "this garment class". A locker whose designs list
  // SEVERAL styles inside one category (Crystal Marie's Browns locker: 24 tees
  // listed as "T-Shirt", 10 as "Classic Unisex T-shirt") opts in with
  // data-apparel-loose, so a tile swaps every design to whichever style that
  // design actually lists in the category - the exact-style chips stay exact.
  // A store-captured locker (Bella's Silent Touch) omits the flag and keeps
  // its documented exact-match behaviour.
  var loose=grid.getAttribute('data-apparel-loose')==='1';
  function name(el){var s=el.querySelector('.gstyle-name')||el.querySelector('span');return s?s.textContent.trim():'';}
  cards.forEach(function(card){
    var styles={}, byCat={}, groups=matrix[card.getAttribute('data-slug')]||{};
    Object.keys(groups).forEach(function(cat){
      var list=(groups[cat]||[]).filter(function(e){return e&&e.garment;});
      byCat[cat]=list;
      list.forEach(function(entry){
        if(!styles[entry.garment])styles[entry.garment]=entry;
      });
    });
    var img=card.querySelector('.gproduct-art img.main')||card.querySelector('.gproduct-art img');
    var back=card.querySelector('.gproduct-art img.alt');
    var links=[].slice.call(card.querySelectorAll('a[href]'));
    var metaLabel=card.querySelector('.gproduct-meta span');
    var metaPrice=card.querySelector('.gproduct-meta b');
    card._styles=styles;
    card._byCat=byCat;
    card._img=img;
    card._back=back;
    card._links=links;
    card._metaLabel=metaLabel;
    card._metaPrice=metaPrice;
    card._name=(card.querySelector('h3')||{}).textContent||'';
    card._src=img?img.getAttribute('src'):'';
    card._alt=img?img.getAttribute('alt'):'';
    card._backSrc=back?back.getAttribute('src'):'';
    card._href=links.length?links[0].getAttribute('href'):'';
    card._garment=metaLabel?metaLabel.textContent:'';
    card._price=metaPrice?metaPrice.textContent:'';
  });
  // ``exact`` records how the current choice was made: a style chip names ONE
  // garment ("Classic Unisex T-shirt"), so nothing else may fill its slot; a
  // category tile names a garment CLASS ("T-Shirts"), so each design may fall
  // back to whichever style it lists in that class. Without the distinction a
  // chip labelled "listed by 24 of 34 designs" would show all 34.
  var cat=null, garment=null, exact=false;
  function press(el,on){el.setAttribute('aria-pressed',on?'true':'false');}
  function restore(card){
    if(card._img){
      if(card._src)card._img.src=card._src;
      if(card._alt)card._img.alt=card._alt;
    }
    if(card._back){
      if(card._backSrc)card._back.src=card._backSrc;
      card._back.hidden=false;
    }
    if(card._href)card._links.forEach(function(a){a.href=card._href;});
    if(card._metaLabel)card._metaLabel.textContent=card._garment;
    if(card._metaPrice)card._metaPrice.textContent=card._price;
    card.classList.remove('is-swapped');
    card.hidden=false;
  }
  function apply(){
    cards.forEach(function(card){
      var entry=garment?(card._styles[garment]||null):null;
      // A category tile falls back to the design's own listing in that
      // category when the tile's default style is not one this design lists.
      // A style chip is exact: a design that did not list that cut is out.
      if(!entry&&cat&&loose&&!exact){
        var list=card._byCat[cat]||[];
        entry=list.length?list[0]:null;
      }
      if(entry){
        card.hidden=false;
        if(card._img){
          card._img.src=entry.image;
          card._img.alt=card._name+' design on a '+garment.toLowerCase();
        }
        if(card._back){
          if(entry.back){card._back.src=entry.back;card._back.hidden=false;}
          else{card._back.hidden=true;}
        }
        if(entry.url)card._links.forEach(function(a){a.href=entry.url;});
        if(card._metaLabel)card._metaLabel.textContent=entry.garment;
        if(card._metaPrice&&entry.price)card._metaPrice.textContent=entry.price;
        card.classList.add('is-swapped');
        return;
      }
      // No listing in the chosen style: the card leaves the grid. Greying it
      // out left the shopper looking at a design the filter cannot sell.
      restore(card);
      if(cat)card.hidden=true;
    });
    tiles.forEach(function(t){press(t,cat!==null&&t.getAttribute('data-gcat')===cat);});
    chips.forEach(function(c){press(c,garment!==null&&c.getAttribute('data-gstyle')===garment);});
    if(chipRow){
      chipRow.hidden=!(cat&&chips.some(function(c){
        return c.getAttribute('data-gcat')===cat;
      }));
    }
  }
  function choose(nextCat,nextGarment,nextExact){
    if(cat===nextCat&&garment===nextGarment){cat=null;garment=null;exact=false;}
    else{cat=nextCat;garment=nextGarment;exact=!!nextExact;}
    apply();
    if(!cat)return;
    try{
      var calm=window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      grid.scrollIntoView({behavior:calm?'auto':'smooth',block:'start'});
    }catch(e){}
  }
  tiles.forEach(function(t){
    t.addEventListener('click',function(){
      choose(t.getAttribute('data-gcat'),t.getAttribute('data-gstyle')||null,false);
    });
  });
  chips.forEach(function(c){
    c.addEventListener('click',function(){
      choose(c.getAttribute('data-gcat'),c.getAttribute('data-gstyle'),true);
    });
  });
})();
""".replace("__EMAIL__", CFG["email_b64"]).replace("__CONSENT_COPY__", consent_copy))


RELATIVISE = re.compile(r'(\s(?:href|src|data-src)=")(/(?!/)[^"]*)(")')
RELATIVISE_SRCSET = re.compile(r'(\ssrcset=")([^"]*)(")')


def split_url(url):
    """Split "/path/?q=1#frag" into ("/path/", "?q=1#frag").

    The query/fragment tail must survive relativising untouched, otherwise a
    directory link like "/collections/?q=browns" would have its trailing slash
    appended after the query string.
    """
    cut = len(url)
    for ch in "?#":
        i = url.find(ch)
        if i != -1:
            cut = min(cut, i)
    return url[:cut], url[cut:]


def relativise():
    """Rewrite root-absolute internal links to relative ones so the site works on
    GitHub Pages project URLs (user.github.io/repo/) and at a custom domain.

    Directory links keep their trailing slash ("../collections/") and are never
    expanded to "../collections/index.html". GitHub Pages serves both spellings
    with a 200 and does not redirect one to the other, so emitting the
    index.html form published a second crawlable URL for all 138 pages while
    <link rel="canonical"> pointed at the directory form. Googlebot only ever
    discovers URLs it can follow, so every internally-linked page was the
    non-canonical twin - Search Console reported the site as duplicates
    ("Alternate page with proper canonical tag" / "Duplicate without
    user-selected canonical") and split its ranking signals in half.

    Internal links now match abs_url()/the sitemap exactly, so a crawl finds one
    URL per page. The file:// build, which genuinely needs explicit index.html
    filenames because no server resolves directory indexes there, is produced
    separately by src/make_offline.py.
    """
    n = 0
    for base, _, files in os.walk(SITE):
        for f in files:
            if not f.endswith(".html"):
                continue
            fp = os.path.join(base, f)
            # 404.html is the one page whose served URL depth is unknown: the
            # host returns it for ANY missing path, at any depth. Relative
            # hrefs there resolve against the missing URL, not against the
            # file - so a relativised 404 links to
            # /shop/<dead-slug>/collections/ and loads
            # /shop/<dead-slug>/img/... , i.e. every link and image on the
            # page 404s (verified live on gridironlocker.store). It keeps
            # root-absolute URLs, which are correct at every depth on the
            # custom domain in src/config.json.
            if os.path.relpath(fp, SITE).replace(os.sep, "/") == "404.html":
                continue
            rel_dir = os.path.dirname(os.path.relpath(fp, SITE))
            depth = 0 if rel_dir in ("", ".") else len(rel_dir.split(os.sep))
            prefix = "./" if depth == 0 else "../" * depth

            def repl(m):
                pre, url, post = m.groups()
                path, tail = split_url(url)
                path = path.lstrip("/")
                # A basename with no dot is a page, not a file: canonicalise it
                # to the trailing-slash directory form ("/faq" -> "faq/").
                if path and "." not in os.path.basename(path.rstrip("/")):
                    path = path.rstrip("/") + "/"
                return pre + prefix + path + tail + post

            def repl_srcset(m):
                # srcset="URL [descriptor], ..." - rewrite each root-absolute
                # candidate URL (the homepage hero's responsive image used to
                # keep "/img/..." here, 404ing on project URLs / file://).
                pre, value, post = m.groups()
                out = []
                for chunk in value.split(","):
                    chunk = chunk.strip()
                    if not chunk:
                        continue
                    bits = chunk.split()
                    url = bits[0]
                    if url.startswith("/") and not url.startswith("//"):
                        path, tail = split_url(url)
                        url = prefix + path.lstrip("/") + tail
                    bits[0] = url
                    out.append(" ".join(bits))
                return pre + ", ".join(out) + post

            with open(fp, encoding="utf-8") as fh:
                t = fh.read()
            t = RELATIVISE.sub(repl, t)
            t = RELATIVISE_SRCSET.sub(repl_srcset, t)
            with open(fp, "w", encoding="utf-8") as fh:
                fh.write(t)
            n += 1
    return n


# Files that may be published under /marketing/ and /ops/. The dashboards are a
# deliberate product (they are noindex + robots-disallowed), but GitHub Pages
# serves EVERYTHING in the uploaded directory, so copying the whole tree also
# published .py source, run_daily.sh, the revenue and competitor playbooks,
# social-accounts.md with follower counts, and pinterest_feed.csv. robots.txt
# Disallow is not access control; an allowlist is. Dashboards keep the data
# files they fetch at runtime (.json) and their own assets.
PUBLISH_EXT = (".html", ".css", ".js", ".json", ".svg", ".png", ".jpg",
               ".jpeg", ".webp", ".ico")


def _copy_publishable(src_dir, dst_dir):
    if os.path.islink(dst_dir) or os.path.isfile(dst_dir):
        os.unlink(dst_dir)
    elif os.path.isdir(dst_dir):
        shutil.rmtree(dst_dir)
    n = 0
    for dp, _dn, fn in os.walk(src_dir):
        for f in fn:
            if not f.endswith(PUBLISH_EXT):
                continue
            rel = os.path.relpath(os.path.join(dp, f), src_dir)
            out = os.path.join(dst_dir, rel)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            shutil.copyfile(os.path.join(dp, f), out)
            n += 1
    return n


def sync_marketing():
    """Publish the marketing dashboards - and ONLY the dashboards.

    We copy real files (not a symlink) so the checked-in site/marketing folder
    is always a real directory that the Pages artifact can upload directly, and
    so a rebuild can never swap it for a symlink. Source (.py/.sh), prose
    playbooks (.md) and bulk-upload data (.csv) stay out of the public tree:
    see PUBLISH_EXT."""
    m_dir = os.path.join(ROOT, "marketing")
    s_m_dir = os.path.join(SITE, "marketing")
    if not os.path.exists(m_dir):
        return
    n = _copy_publishable(m_dir, s_m_dir)
    print(f"sync_marketing: published {n} dashboard files of "
          f"{sum(len(f) for _, _, f in os.walk(m_dir))} in marketing/ "
          f"(source/playbooks/csv withheld)")


def sync_ops():
    """Regenerate and publish the internal ops dashboards: ops/scout -> site/ops.

    Same pattern as sync_marketing(): each dashboard generator writes its
    ops/<name>/index.html from the live data files, then we copy the whole
    ops/ folder into the built site so GitHub Pages publishes /ops/*/.
    A regeneration failure for any one dashboard is non-fatal so the
    storefront rebuild never breaks because of a dashboard.
    """
    try:
        import scout
        scout.main()
    except Exception as e:
        print("ops/scout generation failed, keeping existing files:", e)
    try:
        import hq
        hq.main()
    except Exception as e:
        print("ops/hq generation failed, keeping existing files:", e)
    # The operator board reads len(build.ALL) but was only ever run by hand,
    # so site/ops/board/ published a stale design count (129) next to a
    # storefront built from 81. Regenerating it on every build makes it read
    # from the same catalogue as everything else.
    # Loaded by file path under a unique module name: ops/board/build.py
    # shares its basename with THIS file, and a plain import of "build" would
    # return the already-imported site builder instead of the board.
    try:
        import importlib.util
        _bspec = importlib.util.spec_from_file_location(
            "gl_ops_board", os.path.join(ROOT, "ops", "board", "build.py"))
        _bmod = importlib.util.module_from_spec(_bspec)
        _bspec.loader.exec_module(_bmod)
        _bmod.main()
    except Exception as e:
        print("ops/board generation failed, keeping existing files:", e)
    # SEO Engine dashboard — private ops view over the controlled-autonomy
    # SEO loop. Regenerated after the storefront is written so the audit
    # crawls the just-built site/ (same timing as scout/board which read the
    # live catalogue). Failures are non-fatal.
    try:
        import importlib.util as _ilu_seo
        # Refresh audit/decisions so the dashboard always reflects this build.
        # This keeps ops/seo live without needing a separate workflow step;
        # the files are also what `python3 -m seo_engine run` would produce.
        try:
            if ROOT not in sys.path:
                sys.path.insert(0, ROOT)
            from seo_engine.audit import run_audit as _seo_audit
            from seo_engine.decide import decide as _seo_decide
            from seo_engine.config import (
                ensure_seo_dirs as _seo_ensure,
                write_json as _seo_write,
                AUDIT_PATH as _seo_AP,
                DECISIONS_PATH as _seo_DP,
            )
            _audit = _seo_audit()
            _slim = dict(_audit)
            _slim.pop("pages", None)
            _seo_ensure()
            _seo_write(_seo_AP, _slim)
            _dec = _seo_decide(_audit)
            _seo_write(_seo_DP, _dec)
        except Exception as _e:
            print(f"seo_engine audit/decide refresh failed, keeping existing artefacts: {_e}")
        _seo_spec = _ilu_seo.spec_from_file_location(
            "gl_seo_dashboard", os.path.join(ROOT, "seo_engine", "dashboard.py")
        )
        _seo_mod = _ilu_seo.module_from_spec(_seo_spec)
        _seo_spec.loader.exec_module(_seo_mod)
        _seo_mod.main()
    except Exception as e:
        print(f"ops/seo generation failed, keeping existing files: {e}")
    o_dir = os.path.join(ROOT, "ops")
    s_o_dir = os.path.join(SITE, "ops")
    if not os.path.exists(o_dir):
        return
    # Same allowlist as sync_marketing: dashboards and their data, never the
    # .py generators or health_check source.
    n = _copy_publishable(o_dir, s_o_dir)
    print(f"sync_ops: published {n} dashboard files (source withheld)")


def save_published_manifest():
    """Record every product URL this build serves: live page or redirect stub.

    Written AFTER page_redirects() so retired_slugs() - which reads the
    previous run's manifest - has already decided this build's stubs. The
    file is committed with the site (refresh.yml uses `git add -A`), so the
    URL history survives re-crawls, migrations and rebuilds. Sorted by slug
    so a rebuild that changes nothing produces no manifest diff.
    """
    live = {it["slug"]: it["col"] for it in ALL}
    retired = retired_slugs()
    slugs = OrderedDict()
    for slug in sorted(set(retired) | set(live)):
        slugs[slug] = live.get(slug) or retired.get(slug)
    doc = ("Product URLs this repository has ever served, as slug -> collection "
           "key. Written by src/build.py on every run; do not edit by hand. "
           "retired_slugs() reads it so a slug that leaves the live catalogue "
           "gets a redirect stub instead of a 404 at its old path - the "
           "2026-09-20 GSC 'Not found (404)' report was 27 URLs that dropped "
           "without one.")
    path = os.path.join(ROOT, "data", "published.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(OrderedDict([("_doc", doc), ("slugs", slugs)]), fh, indent=2)
        fh.write("\n")
    return len(slugs)


def tidy_internal_pages():
    """Internal dashboards (/ops/, /marketing/) obey the site style rule:
    no em/en dashes and no underscores in VISIBLE text. Applied as a
    text-node-only pass so hrefs, ids, class names and script blocks keep
    their real identifiers (links and JS stay valid); raw data dumps show
    humanised keys on the page while the files on disk keep their real
    keys. Runs at publish time because the dashboards regenerate from live
    data every build, including connector status strings and source names
    that arrive with underscores and dashes."""
    import glob as _glob
    text_re = re.compile(r'>([^<>]+)<')
    splitter = re.compile(r'(<script\b.*?</script>|<style\b.*?</style>)', re.S)

    def _fix(m):
        t = m.group(1).replace('\u2014', ' - ').replace('\u2013', '-')
        t = t.replace('_', ' ')
        t = re.sub(r'\s+-\s+', ' - ', t)
        return f'>{t}<'

    paths = _glob.glob(os.path.join(SITE, 'ops', '**', '*.html'), recursive=True)
    paths += _glob.glob(os.path.join(SITE, 'marketing', '*.html'))
    for path in paths:
        with open(path, encoding='utf-8') as fh:
            page_html = fh.read()
        segs = splitter.split(page_html)
        for i in range(0, len(segs), 2):
            segs[i] = text_re.sub(_fix, segs[i])
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write(''.join(segs))


def main():
    page_home()
    page_collections_index()
    page_search()
    for k in ORDER:
        page_collection(k)
    for ckey in CREATORS:
        page_creator(ckey)
    for it in ALL:
        page_product(it)
    page_guides()
    page_week1_graphics()
    page_second_act_guide()
    page_michigan_vs_everybody()
    page_gift_guide()
    page_how_ordering()
    page_vibe_pages()
    page_football_gifts()
    page_team_gift_guides()
    page_custom_t_shirts()
    page_season()
    page_fti()
    page_drops()
    page_static()
    page_404()
    nr = page_redirects()
    np_ = save_published_manifest()
    assets()
    write(".nojekyll", "")
    sync_marketing()
    sync_ops()
    tidy_internal_pages()
    n = relativise()
    print(f"homepage team order (priority teams first): {', '.join(HOMEPAGE_ORDER)}")
    print(f"relative-linked {n} pages for GitHub Pages / offline")
    print(f"redirect stubs: {nr} retired product URLs -> closest active page")
    print(f"published manifest: {np_} product URLs remembered (live pages + stubs)")
    print(f"catalogue: {N_DESIGNS} designs across {N_COLLECTIONS} collections, "
          f"sizes {SIZE_RANGE}, Mayzing {sum(1 for i in ALL if i['partner'] == 'Mayzing')} / "
          f"Viralstyle {sum(1 for i in ALL if i['partner'] == 'Viralstyle')}")
    # audit: the garments the Bella buttons can swap to, straight from the
    # captured store matrix - N listings per garment, and which designs listed
    # nothing in a category at all (caps and hats today).
    cat_cov = {}
    for cre in CREATORS.values():
        catalog = cre.get("store_catalogue") or {}
        for product in catalog.get("products", []):
            for cat, rows in (product.get("apparel") or {}).items():
                for row in rows:
                    cat_cov.setdefault(cat, {}).setdefault(str(row.get("garment")), []).append(
                        str(product.get("slug")))
    if cat_cov:
        captured = ""
        for cre in CREATORS.values():
            catalog = cre.get("store_catalogue") or {}
            captured = captured or str(catalog.get("apparel_captured") or "")
        known = set(cat_cov)
        for cre in CREATORS.values():
            catalog = cre.get("store_catalogue") or {}
            known.update(str(cat) for cat in (catalog.get("apparel_styles") or {}))
        parts = []
        for cat in sorted(known):
            styles = ", ".join(f"{garment} x{len(slugs)}"
                               for garment, slugs in sorted(cat_cov.get(cat, {}).items()))
            parts.append(f"{cat}: {styles or 'no listings'}")
        print(f"apparel swaps (checked {captured}): " + " | ".join(parts))
    print(f"built {len(ALL)} products, {len(ORDER)} collections, {len(URLS)} urls")


if __name__ == "__main__":
    main()
