"""Basic tests for the matching engine."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.product import ProductRecord
from app.engines.normalizer import ProductNormalizer
from app.engines.matcher import MatchingEngine


def _make_record(
    source, sku, title, brand=None, size=None, colour=None, price=None, row_index=1
):
    return ProductRecord(
        source=source,
        row_index=row_index,
        sku=sku,
        title=title,
        brand=brand,
        size=size,
        colour=colour,
        regular_price=price,
    )


def test_exact_sku_match():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine()

    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "ABC-123", "Test Boot", price=100.0)
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "ABC-123", "Test Boot Black", price=90.0)
    ])

    results = matcher.match_all(supplier, woobe)
    assert len(results) == 1
    assert results[0].match_type == "EXACT_SKU"
    assert results[0].confidence_score == 100.0
    assert results[0].status.value == "PRICE_CHANGED"


def test_price_jump_on_exact_sku_is_applied_automatically():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine(price_jump_percent=30.0)
    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "ABC-123", "Test Boot", price=200.0)
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "ABC-123", "Test Boot", price=100.0)
    ])

    result = matcher.match_all(supplier, woobe)[0]

    assert result.status.value == "PRICE_CHANGED"
    assert result.requires_review is False
    assert result.price_jump_exceeded is False


def test_duplicate_sku():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine()

    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "DUP-1", "Item A"),
        _make_record("supplier", "DUP-1", "Item A"),
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "DUP-1", "Item A"),
    ])

    results = matcher.match_all(supplier, woobe)
    assert all(r.status.value == "DUPLICATE_SKU" for r in results)


def test_duplicate_exact_woobe_skus_each_get_an_automatic_match():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine()
    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "55M-Y-7", "Widget", price=19.95)
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "55M-Y-7", "Widget", price=10, row_index=2),
        _make_record("woobe", "55M-Y-7", "Widget", price=12, row_index=3),
    ])

    results = matcher.match_all(supplier, woobe)

    assert len(results) == 2
    assert [result.woobe_product.row_index for result in results] == [2, 3]
    assert all(result.status.value == "PRICE_CHANGED" for result in results)
    assert all(result.requires_review is False for result in results)


def test_new_product():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine(fuzzy_threshold=90.0)  # stricter for this test

    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "BRAND-NEW", "Completely New Product XYZ-999"),
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "EXISTING", "Old Product ABC"),
    ])

    results = matcher.match_all(supplier, woobe)
    assert results[0].status.value == "NEW"


def test_exact_sku_method_ignores_name_only_and_fuzzy_sku_matches():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine(matching_method="EXACT_SKU")
    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "ABC-123", "Test Boot", price=100.0)
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "ABC-1234", "Test Boot", price=90.0)
    ])

    result = matcher.match_all(supplier, woobe)[0]
    assert result.match_type == "NONE"
    assert result.status.value == "NEW"


def test_exact_name_method_matches_identical_name_only():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine(matching_method="EXACT_NAME")
    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "SUP-1", "Test Boot", price=100.0)
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "WOO-1", "Test Boot", price=90.0)
    ])

    result = matcher.match_all(supplier, woobe)[0]
    assert result.match_type == "EXACT_NAME"
    assert result.status.value in {"PRICE_CHANGED", "UNCHANGED"}


def test_normalized_method_finds_normalized_name_match():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine(matching_method="NORMALIZED")
    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "SUP-1", "Test  Boot", price=100.0)
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "WOO-1", "test boot", price=90.0)
    ])

    result = matcher.match_all(supplier, woobe)[0]
    assert result.match_type in {"EXACT_NAME", "NAME_ATTRIBUTES", "FUZZY"}


def test_selected_exact_sku_does_not_fall_back_to_name_or_fuzzy_sku():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine()
    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "ABC-1234", "Same Widget", price=100.0)
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "ABC-123", "Same Widget", price=90.0)
    ])

    result = matcher.match_all(
        supplier, woobe, matching_methods=["EXACT_SKU"]
    )[0]

    assert result.status.value == "UNMATCHED"
    assert result.woobe_product is None
    assert result.matched_by is None


def test_selected_fuzzy_and_requires_fuzzy_sku_and_name():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine()
    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "ABC-1234", "Different Widget", price=100.0)
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "ABC-123", "Original Widget", price=90.0)
    ])

    result = matcher.match_all(
        supplier, woobe, matching_methods=["FUZZY_SKU_AND_NAME"]
    )[0]

    assert result.status.value == "UNMATCHED"
    assert result.woobe_product is None
    assert result.matched_by is None


def test_selected_fuzzy_or_name_accepts_name_only_match():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine()
    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "SUPPLIER-1", "Same Widget", price=100.0)
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "CATALOG-9", "Same Widget", price=90.0)
    ])

    result = matcher.match_all(
        supplier, woobe, matching_methods=["FUZZY_SKU_OR_NAME"]
    )[0]

    assert result.matched_by == "FUZZY_SKU_OR_NAME"
    assert result.woobe_product is woobe[0]


def test_selected_fuzzy_or_name_accepts_fuzzy_sku_only_match():
    normalizer = ProductNormalizer()
    matcher = MatchingEngine()
    supplier = normalizer.normalize_dataset([
        _make_record("supplier", "ABC-1234", "Different Widget", price=100.0)
    ])
    woobe = normalizer.normalize_dataset([
        _make_record("woobe", "ABC-123", "Original Widget", price=90.0)
    ])

    result = matcher.match_all(
        supplier, woobe, matching_methods=["FUZZY_SKU_OR_NAME"]
    )[0]

    assert result.matched_by == "FUZZY_SKU_OR_NAME"
    assert result.woobe_product is woobe[0]
    assert result.name_score < matcher.thresholds["medium"]


if __name__ == "__main__":
    test_exact_sku_match()
    test_duplicate_sku()
    test_new_product()
    print("All tests passed.")
