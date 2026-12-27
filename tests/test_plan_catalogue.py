#!/usr/bin/env python3
"""Regression tests for CODEX-TASKS.md Task 1 (+ Task 2 pulse gate).

Task 1: there were two competing build_plan() implementations in marketing/,
the undocumented one in live_engine.py ran second and overwrote plan.json,
and both scored the stale Viralstyle crawl (data/products.json) instead of
the sellable catalogue. Measured damage at the time: 55 of 96 queue rows
pointed at designs with no published page, the top 3 of
commercial-brief.json were unpurchasable, and 8 of 24 drops linked nowhere.

These tests pin the delivered contract:

- exactly ONE build_plan() exists in marketing/ (in plan.py);
- the planner reads data/catalogue-live.json, never a crawl snapshot;
- every queue row, drop, pin, brief row and pulse row references a slug in
  the contract with site_published=true;
- discarded rows are reported (count + slugs + reason), never swallowed;
- marketing/live_engine.py no longer writes into data/ (the drops artefact
  moved to marketing/live_drops.json).

Generators run inside generator_sandbox() (tests/testutil.py) so a test run
can never rewrite the tracked artefacts in the real tree.
"""
import csv
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from testutil import generator_sandbox, read_json, run_generator  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_text(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


class SinglePlannerOnCatalogueContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._sandbox_cm = generator_sandbox()
        cls.sandbox = cls._sandbox_cm.__enter__()
        for script in ("plan.py", "live_engine.py",
                       "commercial_agent.py", "three_day_pulse.py"):
            run_generator(cls.sandbox, script)
        cls.plan = read_json(cls.sandbox / "marketing" / "plan.json")
        cls.drops = read_json(cls.sandbox / "marketing" / "live_drops.json")
        cls.brief = read_json(cls.sandbox / "marketing" / "commercial-brief.json")
        cls.pulse = read_json(cls.sandbox / "marketing" / "three-day-pulse.json")
        contract = read_json(cls.sandbox / "data" / "catalogue-live.json")
        cls.live_slugs = {
            p["slug"] for p in contract["products"] if p.get("site_published")
        }
        with open(os.path.join(ROOT, "src", "config.json"), encoding="utf-8") as fh:
            cls.domain = json.load(fh)["domain"].rstrip("/")

    @classmethod
    def tearDownClass(cls):
        cls._sandbox_cm.__exit__(None, None, None)

    # ---------------------------------------------------------- one planner
    def test_exactly_one_build_plan_in_marketing(self):
        hits = []
        marketing = os.path.join(ROOT, "marketing")
        for name in sorted(os.listdir(marketing)):
            if name.endswith(".py"):
                src = read_text(os.path.join("marketing", name))
                hits += [(name, src.count("def build_plan("))]
        total = sum(n for _name, n in hits)
        self.assertEqual(
            total, 1,
            f"expected exactly one build_plan() in marketing/, found {hits} - "
            "a second planner is how the queue started recommending "
            "unpurchasable designs (CODEX-TASKS.md Task 1)",
        )
        self.assertEqual(dict(hits)["plan.py"], 1)

    def test_planner_reads_contract_not_the_stale_crawl(self):
        plan_src = read_text(os.path.join("marketing", "plan.py"))
        self.assertIn("catalogue-live.json", plan_src)
        self.assertNotIn('"data" / "products.json"', plan_src)
        self.assertNotIn("products_live.json", plan_src)
        self.assertNotIn('"data" / "order.json"', plan_src)
        live_src = read_text(os.path.join("marketing", "live_engine.py"))
        self.assertNotIn("def build_plan", live_src)
        self.assertNotIn('"data" / "products.json"', live_src)
        # marketing writes only under marketing/ (AGENTS.md section 4.2)
        self.assertNotIn('"data" / "live_drops.json"', live_src)

    # ------------------------------------------------------------ the queue
    def test_queue_covers_exactly_the_sellable_catalogue(self):
        queue_slugs = [row["slug"] for row in self.plan["queue"]]
        self.assertEqual(
            set(queue_slugs), self.live_slugs,
            "queue must contain every sellable design and nothing else",
        )
        self.assertEqual(len(queue_slugs), len(set(queue_slugs)),
                         "one design -> exactly one queue row")

    def test_queue_urls_are_storefront_product_pages(self):
        for row in self.plan["queue"]:
            self.assertTrue(
                row["product_url"].startswith(f"{self.domain}/shop/"),
                f"{row['slug']}: {row['product_url']!r} is not a storefront URL",
            )

    def test_plan_reports_catalogue_discards(self):
        discarded = self.plan["meta"]["catalogue_discarded"]
        self.assertEqual(discarded["count"], len(discarded["drops"]))
        for drop in discarded["drops"]:
            self.assertNotIn(drop["slug"], self.live_slugs)
            self.assertTrue(drop["reason"])

    # ------------------------------------------------------- drops + pins
    def test_drops_are_all_sellable_and_discards_reported(self):
        for drop in self.drops["drops"]:
            self.assertIn(drop["slug"], self.live_slugs, drop["slug"])
            self.assertTrue(
                drop["url"].startswith(f"{self.domain}/shop/"), drop["url"]
            )
        self.assertIn("discarded", self.drops)
        discarded = self.drops["discarded"]
        self.assertEqual(discarded["count"], len(discarded["drops"]))
        for drop in discarded["drops"]:
            self.assertNotIn(drop["slug"], self.live_slugs)
            self.assertTrue(drop["reason"])

    def test_live_engine_no_longer_writes_into_data(self):
        # The drops artefact moved to marketing/live_drops.json; a run of
        # live_engine.py must not recreate data/live_drops.json.
        self.assertFalse(
            (self.sandbox / "data" / "live_drops.json").exists(),
            "live_engine.py wrote data/live_drops.json - marketing must "
            "write only under marketing/ (AGENTS.md section 4.2)",
        )

    def test_pinterest_feed_links_are_sellable_storefront_urls(self):
        pins_path = self.sandbox / "marketing" / "pinterest_feed.csv"
        with pins_path.open(encoding="utf-8") as fh:
            pins = list(csv.DictReader(fh))
        self.assertTrue(pins)
        for pin in pins:
            self.assertTrue(
                pin["link"].startswith(f"{self.domain}/shop/"), pin["link"]
            )
            slug = pin["link"].split("/shop/")[1].strip("/")
            self.assertIn(slug, self.live_slugs, slug)

    # ---------------------------------------------- Task 2: brief + pulse
    def test_commercial_top5_are_purchasable_storefront_rows(self):
        top5 = self.brief["top_5_products_today"]
        self.assertEqual(len(top5), 5)
        for row in top5:
            self.assertIn(row["slug"], self.live_slugs, row["slug"])
            for key in ("product_url", "url"):
                self.assertTrue(
                    row[key].startswith(f"{self.domain}/shop/"),
                    f"{row['slug']} {key}={row[key]!r}",
                )
        gate = self.brief["meta"]["catalogue_gate"]
        self.assertTrue(gate["live_slugs_validated"])
        self.assertEqual(gate["rejected_count"], len(gate["rejected"]))

    def test_pulse_rows_validated_against_catalogue(self):
        rows = [r for day in self.pulse["days"] for r in day["opportunities"]]
        self.assertTrue(rows)
        for row in rows:
            self.assertIn(row["slug"], self.live_slugs, row["slug"])
            self.assertTrue(
                row["product_url"].startswith(f"{self.domain}/shop/"),
                row["product_url"],
            )
        gate = self.pulse["meta"]["catalogue_gate"]
        self.assertEqual(gate["rejected_count"], len(gate["rejected"]))
        for rejected in gate["rejected"]:
            self.assertNotIn(rejected["slug"], self.live_slugs)
            self.assertTrue(rejected["reason"])


if __name__ == "__main__":
    unittest.main()
