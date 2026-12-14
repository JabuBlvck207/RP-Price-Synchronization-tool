"""Tests for file loading and column mapping."""

from pathlib import Path
import sys
import csv
import io
import pytest

import polars as pl
from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.engines.file_processor import FileProcessor
from app.engines.output_generator import OutputGenerationError
from app.engines.reconciler import ReconciliationEngine
from app.models.product import ProductRecord


def test_workbook_imports_products_from_each_matching_sheet():
    workbook = Workbook()
    first = workbook.active
    first.title = "Catalog A"
    first.append(["SKU", "Name", "Regular price"])
    first.append(["A-1", "Product A", "10.00"])
    second = workbook.create_sheet("Catalog B")
    second.append(["Product Code", "Description", "Price"])
    second.append(["B-1", "Product B", "20.00"])
    stream = io.BytesIO()
    workbook.save(stream)

    records = FileProcessor().process(stream.getvalue())

    assert [(record.sku, record.title) for record in records] == [
        ("A-1", "Product A"),
        ("B-1", "Product B"),
    ]


def test_workbook_keeps_product_sheet_with_partial_header_for_manual_mapping():
    workbook = Workbook()
    first = workbook.active
    first.title = "Recognized"
    first.append(["SKU", "Name", "Regular price"])
    first.append(["A-1", "Product A", "10.00"])
    second = workbook.create_sheet("Supplier additions")
    second.append(["SKU", "Item label", "Supplier value"])
    second.append(["B-1", "Product B", "20.00"])
    stream = io.BytesIO()
    workbook.save(stream)

    processor = FileProcessor()
    records = processor.process(
        stream.getvalue(),
        column_mapping={
            "Item label": "title",
            "Supplier value": "regular_price",
        },
    )

    assert [(record.sku, record.title, record.regular_price) for record in records] == [
        ("A-1", "Product A", 10.0),
        ("B-1", "Product B", 20.0),
    ]
    assert any("partial product header" in warning for warning in processor.last_warnings)
    preview_processor = FileProcessor()
    preview_processor.load_dataframe(stream.getvalue())
    assert any("partial product header" in warning for warning in preview_processor.last_warnings)


def test_parent_code_header_maps_to_parent_sku():
    record = FileProcessor(source="woobe").process(
        b"SKU,Name,Type,Parent Code,Regular price\nVAR-1,Variant,variation,PARENT-1,10\n"
    )[0]

    assert record.parent_sku == "PARENT-1"


def test_explicit_workbook_sheet_selection_still_limits_import():
    workbook = Workbook()
    workbook.active.title = "Catalog A"
    workbook.active.append(["SKU", "Name", "Regular price"])
    workbook.active.append(["A-1", "Product A", "10.00"])
    second = workbook.create_sheet("Catalog B")
    second.append(["SKU", "Name", "Regular price"])
    second.append(["B-1", "Product B", "20.00"])
    stream = io.BytesIO()
    workbook.save(stream)

    records = FileProcessor().process(stream.getvalue(), sheet_name="Catalog B")

    assert [record.sku for record in records] == ["B-1"]


def test_supplier_row_with_sku_and_missing_title_and_price_is_retained():
    records = FileProcessor(source="supplier").process(
        b"SKU,Name,Regular price\nSKU-100,,\n"
    )

    assert len(records) == 1
    assert records[0].sku == "SKU-100"
    assert records[0].attributes["flags"] == ["MISSING_PRICE"]


def test_numeric_identifier_and_status_cells_are_converted_to_strings():
    record = ProductRecord(
        source="supplier",
        row_index=1,
        product_id=123442,
        status=1,
    )

    assert record.product_id == "123442"
    assert record.status == "1"


def test_partial_mapping_completes_known_fields_and_preserves_source_columns():
    dataframe = pl.DataFrame(
        {
            "Product Code": ["ABC-123"],
            "Name": ["Test Boot"],
            "RRP": [100.0],
            "Offer Price": [90.0],
            "Type": ["simple"],
            "Supplier Note": ["keep this column"],
        }
    )

    record = FileProcessor().to_product_records(
        dataframe,
        column_mapping={"Name": "title"},
    )[0]

    assert record.sku == "ABC-123"
    assert record.title == "Test Boot"
    assert record.regular_price == 100.0
    assert record.sale_price == 90.0
    assert record.product_type == "simple"
    assert record.raw_data["Supplier Note"] == "keep this column"


def test_suggested_mapping_recognizes_required_headers():
    mapping = FileProcessor.suggest_column_mapping(
        ["Product Code", "Title", "Regular Price", "Sale Price", "Type"]
    )

    assert mapping == {
        "Product Code": "sku",
        "Title": "title",
        "Regular Price": "regular_price",
        "Sale Price": "sale_price",
        "Type": "product_type",
    }


def test_partial_mapping_updates_alias_price_columns_in_original_export(tmp_path):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    output_dir = tmp_path / "output"
    supplier_file.write_text(
        "Product Code,Name,RRP,Offer Price,Type\nABC-123,Test Boot,110,85,simple\n",
        encoding="utf-8",
    )
    woobe_file.write_text(
        "SKU,Name,RRP,Offer Price,Type,Custom\nABC-123,Test Boot,100,90,simple,retain\n",
        encoding="utf-8",
    )

    result = ReconciliationEngine(spot_check_rate=0).run(
        supplier_file,
        woobe_file,
        supplier_column_mapping={"Name": "title"},
        woobe_column_mapping={"Name": "title"},
        output_dir=output_dir,
    )

    assert not result.errors
    with (output_dir / "woocommerce_updated.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))

    assert float(rows[0]["RRP"]) == 110.0
    assert float(rows[0]["Offer Price"]) == 85.0
    assert rows[0]["Custom"] == "retain"
    assert float(rows[0]["New Price"]) == 110.0


def test_exact_sku_updates_price_cells_and_preserves_other_columns(tmp_path):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    output_dir = tmp_path / "output"
    supplier_file.write_text(
        "SKU,Name,Regular price,Sale price\n00123,Widget,12.5,4.0\n",
        encoding="utf-8",
    )
    woobe_file.write_text(
        "SKU,Name,Regular price,Sale price,Note\n00123,Widget,10.0,3.0,keep\n",
        encoding="utf-8",
    )

    result = ReconciliationEngine(spot_check_rate=0).run(
        supplier_file, woobe_file, output_dir=output_dir
    )

    assert result.stats.price_changed == 1
    assert result.stats.products_in_output == 1
    with (output_dir / "woocommerce_updated.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))

    assert rows == [{
        "SKU": "00123",
        "Name": "Widget",
        "Regular price": "12.5",
        "Sale price": "4.0",
        "Note": "keep",
        "New Price": "12.5",
    }]


def test_updated_report_new_price_is_blank_for_unchanged_products(tmp_path):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    output_dir = tmp_path / "output"
    supplier_file.write_text(
        "SKU,Name,Regular price\n00123,Widget,10.0\n", encoding="utf-8"
    )
    woobe_file.write_text(
        "SKU,Name,Regular price\n00123,Widget,10.0\n", encoding="utf-8"
    )

    ReconciliationEngine(spot_check_rate=0).run(
        supplier_file, woobe_file, output_dir=output_dir
    )

    with (output_dir / "woocommerce_updated.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert rows[0]["New Price"] == ""


def test_sale_price_only_change_updates_sale_price_cell(tmp_path):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    output_dir = tmp_path / "output"
    supplier_file.write_text(
        "SKU,Name,Regular price,Sale price\n00123,Widget,10.0,4.0\n",
        encoding="utf-8",
    )
    woobe_file.write_text(
        "SKU,Name,Regular price,Sale price,Note\n00123,Widget,10.0,3.0,keep\n",
        encoding="utf-8",
    )

    result = ReconciliationEngine(spot_check_rate=0).run(
        supplier_file, woobe_file, output_dir=output_dir
    )

    assert result.stats.price_changed == 1
    assert result.stats.products_in_output == 1
    with (output_dir / "woocommerce_updated.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert rows == [{
        "SKU": "00123",
        "Name": "Widget",
        "Regular price": "10.0",
        "Sale price": "4.0",
        "Note": "keep",
        "New Price": "10.0",
    }]


def test_missing_supplier_sale_price_clears_woobe_sale_price(tmp_path):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    output_dir = tmp_path / "output"
    supplier_file.write_text(
        "SKU,Name,Regular price,Sale price\n00123,Widget,10.0,\n",
        encoding="utf-8",
    )
    woobe_file.write_text(
        "SKU,Name,Regular price,Sale price,Note\n00123,Widget,10.0,3.0,keep\n",
        encoding="utf-8",
    )

    result = ReconciliationEngine(spot_check_rate=0).run(
        supplier_file, woobe_file, output_dir=output_dir
    )

    assert result.stats.price_changed == 1
    with (output_dir / "woocommerce_updated.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert rows == [{
        "SKU": "00123",
        "Name": "Widget",
        "Regular price": "10.0",
        "Sale price": "",
        "Note": "keep",
        "New Price": "10.0",
    }]


def test_exact_sku_price_jump_updates_export_automatically(tmp_path):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    output_dir = tmp_path / "output"
    supplier_file.write_text(
        "SKU,Name,Regular price,Sale price\n00123,Widget,50.0,45.0\n",
        encoding="utf-8",
    )
    woobe_file.write_text(
        "SKU,Name,Regular price,Sale price\n00123,Widget,10.0,9.0\n",
        encoding="utf-8",
    )
    engine = ReconciliationEngine(spot_check_rate=0)
    result = engine.run(supplier_file, woobe_file, output_dir=output_dir)
    woobe_records = FileProcessor(source="woobe").process(woobe_file)
    match = result.matches[0]
    assert match.status.value == "PRICE_CHANGED"
    assert match.price_change_type.value == "BOTH_PRICES_CHANGED"
    assert match.requires_review is False

    with (output_dir / "woocommerce_updated.csv").open(encoding="utf-8", newline="") as file:
        updated_row = next(csv.DictReader(file))
    assert updated_row["Regular price"] == "50.0"
    assert updated_row["Sale price"] == "45.0"
    assert updated_row["New Price"] == "50.0"


def test_exact_sku_sale_price_change_updates_export_automatically(tmp_path):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    output_dir = tmp_path / "approved"
    supplier_file.write_text(
        "SKU,Name,Regular price,Sale price,Size\nX-1,Widget,10,5,L\n",
        encoding="utf-8",
    )
    woobe_file.write_text(
        "SKU,Name,Regular price,Sale price,Size\nX-1,Widget,10,4,M\n",
        encoding="utf-8",
    )
    engine = ReconciliationEngine(spot_check_rate=0)
    result = engine.run(supplier_file, woobe_file)
    woobe_records = FileProcessor(source="woobe").process(woobe_file)
    match = result.matches[0]
    assert match.status.value == "PRICE_CHANGED"
    assert match.requires_review is False

    engine.output_generator.generate_all(result, output_dir, woobe_records)

    with (output_dir / "woocommerce_updated.csv").open(encoding="utf-8", newline="") as file:
        row = next(csv.DictReader(file))
    assert match.price_change_type.value == "SALE_PRICE_CHANGED"
    assert row["Regular price"] == "10"
    assert row["Sale price"] == "5.0"


def test_exact_parent_sku_update_propagates_prices_to_variations(tmp_path):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    output_dir = tmp_path / "output"
    supplier_file.write_text(
        "SKU,Name,Regular price,Sale price\nPARENT-1,Parent Product,20,\n",
        encoding="utf-8",
    )
    woobe_file.write_text(
        "SKU,Name,Type,Parent,Regular price,Sale price\n"
        "PARENT-1,Parent Product,variable,,10,\n"
        "VAR-1,Red Size Alpha,variation,parent-1,8,7\n"
        "PARENT-1-7,Green Size Beta,variation,,9,6\n"
        "PARENT-1-8,Blue Size Gamma,variation,,11,8\n",
        encoding="utf-8",
    )

    result = ReconciliationEngine(spot_check_rate=0).run(
        supplier_file, woobe_file, output_dir=output_dir
    )

    assert result.stats.price_changed == 1
    assert result.stats.products_in_output == 4
    with (output_dir / "woocommerce_updated.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert [(row["SKU"], row["Regular price"], row["Sale price"]) for row in rows] == [
        ("PARENT-1", "20.0", ""),
        ("VAR-1", "20.0", ""),
        ("PARENT-1-7", "20.0", ""),
        ("PARENT-1-8", "20.0", ""),
    ]


def test_missing_regular_price_column_raises_output_error(tmp_path):
    supplier_file = tmp_path / "supplier.csv"
    woobe_file = tmp_path / "woobe.csv"
    supplier_file.write_text(
        "SKU,Name,Regular price\n00123,Widget,12.5\n", encoding="utf-8"
    )
    woobe_file.write_text(
        "SKU,Name,Note\n00123,Widget,keep\n", encoding="utf-8"
    )

    with pytest.raises(OutputGenerationError, match="regular price column was not found"):
        ReconciliationEngine(spot_check_rate=0).run(
            supplier_file, woobe_file, output_dir=tmp_path / "output"
        )