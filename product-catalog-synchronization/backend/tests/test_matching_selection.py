import csv
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.engines.reconciler import ReconciliationEngine


METHODS = (
    "EXACT_SKU",
    "FUZZY_SKU_AND_NAME",
    "FUZZY_SKU_OR_NAME",
)


@pytest.mark.parametrize(
    "selected_methods",
    [
        ("EXACT_SKU",),
        ("FUZZY_SKU_AND_NAME",),
        ("FUZZY_SKU_OR_NAME",),
        ("EXACT_SKU", "FUZZY_SKU_AND_NAME"),
        ("EXACT_SKU", "FUZZY_SKU_OR_NAME"),
        ("FUZZY_SKU_AND_NAME", "FUZZY_SKU_OR_NAME"),
        METHODS,
    ],
)
def test_selected_matching_methods_filter_reports_and_updates(tmp_path, selected_methods):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    output_dir = tmp_path / "output"
    supplier_file.write_text(
        "SKU,Name,Regular price\n"
        "EX-100,Blue Widget,11\n"
        "FUZ-200AA,Red Widget New,21\n"
        "OTHER-1,Green Widget Premium,31\n",
        encoding="utf-8",
    )
    woobe_file.write_text(
        "SKU,Name,Regular price\n"
        "EX-100,Blue Widget,10\n"
        "FUZ-200,Red Widget,20\n"
        "CATALOG-1,Green Widget,30\n",
        encoding="utf-8",
    )

    result = ReconciliationEngine(spot_check_rate=0).run(
        supplier_file,
        woobe_file,
        output_dir=output_dir,
        matching_methods=list(selected_methods),
    )

    assert not result.errors
    expected_counts = {
        "EXACT_SKU": int("EXACT_SKU" in selected_methods),
        "FUZZY_SKU_AND_NAME": int("FUZZY_SKU_AND_NAME" in selected_methods),
        "FUZZY_SKU_OR_NAME": (
            1 + int("FUZZY_SKU_AND_NAME" not in selected_methods)
            if "FUZZY_SKU_OR_NAME" in selected_methods
            else 0
        ),
    }
    assert result.stats.exact_sku_matches == expected_counts["EXACT_SKU"]
    assert result.stats.fuzzy_sku_and_name_matches == expected_counts["FUZZY_SKU_AND_NAME"]
    assert result.stats.fuzzy_sku_or_name_matches == expected_counts["FUZZY_SKU_OR_NAME"]
    assert result.stats.potentially_discontinued == 0
    assert len(result.unmatched) == 3 - sum(expected_counts.values())
    assert result.stats.new_products == 0

    with (output_dir / "reconciliation_report.csv").open(encoding="utf-8", newline="") as file:
        report = list(csv.DictReader(file))
    included = {row["matched_by"] for row in report if row["matched_by"]}
    assert included == set(selected_methods)

    with (output_dir / "woocommerce_updated.csv").open(encoding="utf-8", newline="") as file:
        updates = list(csv.DictReader(file))
    updated_skus = {row["SKU"] for row in updates if row["New Price"]}
    expected_updated = set()
    if "EXACT_SKU" in selected_methods:
        expected_updated.add("EX-100")
    if "FUZZY_SKU_AND_NAME" in selected_methods or "FUZZY_SKU_OR_NAME" in selected_methods:
        expected_updated.add("FUZ-200")
    assert updated_skus == expected_updated
    assert result.stats.products_in_output == len(expected_updated)


def test_exact_sku_match_is_counted_once_when_all_methods_are_selected(tmp_path):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    supplier_file.write_text("SKU,Name,Regular price\nABC-123,Widget,12\n", encoding="utf-8")
    woobe_file.write_text("SKU,Name,Regular price\nABC-123,Widget,10\n", encoding="utf-8")

    result = ReconciliationEngine(spot_check_rate=0).run(
        supplier_file,
        woobe_file,
        matching_methods=list(METHODS),
    )

    assert result.stats.exact_sku_matches == 1
    assert result.stats.fuzzy_sku_and_name_matches == 0
    assert result.stats.fuzzy_sku_or_name_matches == 0
    assert len(result.price_changes) == 1


def test_empty_method_selection_is_rejected(tmp_path):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    supplier_file.write_text("SKU,Name,Regular price\nABC-123,Widget,12\n", encoding="utf-8")
    woobe_file.write_text("SKU,Name,Regular price\nABC-123,Widget,10\n", encoding="utf-8")

    with pytest.raises(ValueError, match="matching_methods"):
        ReconciliationEngine(spot_check_rate=0).run(
            supplier_file,
            woobe_file,
            matching_methods=[],
        )
