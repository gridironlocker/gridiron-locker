# GSC Page Indexing Review — 2026-12-02

Source: user-pasted Search Console "Page indexing" report (property
https://gridironlocker.store/), statuses through **Nov 27, 2026**. Every pasted
URL was checked against the live catalogue, `data/delisted.json` and
`data/fulfillment.json` hold list. URL-level lists for two buckets (404 and
Discovered) were not included in the paste — see "Needed from you".

## Verdict by bucket

| Bucket | Count | State | Verdict |
|---|---|---|---|
| Excluded by 'noindex' tag | 13 | Failed | **Healthy by design** — 11 hold + 2 delisted designs |
| Alternate page with proper canonical tag | 16 | Failed | **Healthy by design** — canonical consolidation working |
| Crawled - currently not indexed | 12 | Failed | **3 actionable** (2 live products + Dallas hub), 9 stale/stable |
| Blocked by robots.txt | 2 | Not Started | **Working as designed** — /search/ + /collections/?q= crawl-budget block |
| Not found (404) | 2 | Started | **Unidentified** — need the pages CSV (URLs not in the paste) |
| Discovered - currently not indexed | 80 | Started | Presumed retired stubs (designed); confirm via CSV |
| Duplicate, Google chose different canonical | 0 | **Passed** | Fixed in the Nov campaign — stays at zero |

### "New reasons prevent pages from being indexed" (Nov 16–19) = our fixes landing
`/search/` and `/collections/?q={search_term_string}` are now reported under
**Blocked by robots.txt** — that is exactly what the crawl-budget work (PR #244)
intended. The `{search_term_string}` URL is a fossil of the old SearchAction
template (documented in the robots.txt comment); it needs no fix and the
validation on it should not be run.

## Excluded by 'noindex' — all 13 verified as designed retirements

11 hold + 2 delisted, all carrying the retirement stub (noindex, no canonical):
bend-football-fans, sanders-the-next-level, whispered-go-browns,
limited-edition-lfg, limited-edition-cleveland, limited-edition-2024n2,
winter-hat-beanie-browns, cleveland-retro-vintage-classic-ohio-gif,
limited-edition-b-e-k-i-n-d, winter-hat-beanie-go-browns,
limited-edition-go-b-r-o-w-n-s (hold); limited-edition-tee-0-01-1,
limited-edition-m-fans-n26 (delisted). **No live product is noindex'd.**
Google re-crawling them (Nov dates) and keeping them excluded is the desired
end state. Ghost-demand note: tee-0-01-1 and qb19 carry real search demand —
they stay unlisted per the merchant decision until Mayzing re-listing.

## Alternate page with proper canonical tag — the machinery working

The five `/…/index.html` variants (home, 2026-season, size-guide, shipping,
cleveland-browns-shirts) carry self-clean-URL canonicals and the
canonical-cleanup 301s from PR #242. The eleven `/search/?…` URLs are pre-PR-244
crawls; after recrawl they move to "Blocked by robots.txt". Both outcomes are
the designed consolidation. **Cancel validation on this bucket** — it is a
permanent healthy state on any dual-URL site.

## Crawled - currently not indexed — the real work

| URL | Last crawl | Status | Action |
|---|---|---|---|
| /shop/limited-edition-grb31/ (Jordan Love 10 Hoodie) | Nov 21 | **LIVE** | Mechanicals verified clean (self-canonical, sitemap, 11 linking pages); Google-discretion thin/duplicate judgment. **Request indexing** in GSC. |
| /shop/limited-edition-grb16/ (WI Team Est 1919 Shirt) | Nov 17 | **LIVE** | Same verification (18 linking pages). **Request indexing** in GSC. |
| /dallas-cowboys-shirts/ | Sep 23 | **hub** | **FIXED THIS PASS** (below) |
| sitemap.xml | Sep 29 | stable | Normal — Google never indexes sitemaps |
| m-vs-all, 2024n2, valentine-v2, d-a-w-g-b-i-t-c, m-fans-n29, m-fans-n30, qb19 (+ .html variants) | Sep 6–12 | retired | Stale pre-stub-doctrine entries; they drain to noindex-excluded on recrawl |

### Dallas hub fix (seo-dalhub-20261202)
The hub sits at `/dallas-cowboys-shirts/` with 10 Cowboys designs but was
titled **"Dallas Vintage Sports Tees"** — no "Cowboys", no "shirts" — with a
119-character meta (below the 140–158 contract). Every sibling hub is
query-aligned; Dallas was the odd one out and the only hub Google has never
indexed. Changed via the sanctioned override mechanism:
- **Title:** `Dallas Cowboys Shirts & Apparel | Gridiron Locker` (49ch)
- **Meta:** `Dallas Cowboys shirts and apparel: 10 fan-made designs from $21.99, vintage and game-day styles. Printed on demand, sizes S-3XL, ships worldwide.` (145ch)

Also fixed a latent test bug this exposed: `test_hero_images_and_seo_preserved`
compared the raw title against the rendered (HTML-escaped) page, which would
fail for any approved override containing `&`. The pin is now escape-aware.

## Needed from you

1. **Page indexing CSV export** (Pages.csv for the current report) — the paste
   has no URL list for the **2× 404** and **80× Discovered** buckets. With the
   CSV I can add redirects/stubs for the 404s and confirm no live URL hides in
   Discovered. (Drop it like the previous batches in /tmp/arena-coding-uploads/.)
2. **Cancel validation** on "Alternate page with proper canonical tag" and
   "Excluded by 'noindex' tag" — both are healthy end states; their validations
   will keep reporting "Failed" forever because the pages belong there.
3. **Request indexing** (URL Inspection → Request Indexing) for
   `/dallas-cowboys-shirts/` after this deploys, and for
   `/shop/limited-edition-grb31/` + `/shop/limited-edition-grb16/`.
4. A **fresh Performance + Page indexing CSV export** also unblocks the
   re-measurements (GB title test window passed; the weak-CTR meta batch has
   been live ~3 weeks).

## What was deliberately NOT changed
- No live product metadata other than the Dallas hub (grb16/grb31 copy verified
  clean; churn without evidence would reset their evaluation).
- No stub/redirect behavior changes — the stub doctrine (noindex, no canonical)
  is exactly why the 13 exclusions are correct.
- The SearchAction schema stays (documented decision in robots.txt comment);
  the sitelinks searchbox is knowingly traded away for crawl budget.
