"""Generate output CSV files from a ReconciliationResult.

Specification v1.6, Section 8.

  * Every report is always written, with its header row, even when it is empty.
  * not_updated_products.csv lists every skipped or not updated product (FR-REC-11).
  * woocommerce_updated.csv keeps every original WOOBE column and row and
    changes only the prices of PRICE_CHANGED products (FR-OUT-01, FR-OUT-02),
    with a New Price column showing the supplier regular price for updated rows.
  * Every value is written as text, so leading zeros in SKUs and exact decimal
    prices are never altered.
  * Uses only the standard csv module: no dependency on a polars version.
  * One failing file does not stop the others. All failures are logged with
    their traceback and then raised together as one OutputGenerationError.
"""

from __future__ import annotations

import csv
import json
import logging
from dataclasses import asdict, is_dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Optional

from app.engines.file_processor import FileProcessor
from app.utils.normalization import find_parent_sku_by_prefix, normalize_sku

logger = logging.getLogger(__name__)

PRODUCT_COLUMNS = [
    "record_type", "sku", "product_id", "title", "brand", "size", "colour",
    "regular_price", "sale_price", "status", "row_index", "source",
]
MATCH_COLUMNS = [
    "supplier_sku", "supplier_title", "supplier_regular_price", "supplier_sale_price",
    "woobe_sku", "woobe_title", "woobe_regular_price", "woobe_sale_price",
    "supplier_row_index", "woobe_row_index",
    "match_type", "match_label", "sku_score", "name_score", "confidence_score", "confidence_class",
    "matched_by",
    "sku_condition", "name_condition", "status", "price_change_type",
    "price_jump_exceeded", "requires_review", "match_reasons", "conflict_reasons",
]
NOT_UPDATED_COLUMNS = [
    "side", "label", "reason_code", "reason", "sku", "title", "row_index", "final_confidence",
]
class OutputGenerationError(RuntimeError):
    """Raised after all files were attempted, when one or more could not be written."""


# ---------------------------------------------------------------- helpers
def _val(x: Any) -> Any:
    """Enum -> its value, anything else unchanged."""
    return getattr(x, "value", x) if x is not None else None


def _text(v: Any) -> str:
    """Convert any value to text without altering it. None becomes an empty cell."""
    v = _val(v)
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (float, Decimal)):
        try:
            return format(Decimal(str(v)), "f")  # never scientific notation
        except (InvalidOperation, ValueError):
            return str(v)
    if isinstance(v, (list, tuple, set)):
        return "; ".join(_text(i) for i in v)
    return str(v)


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    return getattr(obj, name, default) if obj is not None else default


def _find_column(keys: list[str], wanted: tuple[str, ...]) -> Optional[str]:
    lowered = {k.strip().lower(): k for k in keys}
    for w in wanted:
        if w in lowered:
            return lowered[w]
    return None


def _to_dict(obj: Any) -> dict[str, Any]:
    """Pydantic v2, Pydantic v1, dataclass or plain object -> dict."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if hasattr(obj, "dict"):
        return obj.dict()
    if is_dataclass(obj):
        return asdict(obj)
    return dict(vars(obj))


def _write_csv(path: Path, rows: list[dict[str, Any]], columns: list[str]) -> None:
    """Write a CSV with a fixed header. Empty reports still get their header row."""
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(columns)
        for r in rows:
            writer.writerow([_text(r.get(c)) for c in columns])


class OutputGenerator:
    """Writes the standard set of reconciliation output files."""

    # ------------------------------------------------------------- rows
    def _product_to_row(self, p: Any, record_type: str = "product") -> dict[str, Any]:
        return {
            "record_type": record_type,
            "sku": _attr(p, "sku"),
            "product_id": _attr(p, "product_id"),
            "title": _attr(p, "title"),
            "brand": _attr(p, "brand"),
            "size": _attr(p, "size"),
            "colour": _attr(p, "colour"),
            "regular_price": _attr(p, "regular_price"),
            "sale_price": _attr(p, "sale_price"),
            "status": _attr(p, "status"),
            "row_index": _attr(p, "row_index"),
            "source": _attr(p, "source"),
        }

    def _match_to_row(self, m: Any) -> dict[str, Any]:
        s = _attr(m, "supplier_product")
        w = _attr(m, "woobe_product")
        return {
            "supplier_sku": _attr(s, "sku"),
            "supplier_title": _attr(s, "title"),
            "supplier_regular_price": _attr(s, "regular_price"),
            "supplier_sale_price": _attr(s, "sale_price"),
            "woobe_sku": _attr(w, "sku"),
            "woobe_title": _attr(w, "title"),
            "woobe_regular_price": _attr(w, "regular_price"),
            "woobe_sale_price": _attr(w, "sale_price"),
            "supplier_row_index": _attr(s, "row_index"),
            "woobe_row_index": _attr(w, "row_index"),
            "match_type": _attr(m, "match_type"),
            "match_label": _attr(m, "match_label"),
            "sku_score": _attr(m, "sku_score"),
            "name_score": _attr(m, "name_score"),
            "confidence_score": _attr(m, "confidence_score"),  # final confidence (average)
            "confidence_class": _attr(m, "confidence_class"),
            "matched_by": _attr(m, "matched_by"),
            "sku_condition": _attr(m, "sku_condition"),
            "name_condition": _attr(m, "name_condition"),
            "status": _attr(m, "status"),
            "price_change_type": _attr(m, "price_change_type"),
            "price_jump_exceeded": _attr(m, "price_jump_exceeded", False),
            "requires_review": _attr(m, "requires_review", False),
            "match_reasons": _attr(m, "match_reasons") or [],
            "conflict_reasons": _attr(m, "conflict_reasons") or [],
        }

    @staticmethod
    def _not_updated_to_row(n: Any) -> dict[str, Any]:
        return {c: _attr(n, c) for c in NOT_UPDATED_COLUMNS}

    # ------------------------------------------------------ updated file
    def _build_updated_file(
        self,
        result: Any,
        records: Optional[list[Any]],
        column_mapping: Optional[dict[str, str]],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Return (rows, columns) for woocommerce_updated.csv."""
        updates: dict[Any, dict[str, Any]] = {}
        new_prices: dict[Any, Any] = {}
        parent_updates: dict[str, tuple[dict[str, Any], Any]] = {}
        explicitly_matched_variations: set[Any] = set()
        for match in _attr(result, "matches", []):
            woobe_product = _attr(match, "woobe_product")
            supplier_product = _attr(match, "supplier_product")
            status = _val(_attr(match, "status"))
            approved_review = status == "REVIEW_REQUIRED" and _attr(match, "approved") is True
            if woobe_product is None or supplier_product is None:
                continue
            if _attr(woobe_product, "parent_sku") or str(
                _attr(woobe_product, "product_type") or ""
            ).strip().lower() == "variation":
                explicitly_matched_variations.add(_attr(woobe_product, "row_index"))
            if status != "PRICE_CHANGED" and not approved_review:
                continue

            price_updates = {}
            for field in ("regular_price", "sale_price"):
                supplier_price = _attr(supplier_product, field)
                woobe_price = _attr(woobe_product, field)
                if supplier_price is None:
                    if field == "sale_price" and woobe_price is not None:
                        price_updates[field] = None
                    continue
                if woobe_price is not None and Decimal(str(supplier_price)) == Decimal(str(woobe_price)):
                    continue
                price_updates[field] = supplier_price
            if not price_updates:
                continue
            row_index = _attr(woobe_product, "row_index")
            updates[row_index] = price_updates
            new_prices[row_index] = _attr(supplier_product, "regular_price")
            parent_sku = normalize_sku(_attr(woobe_product, "sku"))
            if (
                parent_sku
                and _attr(match, "match_type") == "EXACT_SKU"
                and status == "PRICE_CHANGED"
            ):
                propagated_updates = dict(price_updates)
                propagated_updates["sale_price"] = _attr(supplier_product, "sale_price")
                parent_updates[parent_sku] = (
                    propagated_updates,
                    _attr(supplier_product, "regular_price"),
                )

        records = records or []
        for record in records:
            row_index = _attr(record, "row_index")
            parent_sku = normalize_sku(_attr(record, "parent_sku"))
            if (
                not parent_sku
                and str(_attr(record, "product_type") or "").strip().lower() == "variation"
            ):
                parent_sku = find_parent_sku_by_prefix(
                    _attr(record, "sku"), parent_updates
                )
            if (
                not parent_sku
                or parent_sku not in parent_updates
                or row_index in updates
                or row_index in explicitly_matched_variations
            ):
                continue
            parent_price_updates, new_price = parent_updates[parent_sku]
            variation_updates = {}
            for field in ("regular_price", "sale_price"):
                new_value = parent_price_updates.get(field)
                if field not in parent_price_updates:
                    continue
                old_value = _attr(record, field)
                if new_value is None:
                    if field == "sale_price" and old_value is not None:
                        variation_updates[field] = None
                elif old_value is None or Decimal(str(new_value)) != Decimal(str(old_value)):
                    variation_updates[field] = new_value
            if variation_updates:
                updates[row_index] = variation_updates
                new_prices[row_index] = new_price

        raw_rows = [dict(_attr(r, "raw_data") or {}) for r in records]
        # Union of all keys: raw_data leaves out empty cells, so the first row may lack a column.
        all_keys: list[str] = []
        for raw in raw_rows:
            for k in raw:
                if k not in all_keys:
                    all_keys.append(k)

        reg_col = None
        sale_col = None
        if all_keys:
            effective_mapping = FileProcessor.suggest_column_mapping(all_keys)
            for source_column, system_field in (column_mapping or {}).items():
                if system_field:
                    effective_mapping[source_column] = system_field
                else:
                    effective_mapping.pop(source_column, None)
            inverse = {field: col for col, field in effective_mapping.items()}
            reg_col = inverse.get("regular_price")
            sale_col = inverse.get("sale_price")
            if reg_col not in all_keys:   # mapping names a column the rows do not have
                reg_col = _find_column(all_keys, ("regular price", "regular_price", "price"))
            if sale_col not in all_keys:
                sale_col = _find_column(
                    all_keys,
                    ("sale price", "sale_price", "discount price", "promo price",
                     "special price", "offer price"),
                )
        if not reg_col or reg_col not in all_keys:
            raise ValueError(
                f"WOOBE regular price column was not found (columns seen: {all_keys[:15]})"
            )

        if sale_col is None and any("sale_price" in update for update in updates.values()):
            sale_col = "Sale price"

        rows: list[dict[str, Any]] = []
        for record, raw in zip(records, raw_rows):
            row_index = _attr(record, "row_index")
            price_updates = updates.get(row_index, {})
            if "regular_price" in price_updates:
                raw[reg_col] = price_updates["regular_price"]
            if "sale_price" in price_updates and sale_col is not None:
                raw[sale_col] = price_updates["sale_price"]
            raw["New Price"] = new_prices.get(row_index)
            rows.append(raw)

        columns = list(all_keys)
        for raw in rows:
            for key in raw:
                if key not in columns:
                    columns.append(key)
        return rows, columns

    # --------------------------------------------------------------- main
    def generate_all(
        self,
        result: Any,
        output_dir: str | Path,
        original_woobe_records: Optional[list[Any]] = None,
        woobe_column_mapping: Optional[dict[str, str]] = None,
    ) -> dict[str, Path]:
        """Generate all standard output files.

        Returns a dict of logical_name -> file_path. Raises OutputGenerationError
        (after trying every file) if any file could not be written.
        """
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        files: dict[str, Path] = {}
        failures: list[str] = []

        def attempt(key: str, filename: str, build: Callable[[Path], None]) -> None:
            path = out / filename
            try:
                build(path)
                files[key] = path
            except Exception as e:
                logger.exception("Could not write %s", filename)
                failures.append(f"{filename}: {type(e).__name__}: {e}")

        def product_file(key: str, filename: str, products: list[Any],
                         extra: Optional[list[Any]] = None) -> None:
            def build(path: Path) -> None:
                rows = [self._product_to_row(p) for p in (products or [])]
                rows += [self._product_to_row(p, "variation") for p in (extra or [])]
                _write_csv(path, rows, PRODUCT_COLUMNS)
            attempt(key, filename, build)

        def match_file(key: str, filename: str, matches: list[Any]) -> None:
            attempt(key, filename, lambda path: _write_csv(
                path, [self._match_to_row(m) for m in (matches or [])], MATCH_COLUMNS))

        product_file("new_products", "new_products.csv", _attr(result, "new_products", []))
        product_file("new_variations", "new_variations.csv", _attr(result, "new_variations", []))
        product_file("potentially_discontinued", "potentially_discontinued.csv",
                     _attr(result, "discontinued", []), extra=_attr(result, "discontinued_variations", []))
        match_file("price_changes", "price_changes.csv", _attr(result, "price_changes", []))
        product_file("unmatched_products", "unmatched_products.csv", _attr(result, "unmatched", []))
        product_file("duplicate_ids", "duplicate_ids.csv", _attr(result, "duplicates", []))
        match_file("review_required", "review_required.csv", _attr(result, "review_queue", []))
        match_file("spot_check_sample", "spot_check_sample.csv", _attr(result, "spot_check", []))
        match_file("reconciliation_report", "reconciliation_report.csv", _attr(result, "matches", []))

        woobe_row_indexes = {
            _attr(record, "row_index") for record in (original_woobe_records or [])
        }
        approved_supplier_rows = {
            _attr(supplier_product, "row_index")
            for match in _attr(result, "matches", [])
            for supplier_product in [_attr(match, "supplier_product")]
            for woobe_product in [_attr(match, "woobe_product")]
            if _val(_attr(match, "status")) == "REVIEW_REQUIRED"
            and _attr(match, "approved") is True
            and supplier_product is not None
            and woobe_product is not None
            and _attr(woobe_product, "row_index") in woobe_row_indexes
            and _attr(supplier_product, "regular_price") is not None
            and (
                _attr(woobe_product, "regular_price") is None
                or Decimal(str(_attr(supplier_product, "regular_price")))
                != Decimal(str(_attr(woobe_product, "regular_price")))
            )
        }
        not_updated = [
            item for item in _attr(result, "not_updated", [])
            if not (
                _attr(item, "side") == "supplier"
                and _attr(item, "row_index") in approved_supplier_rows
            )
        ]

        # Products not updated or skipped, each with a reason (FR-REC-08 to FR-REC-11)
        attempt("not_updated_products", "not_updated_products.csv", lambda path: _write_csv(
            path, [self._not_updated_to_row(n) for n in not_updated],
            NOT_UPDATED_COLUMNS))

        # Updated WooCommerce file: original columns and rows, prices changed only
        def build_updated(path: Path) -> None:
            rows, columns = self._build_updated_file(result, original_woobe_records, woobe_column_mapping)
            _write_csv(path, rows, columns)
        attempt("woocommerce_updated", "woocommerce_updated.csv", build_updated)

        # Stats summary. It holds job_id and processing time, so it differs between
        # runs: compare the CSV files, not this file, for the round-trip test.
        def build_stats(path: Path) -> None:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(_to_dict(result.stats), f, indent=2, default=str)
        attempt("stats", "reconciliation_stats.json", build_stats)

        if failures:
            raise OutputGenerationError("; ".join(failures))
        return files
