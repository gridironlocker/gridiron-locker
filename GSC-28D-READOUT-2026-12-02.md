# GSC 28-Day Read-out — 2026-12-02

Source: fresh Search Console Performance export (user, 2026-12-02).
Window: **Web (text-based), Last 28 days = Nov 03 – Nov 30, 2026**.
Imported via `seo_engine.import_gsc` (57 page rows, 88 query rows).

## Headline numbers

| | 3-month window (Sep 2 – Nov 6) | 28 days (Nov 3 – 30) | Read |
|---|---|---|---|
| Clicks | 29 (≈9.7/mo) | 12 | ≈ +24% pace |
| Impressions | 1,055 (≈352/mo) | 1,184 | **≈ +236% pace** |
| Within-window trend | — | impressions 292 → 861 (1st → 2nd half) | **~3× acceleration** |
| Devices | mobile 20/603 @11.4, desktop 8/442 @30 | mobile 11/584 @8.0, desktop 1/560 @28.3 | mobile carries CTR |

Search visibility is compounding: nearly triple the impression run-rate, and
impressions nearly tripled again inside the window itself.

## Title/meta test verdicts

### Home meta ("gridiron fan gear" front-load, seo-gsc3m-20261108) — **WINNER**
Home: **256 impr, 7 clk (58% of all site clicks), 2.7% CTR, pos 7.3** (now the
#2 page). Query "gridiron fan gear": 32 impr @11.0 → **103 impr @8.6** (now
page 1). Brand variants ("gridiron gear" @4.0, "grid iron fan gear" @10.3)
rank too. Keep; no further changes.

### Green Bay hub title test (seo-gbtitle-20261108) — **KEEP RUNNING**
132 impr @32.6 → **52 impr @18.3** (position +14 spots, impressions pace +35%),
still 0 clicks at hub level. Direction is right; CTR lags. Verdict due after
another 2–3 weeks — do not touch meanwhile.

### Michigan hub (seo-hubquery-20261108) — **KEEP, data polluted**
The `/michigan-wolverines-shirts/index.html` **variant still leaks 46 impr
@16.6** while the clean URL sits below the top-15 cutoff. Canonicals + the
canonical-cleanup 301s are in place; consolidation is slow on the current
host. No content change; see "Next actions".

### Cleveland hub — **CHANGED THIS PASS (seo-gsc28d-20261202)**
The site's biggest demand pool, and the clear problem: **479 impr (40% of the
site) at pos 29.5 with 0 clicks**. Head terms all page 3:

| Query | Impr | Pos |
|---|---|---|
| cleveland browns shirts | 50 | 32.4 |
| cleveland football gear | 45 | 43.8 |
| cleveland football shirts | 41 | 33.2 |
| cleveland browns t-shirts | 39 | 31.1 |
| browns shirts | 31 | 19.9 |

Meanwhile long-tail Cleveland queries already rank page 1 ("browns tshirt"
@1.5, "were the cleveland browns shirt" @1.0, "cleveland browns shirt near
me" @1.0, "cleveland browns shirt" @6.1) — the page is relevant, it lacks
authority on the heads, and its title "Cleveland Browns Fan Shirts" breaks
the exact phrase. New title (title test, measure 2–3 weeks):

**"Cleveland Browns Shirts & Apparel | Gridiron Locker"** — exact head phrase
first, matching the tested GB pattern and the Dallas hub fix. The Nov-8 meta
weave stays (its target query moved 44.6 → 33.2). One variable per test.

### doomsday-defense-tee meta (seo-gsc28d-20261202) — **CHANGED**
42 impr @5.6 (page 1!) with 0 clicks on a generated meta. Rebuilt 152ch with
the design phrase front-loaded, real price/sizes.

## Other signals
- **"gridiron cap locker"**: 5 clk / 19 impr / 26.3% CTR @2.0 — best CTR on
  the site, whatever the query means to searchers.
- **Dallas products at page 1 with 0 clicks** (dallas-football-vintage-athletic-
  style-f 44 impr @5.7 — already override-tuned Nov 8; doomsday 42 @5.6 — fixed
  this pass).
- Re-listed **grb3 already showing**: 13 impr @9.0 within days.
- Design-phrase queries rank well ("our coach is hotter than yours" @8.7,
  "victory monday green bay packers" @9.0, "jordan love flag" @11.9).

## Next actions
1. **Authority is the Cleveland bottleneck** (page-3 heads vs page-1 long-tail):
   the affiliate-roundup outreach from the competitor brief is the lever —
   nothing on-page moves a head term from 30 → 10 alone.
2. **Request indexing** for `/dallas-cowboys-shirts/` + grb31/grb16 (per
   GSC-INDEXING-REVIEW-2026-12-02.md) once the Dec-2 batch deploys.
3. **Page-indexing pages CSV** still needed (2× 404 + 80× Discovered URLs).
4. Re-measure Cleveland title + GB title + doomsday meta in 2–3 weeks (≈ Dec 20+).
5. Hosting note: if the site moved to a host that honors `_redirects`, the
   `/index.html` variants would consolidate instantly instead of via canonical.
