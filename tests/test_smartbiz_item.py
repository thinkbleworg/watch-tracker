import unittest

from scrapers.smartbiz_item import item_detail, item_url


def variant(sku, **availability):
    return {"sku": sku, "variantAttributes": {
        "buyingOptions": {"singlePurchase": {"availability": availability}}
    }}


class ItemTests(unittest.TestCase):
    def test_commando_missing_count(self):
        sku = "2bf79c68-fa02-4f5e-8925-dfb1aa49af0d"
        item = variant(sku, inStock=False, isBuyable=False, isLimitedStock=False)
        self.assertEqual(item_detail({"variantsDetails": [item]}, sku)[:2], (False, None))
        self.assertEqual(item_url(48236, sku), f"https://api.smartbiz.in/stores/48236/v1/catalog/items/{sku}")

    def test_colours_and_reported_zero(self):
        white = variant("white", inStock=False, currentStock=0.0)
        blue = variant("blue", inStock=True, currentStock=12.0)
        family = {"variantsDetails": [blue, white]}
        self.assertEqual(item_detail(family, "white")[:2], (False, 0))
        self.assertEqual(item_detail(family, "blue")[:2], (True, 12))
        self.assertEqual(item_detail(family, "white")[2]["variantsDetails"], [white])

    def test_missing_and_duplicate_skus(self):
        row = variant("x", inStock=True)
        for variants in ([], [row, row], [variant("y", inStock=False)]):
            with self.subTest(variants=variants), self.assertRaises(ValueError):
                item_detail({"variantsDetails": variants}, "x")

    def test_ambiguous_availability(self):
        with self.assertRaises(ValueError):
            item_detail({"variantsDetails": [variant("x", isBuyable=True)]}, "x")

    def test_unreliable_counts(self):
        for q in (None, False, -1, 0, 2.5):
            row = variant("x", inStock=True, currentStock=q)
            self.assertEqual(item_detail({"variantsDetails": [row]}, "x")[:2], (True, None))
