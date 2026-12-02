#!/usr/bin/env python3
"""Regression coverage for source-based sitemap dates and URL quality."""
import datetime
import importlib.util
import os
import sys
import unittest
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = os.path.join(ROOT, "site")
sys.path.insert(0, os.path.join(ROOT, "src"))
import build  # noqa: E402


NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
IMAGE_NS = {"sm": NS["sm"], "image": "http://www.google.com/schemas/sitemap-image/1.1"}


def read_xml(name):
    with open(os.path.join(SITE, name), encoding="utf-8") as fh:
        return ET.fromstring(fh.read())


def sitemap_rows(name="sitemap.xml"):
    root = read_xml(name)
    return {
        node.findtext("sm:loc", "", NS): node.findtext("sm:lastmod", "", NS)
        for node in root.findall("sm:url", NS)
    }


class SitemapDates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = sitemap_rows()
        cls.image_rows = sitemap_rows("sitemap-images.xml")

    def test_lastmod_is_deterministic_without_source_changes(self):
        """Two evaluations of the same source state must be byte-for-byte equal."""
        first = {url: build.sitemap_lastmod(url) for url in self.rows}
        second = {url: build.sitemap_lastmod(url) for url in self.rows}
        self.assertEqual(first, second)
        self.assertEqual(first, self.rows)

    def test_product_dates_use_source_or_stable_fallback_not_today(self):
        today = build.TODAY
        product_rows = {u: d for u, d in self.rows.items() if "/shop/" in u}
        self.assertTrue(product_rows)
        # A verified per-record source date is allowed to equal the build date:
        # that is exactly what happens when a new supplier product is captured
        # and published on the same day. Products without such source metadata
        # must never inherit TODAY merely because the site was rebuilt.
        explicitly_dated = {
            build.DOMAIN + f"/shop/{slug}/"
            for source in build.MAYZING_SOURCES.values()
            for slug, record in source.items()
            if build.record_content_date(record)
        }
        self.assertTrue(
            all(value != today for url, value in product_rows.items()
                if url not in explicitly_dated),
            "product <lastmod> without source metadata must not be the build date")
        # These are source facts already present in the repository: a Browns
        # campaign was added on Sept 10, Mayzing captured the migrated catalogue
        # on Sept 12, and the newest Browns tee was captured on Sept 29.
        self.assertEqual(
            self.rows[build.DOMAIN + "/shop/limited-edition-no-fly-zone/"],
            "2026-09-10")
        self.assertEqual(
            self.rows[build.DOMAIN + "/shop/bryce-19/"],
            "2026-09-12")
        self.assertEqual(
            self.rows[build.DOMAIN + "/shop/cleveland-football-est-1946/"],
            "2026-09-29")
        # 2026-10-24: dawg-pound-cleveland-skyline was hidden on owner
        # request, so its URL is a redirect stub with no sitemap row; the
        # newest live capture is used here instead.
        self.assertEqual(
            self.rows[build.DOMAIN + "/shop/cleveland-victory-monday/"],
            "2026-10-14")
        self.assertNotIn(
            build.DOMAIN + "/shop/dawg-pound-cleveland-skyline/", self.rows)
        # 2026-10-06: Cleveland Skyline Dawg Pound was retired from the
        # collection (it now serves a redirect stub, so it has no sitemap row)
        # and six new Browns tees were captured.
        self.assertEqual(
            self.rows[build.DOMAIN + "/shop/cleveland-football/"],
            "2026-10-06")
        self.assertEqual(
            self.rows[build.DOMAIN + "/shop/limited-edition-grb5/"],
            build.SITEMAP_DATE_FALLBACK)

    def test_changing_one_product_source_date_changes_only_that_product(self):
        """A product date must not fan out to hubs or unrelated products."""
        target = build.DOMAIN + "/shop/limited-edition-grb5/"
        original = build.PRODUCT_LASTMODS[target.replace(build.DOMAIN, "")]
        before = {url: build.sitemap_lastmod(url) for url in self.rows}
        try:
            build.PRODUCT_LASTMODS[target.replace(build.DOMAIN, "")] = "2026-09-15"
            after = {url: build.sitemap_lastmod(url) for url in self.rows}
        finally:
            build.PRODUCT_LASTMODS[target.replace(build.DOMAIN, "")] = original
        changed = {url for url in before if before[url] != after[url]}
        self.assertEqual(changed, {target})
        self.assertEqual(after[target], "2026-09-15")

    def test_sitemap_has_valid_unique_canonical_directory_urls(self):
        # URL-count sentinel: update ONLY when the catalogue intentionally
        # grows/shrinks. 2026-09-30: 111 -> 113 after Dawg Pound Cleveland Skyline
        # and Cleveland Skyline Dawg Pound became the 24th and 25th Browns Mayzing products.
        # 2026-10-06: 113 -> 118 - Cleveland Skyline Dawg Pound retired (-1)
        # and six new Browns tees published (+6).
        # 2026-10-14: 119 -> 123 - four new Browns tees published (+4). The
        # 119 on disk at HEAD already sat one above the 118 sentinel (an
        # undocumented URL from the 2026-10-13 refresh); the +4 delta from
        # that on-disk count is exactly the four new product URLs.
        # 2026-10-22: 123 -> 122 - Viralstyle retired limited-edition-grb16 (-1).
        # 2026-10-24: 122 -> 123 - Crystal Marie's Browns collection page
        # (a creator page, not a product) joined the sitemap.
        # 2026-10-24: 123 -> 122 - dawg-pound-cleveland-skyline hidden on owner
        # request: the product page retires to a redirect stub (-1).
        # 2026-10-24: 122 -> 123 - Amber's Browns collection page (a creator
        # page, not a product) joined the sitemap.
        # 2026-10-24: 123 -> 124 - Laquala Royal's Browns collection page
        # (/laquala/) joined the sitemap.
        # 2026-10-24: 124 -> 125 - des❤️🐞's Browns collection page (/des/)
        # joined the sitemap (the page name carries emoji, the URL does not).
        # 2026-10-25: 125 -> 126 - Yvette's Browns collection page (/yvette/)
        # joined the sitemap.
        # 2026-10-25: 126 -> 127 - The Typical Browns Fan Show's collection page
        # (/thetypicalbrownsfanshow) joined the sitemap.
        # 2026-10-29: 127 -> 128 - /guides/michigan-second-act-shirts/ (the
        # Second Act editorial guide, seo_engine seed opportunity) joined the
        # sitemap.
        # 2026-10-29: 128 -> 130 - /how-ordering-works/ (trust page) and
        # /guides/football-fan-gift-guide-2026/ (seasonal gift landing)
        # joined the sitemap.
        # 2026-10-29: 130 -> 131 - /guides/michigan-vs-everybody-shirts/ (the
        # Vs Everybody editorial guide) joined the sitemap.
        # 2026-11-05: 131 -> 130 - limited-edition-grb25 retired (its
        # product page became a moved-page stub, 95 live designs).
        # 2026-11-08: 130 -> 132 - /funny-football-shirts/ and
        # /vintage-football-shirts/ (shoppable theme pages, competitor-gap
        # pass COMPETITOR-SEO-STRATEGY-2026-11-08.md).
        # 2026-11-08b: 132 -> 133 - /football-gifts/ (Phase 5 gift
        # collection landing, master execution pass).
        # 2026-11-08c: 133 -> 137 - four team gift guides under /guides/
        # (Phase 8 buyer-intent content, improvement pass).
        # 2026-11-09: 137 -> 136 - /search/ left the sitemap (internal
        # search utility: noindex + robots-blocked after the GSC crawl
        # report showed Googlebot burning budget on its parameter pages).
        # 2026-11-09b: 136 -> 137 - /custom-t-shirts/ (custom-design
        # service landing page, Merchant trends "custom t shirts" +2.4%).
        # 2026-12-02: 137 -> 139 - limited-edition-grb25 and
        # limited-edition-grb3 re-listed on Mayzing (hold -> live via the
        # sync workflow; their URLs return as live product pages).
        self.assertEqual(len(self.rows), 139)
        self.assertEqual(len(self.rows), len(set(self.rows)))
        for url, lastmod in self.rows.items():
            self.assertTrue(url.startswith(build.DOMAIN + "/"), url)
            self.assertFalse("?" in url or "#" in url, url)
            self.assertTrue(url.endswith("/"), url)
            self.assertNotIn("http://", url)
            self.assertNotIn("/404", url)
            self.assertRegex(lastmod, r"^\d{4}-\d{2}-\d{2}$")
            self.assertLessEqual(datetime.date.fromisoformat(lastmod), build.utc_today())

    def test_image_sitemap_matches_product_urls_and_dates(self):
        product_urls = {u for u in self.rows if "/shop/" in u}
        self.assertEqual(set(self.image_rows), product_urls)
        self.assertEqual(
            {u: self.image_rows[u] for u in product_urls},
            {u: self.rows[u] for u in product_urls})
        root = read_xml("sitemap-images.xml")
        for node in root.findall("sm:url", IMAGE_NS):
            images = node.findall("image:image/image:loc", IMAGE_NS)
            self.assertTrue(images)
            for image in images:
                self.assertTrue(image.text.startswith("https://"), image.text)


@unittest.skipUnless(importlib.util.find_spec("requests"),
                     "requests is optional for the stdlib sitemap tests")
class SearchConsoleDiagnostics(unittest.TestCase):
    def test_inspection_classification_is_conservative(self):
        import nudge_google  # noqa: E402
        self.assertEqual(
            nudge_google.classify_index_state("PASS", "Submitted and indexed"),
            "indexed")
        self.assertEqual(
            nudge_google.classify_index_state("NEUTRAL", "Discovered - currently not indexed"),
            "discovered_but_not_indexed")
        self.assertEqual(
            nudge_google.classify_index_state("NEUTRAL", "Crawled - currently not indexed"),
            "crawled_but_not_indexed")
        self.assertEqual(
            nudge_google.classify_index_state("NEUTRAL", "Some future Google wording"),
            "unknown")


if __name__ == "__main__":
    unittest.main(verbosity=2)
