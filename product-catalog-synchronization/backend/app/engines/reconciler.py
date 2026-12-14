"""High-level Reconciliation Engine that orchestrates the full pipeline.

Changes from the previous version (see Specification v1.6, Sections 5.5 to 5.8):
  * Review has priority over every automatic outcome (a Medium or Low record
    can never be written to price_changes).
  * Every product that is not updated or is skipped is listed with a reason
    (FR-REC-08 to FR-REC-12).
  * Products with no SKU are never updated automatically (FR-REC-09).
  * WOOBE products are only marked potentially discontinued when it is safe.
  * Thresholds are four descending, configurable boundaries (FR-SCR-01).
  * A spot-check sample of automatically matched High records (FR-REV-12).
"""

from __future__ import annotations

import logging
import random
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.engines.file_processor import FileProcessor
from app.engines.normalizer import ProductNormalizer
from app.engines.matcher import MatchingEngine
from app.engines.output_generator import OutputGenerator
from app.models.product import (
    ReconciliationResult,
    ReconciliationStats,
    ProductStatus,
    MatchResult,
    NormalizedProduct,
    NotUpdatedItem,
)
from app.utils.normalization import find_parent_sku_by_prefix, normalize_sku

logger = logging.getLogger(__name__)

# Reason codes (Specification Section 5.8.1)
NO_SKU_WOOBE = "NO_SKU_WOOBE"
NO_SKU_SUPPLIER = "NO_SKU_SUPPLIER"
NOT_ON_SUPPLIER_LIST = "NOT_ON_SUPPLIER_LIST"
UNMATCHED_LOW_CONFIDENCE = "UNMATCHED_LOW_CONFIDENCE"
PRICE_MISSING_OR_INVALID = "PRICE_MISSING_OR_INVALID"
PRICE_JUMP_NOT_CONFIRMED = "PRICE_JUMP_NOT_CONFIRMED"
DUPLICATE_SKU = "DUPLICATE_SKU"
REVIEW_NOT_APPROVED = "REVIEW_NOT_APPROVED"

SKIPPED = "Skipped"
NOT_UPDATED = "Not updated"

DEFAULT_THRESHOLDS = {"very_high": 95.0, "high": 85.0, "medium": 70.0, "low": 50.0}

# Statuses that mean "matched and ready", before review rules are applied.
_AUTO_OK = (
    ProductStatus.PRICE_CHANGED,
    ProductStatus.UNCHANGED,
    ProductStatus.ACTIVE,
    ProductStatus.EXISTING,
)

MATCHING_METHODS = {
    "EXACT_SKU",
    "FUZZY_SKU_AND_NAME",
    "FUZZY_SKU_OR_NAME",
}


def _title(p: Any) -> str:
    return str(getattr(p, "title", None) or getattr(p, "name", None) or "")


def _sku(p: Any) -> Optional[str]:
    return getattr(p, "sku_normalized", None) or None


def _confidence(m: MatchResult) -> Optional[float]:
    """Final confidence (average of SKU score and Name score), if the matcher set it."""
    for attr in ("confidence_score", "final_confidence", "confidence", "score"):
        value = getattr(m, attr, None)
        if value is not None:
            return float(value)
    return None


def _is_variation(p: Any) -> bool:
    """A WOOBE variation has a parent SKU or the product type 'variation'."""
    if getattr(p, "parent_sku", None):
        return True
    ptype = getattr(p, "product_type", None)
    return str(getattr(ptype, "value", ptype) or "").strip().lower() == "variation"


def _price_missing(p: Any) -> bool:
    """True when the supplier regular price is blank. Adjust the attribute name if needed."""
    if not hasattr(p, "regular_price"):
        return False
    return getattr(p, "regular_price") is None


def _validate_thresholds(t: dict[str, float]) -> dict[str, float]:
    keys = ("very_high", "high", "medium", "low")
    if any(k not in t for k in keys):
        raise ValueError(f"thresholds must contain {keys}")
    values = [t[k] for k in keys]
    if values != sorted(values, reverse=True) or len(set(values)) != len(values):
        raise ValueError("threshold boundaries must descend (for example 95, 85, 70, 50)")
    return dict(t)


class ReconciliationEngine:
    """End-to-end reconciliation orchestrator for CSV / Excel files."""

    def __init__(
        self,
        thresholds: Optional[dict[str, float]] = None,
        fuzzy_threshold: Optional[float] = None,  # legacy, ignored
        spot_check_rate: float = 0.05,  # PLACEHOLDER until Q11 is answered
        trust_exact_sku: bool = True,   # identical SKU = "Exact match achieved", matched automatically
        matching_method: str = "NORMALIZED",
        # Legacy arguments: existing callers (API, background task) still pass these.
        auto_match_min_score: Optional[float] = None,  # becomes the High boundary
        review_min_score: Optional[float] = None,      # becomes the Low boundary
    ):
        if thresholds is None:
            thresholds = dict(DEFAULT_THRESHOLDS)
            if auto_match_min_score is not None:
                thresholds["high"] = float(auto_match_min_score)
                # Very high must stay above High
                thresholds["very_high"] = max(thresholds["very_high"], thresholds["high"] + 1.0)
            if review_min_score is not None:
                thresholds["low"] = float(review_min_score)
        self.thresholds = _validate_thresholds(thresholds)
        self.normalizer = ProductNormalizer()
        self.matcher = MatchingEngine(
            thresholds=self.thresholds, trust_exact_sku=trust_exact_sku,
            matching_method=matching_method,
        )
        self.output_generator = OutputGenerator()
        self.spot_check_rate = spot_check_rate

    # ------------------------------------------------------------------ run
    def run(
        self,
        supplier_file: str | Path,
        woobe_file: str | Path,
        supplier_column_mapping: Optional[dict[str, str]] = None,
        woobe_column_mapping: Optional[dict[str, str]] = None,
        job_id: Optional[str] = None,
        output_dir: Optional[str | Path] = None,
        matching_methods: Optional[list[str]] = None,
    ) -> ReconciliationResult:
        """Execute a full reconciliation run.

        job_id should be issued by the job service (task T-201) in the form
        SYNC-YYYY-NNNNN. The fallback below is temporary.
        """
        start = time.perf_counter()
        job_id = job_id or self._temporary_job_id()
        errors: list[str] = []
        warnings: list[str] = []

        # 1. Load files
        try:
            supplier_records = FileProcessor(source="supplier").process(
                supplier_file, column_mapping=supplier_column_mapping
            )
        except Exception as e:
            logger.exception("Failed to load supplier file %s", supplier_file)
            errors.append(f"Failed to load supplier file: {e}")
            return self._empty_result(job_id, errors)

        try:
            woobe_records = FileProcessor(source="woobe").process(
                woobe_file, column_mapping=woobe_column_mapping
            )
        except Exception as e:
            logger.exception("Failed to load WOOBE file %s", woobe_file)
            errors.append(f"Failed to load WOOBE file: {e}")
            return self._empty_result(job_id, errors)

        if not supplier_records:
            errors.append("Supplier file contains no product records")
        if not woobe_records:
            errors.append("WOOBE file contains no product records")
        if errors:
            return self._empty_result(job_id, errors)

        # 2. Normalize
        supplier_norm = self.normalizer.normalize_dataset(supplier_records)
        woobe_norm = self.normalizer.normalize_dataset(woobe_records)

        # 3. Match once using the existing priority cascade, then select which
        # of its prioritized results are included in this synchronization.
        if matching_methods is not None:
            invalid_methods = set(matching_methods) - MATCHING_METHODS
            if invalid_methods or not matching_methods:
                raise ValueError("matching_methods must contain one or more supported methods")

        all_matches = self.matcher.match_all(supplier_norm, woobe_norm)
        matches: list[MatchResult] = []
        excluded_woobe_ids: set[int] = set()
        excluded_woobe_skus: set[str] = set()
        for match in all_matches:
            matched_by = self._matching_method(match)
            if matched_by:
                match = match.model_copy(update={"matched_by": matched_by})
                if matching_methods is not None and matched_by not in matching_methods:
                    if match.woobe_product is not None:
                        excluded_woobe_ids.add(match.woobe_product.row_index)
                        excluded_sku = _sku(match.woobe_product)
                        if excluded_sku:
                            excluded_woobe_skus.add(excluded_sku)
                    match = match.model_copy(update={
                        "woobe_product": None,
                        "match_type": "NONE",
                        "matched_by": None,
                        "match_label": "No match found",
                        "confidence_score": 0.0,
                        "sku_score": None,
                        "name_score": None,
                        "sku_condition": None,
                        "name_condition": None,
                        "status": ProductStatus.UNMATCHED,
                        "requires_review": False,
                        "price_jump_exceeded": False,
                        "match_reasons": ["No selected matching method found a counterpart"],
                        "conflict_reasons": [],
                    })
            matches.append(match)

        # 4. Classify results. Order matters: the first rule that applies wins.
        new_products: list[NormalizedProduct] = []
        new_variations: list[NormalizedProduct] = []
        price_changes: list[MatchResult] = []
        review_queue: list[MatchResult] = []
        unmatched: list[NormalizedProduct] = []
        duplicates: list[NormalizedProduct] = []
        not_updated: list[NotUpdatedItem] = []
        auto_high: list[MatchResult] = []

        matched_woobe_skus: set[str] = set()
        matched_woobe_ids: set[int] = set()
        reported_woobe_ids: set[int] = set()  # already in the not-updated list

        for m in matches:
            sp = m.supplier_product
            wp = m.woobe_product
            conf = _confidence(m)

            # Remember which WOOBE products have a supplier counterpart,
            # whatever the outcome, so they are never marked discontinued.
            if wp is not None:
                if _sku(wp):
                    matched_woobe_skus.add(_sku(wp))
                matched_woobe_ids.add(wp.row_index)

            # a) Supplier row cannot be processed at all -> Skipped
            if not _sku(sp):
                not_updated.append(self._item(
                    "supplier", SKIPPED, NO_SKU_SUPPLIER, "Supplier row has no SKU", sp, conf))
                if wp is not None:
                    review_queue.append(m)  # a reviewer may still match it by hand
                continue
            if _price_missing(sp):
                not_updated.append(self._item(
                    "supplier", SKIPPED, PRICE_MISSING_OR_INVALID,
                    "Supplier price is blank or invalid", sp, conf))
                continue

            # b) Duplicate SKU
            if m.status == ProductStatus.DUPLICATE_SKU:
                duplicates.append(sp)
                not_updated.append(self._item(
                    "supplier", NOT_UPDATED, DUPLICATE_SKU,
                    "Duplicate SKU (the same SKU on more than one product)", sp, conf))
                continue

            # c) WOOBE product has no SKU -> never updated automatically
            if wp is not None and not _sku(wp):
                review_queue.append(m)
                reported_woobe_ids.add(wp.row_index)
                not_updated.append(self._item(
                    "woobe", NOT_UPDATED, NO_SKU_WOOBE, "Product has no SKU", wp, conf))
                continue

            # d) Needs a person (Medium and Low, price jump, or flagged by the matcher)
            below_auto = (
                conf is not None
                and self.thresholds["low"] <= conf < self.thresholds["high"]
                and m.status != ProductStatus.UNMATCHED
                and not (m.match_type == "EXACT_SKU" and m.sku_condition == "AND")
            )
            jump = bool(getattr(m, "price_jump_exceeded", False))
            if m.requires_review or m.status == ProductStatus.REVIEW_REQUIRED or below_auto or jump:
                review_queue.append(m)
                if jump:
                    not_updated.append(self._item(
                        "supplier", NOT_UPDATED, PRICE_JUMP_NOT_CONFIRMED,
                        "Price jump is above the guard percentage", sp, conf))
                else:
                    not_updated.append(self._item(
                        "supplier", NOT_UPDATED, REVIEW_NOT_APPROVED,
                        "Match not approved (review pending or rejected)", sp, conf))
                continue

            # e) Very low confidence or no match -> unmatched, no review needed
            if m.status == ProductStatus.UNMATCHED:
                unmatched.append(sp)
                pct = f"{conf:.0f} percent" if conf is not None else "no candidate"
                not_updated.append(self._item(
                    "supplier", NOT_UPDATED, UNMATCHED_LOW_CONFIDENCE,
                    f"Unmatched: confidence {pct} (Very low)", sp, conf))
                continue

            # f) Automatic outcomes
            if m.status == ProductStatus.NEW:
                new_products.append(sp)
            elif m.status == ProductStatus.NEW_VARIATION:
                new_variations.append(sp)
            elif m.status == ProductStatus.PRICE_CHANGED:
                price_changes.append(m)

            if (
                m.status in _AUTO_OK
                and conf is not None
                and self.thresholds["high"] <= conf < self.thresholds["very_high"]
            ):
                auto_high.append(m)

        # 5. Potentially discontinued: in WOOBE, no supplier counterpart.
        discontinued: list[NormalizedProduct] = []
        discontinued_variations: list[NormalizedProduct] = []
        duplicate_woobe_skus = self._duplicate_skus(woobe_norm)
        for p in woobe_norm:
            if (
                p.row_index in matched_woobe_ids
                or p.row_index in reported_woobe_ids
                or p.row_index in excluded_woobe_ids
            ):
                continue
            if _sku(p) and (_sku(p) in matched_woobe_skus or _sku(p) in excluded_woobe_skus):
                continue
            if not _sku(p):
                not_updated.append(self._item(
                    "woobe", NOT_UPDATED, NO_SKU_WOOBE, "Product has no SKU", p, None))
                continue
            if _sku(p) in duplicate_woobe_skus:
                not_updated.append(self._item(
                    "woobe", NOT_UPDATED, DUPLICATE_SKU,
                    "Duplicate SKU (the same SKU on more than one product)", p, None))
                continue
            (discontinued_variations if _is_variation(p) else discontinued).append(p)
            not_updated.append(self._item(
                "woobe", NOT_UPDATED, NOT_ON_SUPPLIER_LIST,
                "Not found on the supplier list", p, None))

        # 6. Spot-check sample of automatic High matches (FR-REV-12).
        #    Seeded by job_id so the same job always gives the same sample.
        spot_check: list[MatchResult] = []
        if auto_high and self.spot_check_rate > 0:
            k = max(1, round(len(auto_high) * self.spot_check_rate))
            spot_check = random.Random(job_id).sample(auto_high, min(k, len(auto_high)))

        skipped_count = sum(1 for n in not_updated if n.label == SKIPPED)
        if skipped_count:
            warnings.append(f"{skipped_count} supplier row(s) were skipped. See the Not updated list.")

        # 7. Statistics
        elapsed = time.perf_counter() - start
        stats = ReconciliationStats(
            supplier_products=len(supplier_norm),
            woobe_products=len(woobe_norm),
            existing=sum(1 for m in matches if m.status in _AUTO_OK),
            unchanged=sum(1 for m in matches if m.status == ProductStatus.UNCHANGED),
            price_changed=len(price_changes),
            regular_price_changed=self._count_type(
                price_changes, ("REGULAR_PRICE_CHANGED", "BOTH_PRICES_CHANGED")),
            sale_price_changed=self._count_type(
                price_changes, ("SALE_PRICE_CHANGED", "BOTH_PRICES_CHANGED")),
            both_prices_changed=self._count_type(price_changes, ("BOTH_PRICES_CHANGED",)),
            new_products=len(new_products),
            new_variations=len(new_variations),
            potentially_discontinued=len(discontinued),
            potentially_discontinued_variations=len(discontinued_variations),
            unmatched=len(unmatched),
            exact_sku_matches=sum(1 for m in matches if m.matched_by == "EXACT_SKU"),
            fuzzy_sku_and_name_matches=sum(
                1 for m in matches if m.matched_by == "FUZZY_SKU_AND_NAME"
            ),
            fuzzy_sku_or_name_matches=sum(
                1 for m in matches if m.matched_by == "FUZZY_SKU_OR_NAME"
            ),
            conflicting_matches=sum(
                1 for m in matches if m.conflict_reasons or m.status == ProductStatus.DUPLICATE_SKU
            ),
            products_in_output=self._products_in_output(price_changes, matches, woobe_records),
            duplicate_skus=len(duplicates),
            review_required=len(review_queue),
            not_updated=len(not_updated) - skipped_count,
            skipped=skipped_count,
            spot_check=len(spot_check),
            processing_time_seconds=round(elapsed, 3),
            job_id=job_id,
        )

        result = ReconciliationResult(
            job_id=job_id,
            stats=stats,
            matches=matches,
            new_products=new_products,
            new_variations=new_variations,
            discontinued=discontinued,
            discontinued_variations=discontinued_variations,
            unmatched=unmatched,
            duplicates=duplicates,
            review_queue=review_queue,
            price_changes=price_changes,
            not_updated=not_updated,
            spot_check=spot_check,
            errors=errors,
            warnings=warnings,
        )

        # 8. Optionally generate output files (also writes not_updated_products.csv)
        if output_dir:
            self.output_generator.generate_all(
                result, output_dir, woobe_records, woobe_column_mapping
            )

        return result

    # ------------------------------------------------------------- helpers
    def _matching_method(self, match: MatchResult) -> Optional[str]:
        if match.woobe_product is None or match.match_label == "No match found":
            return None
        if match.sku_condition == "AND":
            return "EXACT_SKU"

        medium = self.thresholds["medium"]
        sku_matches = match.sku_score is not None and match.sku_score >= medium
        name_matches = match.name_score is not None and match.name_score >= medium
        if sku_matches and name_matches:
            return "FUZZY_SKU_AND_NAME"
        if sku_matches or name_matches:
            return "FUZZY_SKU_OR_NAME"
        return None

    @staticmethod
    def _temporary_job_id() -> str:
        year = datetime.now(timezone.utc).year
        return f"SYNC-{year}-{uuid.uuid4().int % 100000:05d}"

    @staticmethod
    def _item(side: str, label: str, code: str, reason: str, product: Any,
              conf: Optional[float]) -> NotUpdatedItem:
        title = _title(product)
        return NotUpdatedItem(
            side=side,
            label=label,
            reason_code=code,
            reason=f"{title}: {reason}" if title else reason,
            sku=getattr(product, "sku", None) or _sku(product),
            title=title,
            row_index=getattr(product, "row_index", None),
            final_confidence=conf,
        )

    @staticmethod
    def _duplicate_skus(products: list[NormalizedProduct]) -> set[str]:
        seen: set[str] = set()
        dups: set[str] = set()
        for p in products:
            s = _sku(p)
            if not s:
                continue
            (dups if s in seen else seen).add(s)
        return dups

    @staticmethod
    def _count_type(changes: list[MatchResult], kinds: tuple[str, ...]) -> int:
        total = 0
        for m in changes:
            t = getattr(m, "price_change_type", None)
            if t is not None and getattr(t, "value", t) in kinds:
                total += 1
        return total

    @staticmethod
    def _products_in_output(
        price_changes: list[MatchResult],
        matches: list[MatchResult],
        woobe_records: list[Any],
    ) -> int:
        updated_rows = {
            match.woobe_product.row_index
            for match in price_changes
            if match.woobe_product is not None
        }
        parent_updates = {
            normalize_sku(match.woobe_product.sku): match.supplier_product
            for match in price_changes
            if match.woobe_product is not None
            and match.match_type == "EXACT_SKU"
            and normalize_sku(match.woobe_product.sku)
        }
        matched_variation_rows = {
            match.woobe_product.row_index
            for match in matches
            if match.woobe_product is not None
            and (
                match.woobe_product.parent_sku
                or str(match.woobe_product.product_type or "").strip().lower() == "variation"
            )
        }
        for variation in woobe_records:
            parent_sku = normalize_sku(variation.parent_sku)
            if (
                not parent_sku
                and str(variation.product_type or "").strip().lower() == "variation"
            ):
                parent_sku = find_parent_sku_by_prefix(
                    variation.sku, parent_updates
                )
            supplier = parent_updates.get(parent_sku)
            if supplier is None or variation.row_index in matched_variation_rows:
                continue
            regular_changed = (
                supplier.regular_price is not None
                and supplier.regular_price != variation.regular_price
            )
            sale_changed = (
                supplier.sale_price != variation.sale_price
                or (supplier.sale_price is None and variation.sale_price is not None)
            )
            if regular_changed or sale_changed:
                updated_rows.add(variation.row_index)
        return len(updated_rows)

    def _empty_result(self, job_id: str, errors: list[str]) -> ReconciliationResult:
        return ReconciliationResult(
            job_id=job_id,
            stats=ReconciliationStats(job_id=job_id),
            errors=errors,
        )