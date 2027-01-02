import json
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

    def test_supermarket_category_forces_old_scale_conversion(self):
        price, converted = fetch_prices.normalize_prices_sy_price(
            "2,000 ل.س", force_new_scale=True
        )

        self.assertTrue(converted)
        self.assertEqual(price, 200000)

    def test_energy_parser_maps_items_to_fuel_category(self):
        pairs = [
            ("بنزين 90", 18500),
            ("بنزين 95", 19500),
            ("مازوت", 15000),
            ("غاز", 160000),
            ("منازل (أقل من 300 ك.و.س)", 600),
            ("منازل (أكثر من 300 ك.و.س)", 1400),
        ]
        payload = ",".join(
            f'{{"children":"{label}","value":{value}}}' for label, value in pairs
        )
        html = (
            "<script>self.__next_f.push("
            + json.dumps([1, payload], ensure_ascii=False)
            + ")</script>"
        )

        items = fetch_prices._parse_sp_energy_items(html)

        self.assertEqual(len(items), len(pairs))
        self.assertTrue(all(item["c"] == "محروقات" for item in items))
        self.assertEqual(
            {item["n"]: item["p"] for item in items},
            {
                "بنزين 90": 18500,
                "بنزين 95": 19500,
                "مازوت": 15000,
                "غاز منزلي 10 كغ": 160000,
                "كهرباء منازل أقل من 300 ك.و.س": 600,
                "كهرباء منازل أكثر من 300 ك.و.س": 1400,
            },
        )

    def test_fallback_items_cover_bread_mate_and_telecom(self):
        items = []
        fetch_prices._ensure_fallback_items(items)
        by_name = {item["n"]: item for item in items}

        self.assertEqual(by_name["ربطة الخبز التمويني"]["p"], 4000)
        self.assertEqual(by_name["خبز سياحي"]["p"], 21300)
        self.assertEqual(by_name["خبز تنور سياحي حلب"]["p"], 7000)
        self.assertEqual(by_name["خارطة الخضراء متة 200 غ"]["p"], 16500)
        self.assertEqual(by_name["خارطة الخضراء متة 25 غ"]["p"], 2500)
        self.assertEqual(by_name["باقة سيريتل 15GB"]["p"], 87000)
        self.assertEqual(by_name["باقة سيريتل 30GB"]["p"], 133000)
        self.assertEqual(by_name["باقة سيريتل 100GB"]["p"], 200000)
        self.assertEqual(by_name["باقة MTN 3GB ساعية"]["p"], 3000)
        self.assertEqual(by_name["باقة MTN 5GB ساعية"]["p"], 4500)
        self.assertEqual(by_name["باقة MTN إضافية 1"]["p"], 48000)
        self.assertEqual(by_name["باقة MTN إضافية 2"]["p"], 84000)
        self.assertEqual(by_name["إنترنت منزلي ADSL"]["p"], 185800)
        self.assertEqual(by_name["إنترنت موبايل"]["p"], 21800)
        for name in (
            "باقة سيريتل 15GB", "باقة MTN 3GB ساعية",
            "إنترنت منزلي ADSL", "إنترنت موبايل",
        ):
            self.assertEqual(by_name[name]["c"], "خدمات واتصالات")


if __name__ == "__main__":
    unittest.main()
