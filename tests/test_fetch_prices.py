import unittest

from scripts import fetch_prices


class FetchPricesValidationTests(unittest.TestCase):
    def test_jump_threshold_and_history_excludes_current_date(self):
        self.assertTrue(fetch_prices.evaluate_price_jump(150, 100)["ok"])
        self.assertFalse(fetch_prices.evaluate_price_jump(151, 100)["ok"])
        history = {
            "snapshots": [
                {"date": "2026-12-28", "rates": {"دمشق": {"price": 100}}},
                {"date": "2026-12-29", "rates": {"دمشق": {"price": 250}}},
            ]
        }

        reference = fetch_prices.get_latest_history_reference(
            history, "rates", "دمشق", exclude_date="2026-12-29"
        )

        self.assertEqual(reference["value"], 100)
        self.assertEqual(reference["date"], "2026-12-28")

    def test_rejected_item_keeps_stored_value_and_reports_reference(self):
        items = [{
            "n": "سكر", "c": "غذائيات", "p": 100, "old": 100,
            "buy": None, "unit": "كغ", "city": None,
        }]
        rejected = []

        accepted = fetch_prices._merge_item(
            items,
            {"n": "سكر", "c": "غذائيات", "p": 200, "old": 100, "city": None},
            "prices.sy",
            rejected=rejected,
        )

        self.assertFalse(accepted)
        self.assertEqual(items[0]["p"], 100)
        self.assertEqual(rejected[0]["reference"], 100)
        self.assertEqual(rejected[0]["change_pct"], 100)

    def test_source_staleness_counts_only_matching_successful_fetches(self):
        prices = {}
        result = fetch_prices.SourceResult(
            status="ok", items=[{"n": "سكر", "p": 100}]
        )
        results = {name: result for name in fetch_prices.SOURCE_NAMES}

        fetch_prices._update_sources_meta(prices, results, "2026-12-29T18:00:00+03:00")
        for minute in range(1, 4):
            fetch_prices._update_sources_meta(
                prices, results, f"2026-12-29T18:0{minute}:00+03:00"
            )
        for name in fetch_prices.SOURCE_NAMES:
            self.assertEqual(prices["sources_meta"][name]["status"], "stale")
            self.assertEqual(prices["sources_meta"][name]["stale_runs"], 3)

        failed_results = {
            name: fetch_prices.SourceResult(status="failed")
            for name in fetch_prices.SOURCE_NAMES
        }
        fetch_prices._update_sources_meta(
            prices, failed_results, "2026-12-29T18:04:00+03:00"
        )
        for name in fetch_prices.SOURCE_NAMES:
            self.assertEqual(prices["sources_meta"][name]["status"], "error")
            self.assertEqual(prices["sources_meta"][name]["stale_runs"], 3)

        changed_result = fetch_prices.SourceResult(
            status="ok", items=[{"n": "سكر", "p": 101}]
        )
        changed_results = {
            name: changed_result for name in fetch_prices.SOURCE_NAMES
        }
        fetch_prices._update_sources_meta(
            prices, changed_results, "2026-12-29T18:05:00+03:00"
        )
        for name in fetch_prices.SOURCE_NAMES:
            self.assertEqual(prices["sources_meta"][name]["status"], "ok")
            self.assertEqual(prices["sources_meta"][name]["stale_runs"], 0)

    def test_identifiers_are_unique_and_stable(self):
        items = [
            {"n": "سكر", "city": "دمشق"},
            {"n": "سكر", "city": "حلب"},
            {"n": "سكر", "city": "حلب"},
        ]
        rates = [{"city": city} for city in fetch_prices.CITIES]

        fetch_prices._ensure_identifiers(items, rates)
        original_item_ids = [item["id"] for item in items]
        original_item_slugs = [item["slug"] for item in items]
        fetch_prices._ensure_identifiers(items, rates)

        self.assertEqual(len(set(original_item_ids)), len(items))
        self.assertEqual(len(set(original_item_slugs)), len(items))
        self.assertEqual([item["id"] for item in items], original_item_ids)
        self.assertEqual([item["slug"] for item in items], original_item_slugs)
        self.assertEqual(len({rate["id"] for rate in rates}), len(rates))

    def test_source_hash_ignores_row_order(self):
        first = fetch_prices.SourceResult(
            status="ok", items=[{"n": "سكر", "p": 100}, {"n": "رز", "p": 200}]
        )
        second = fetch_prices.SourceResult(
            status="ok", items=[{"n": "رز", "p": 200}, {"n": "سكر", "p": 100}]
        )

        self.assertEqual(
            fetch_prices._source_payload_hash(first),
            fetch_prices._source_payload_hash(second),
        )


if __name__ == "__main__":
    unittest.main()
