
"""Product Matching Engine.

Implements the matching cascade and scoring rules in Specification v1.6.

Matching priority:
    1. Duplicate SKU detection
    2. Exact SKU
    3. Normalised SKU
    4. Exact product name
    5. Product identity (name + attributes)
    6. Conservative fuzzy product-name matching

Automatic matching is permitted only when:
    - Final confidence is High or Very High.
    - No important attribute conflict exists.
    - The match is not ambiguous.
    - The SKU is available on both sides.

Medium and Low confidence matches require review.
"""

from __future__ import annotations

import os
import re
from typing import Optional

from rapidfuzz import fuzz, process

from app.models.product import (
    NormalizedProduct,
    MatchResult,
    MatchConfidence,
    ProductStatus,
    PriceChangeType,
)


# ------------------------------------------------------------
# Scoring configuration
# ------------------------------------------------------------

SKU_AND = 99.0
SKU_OR_STRIPPED = 90.0
SKU_OR_OTHER = 78.0
SKU_CONFLICT = 60.0
SKU_PARTIAL_MAX = 49.0

NAME_AND = 97.0
NAME_REORDERED = 95.0
NAME_OR_WORDING = 90.0
NAME_OR_FEATURE = 78.0
NAME_FUZZY_MAX = 84.0
NAME_CONFLICT_CAP = 72.0

NON_DESCRIPTIVE_WORDS = frozenset({
    "new", "style", "promo", "promotion", "sale",
    "special", "offer", "edition", "updated",
    "latest", "genuine", "original",
})

DEFAULT_THRESHOLDS = {
    "very_high": 95.0,
    "high": 85.0,
    "medium": 70.0,
    "low": 50.0,
}

_MIN_STRIP_LEN = 4

# Fuzzy matching safeguards
FUZZY_MIN_SCORE = 85
FUZZY_AMBIGUITY_GAP = 5


# ------------------------------------------------------------
# Normalisation helpers
# ------------------------------------------------------------

def _alnum(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def _round_half_up(value: float) -> int:
    return int(value + 0.5)


def _normalise_text(value: Optional[str]) -> str:
    if not value:
        return ""

    value = str(value).lower().strip()
    value = re.sub(r"[^a-z0-9]+", " ", value)

    return " ".join(value.split())


# ------------------------------------------------------------
# SKU scoring
# ------------------------------------------------------------

def score_sku(
    supplier_sku: Optional[str],
    woobe_sku: Optional[str],
) -> tuple[Optional[float], str, str]:

    a = _alnum(supplier_sku)
    b = _alnum(woobe_sku)

    if not a or not b:
        return None, "MISSING", "SKU missing on one side"

    if str(supplier_sku).strip().upper() == str(woobe_sku).strip().upper():
        return SKU_AND, "AND", "SKUs identical"

    if a == b:
        return (
            SKU_OR_STRIPPED,
            "OR",
            "SKUs equal after removing spaces or hyphens",
        )

    shorter, longer = sorted((a, b), key=len)

    if (
        len(shorter) >= _MIN_STRIP_LEN
        and (longer.startswith(shorter) or longer.endswith(shorter))
    ):
        extra = (
            longer[:len(longer) - len(shorter)]
            if longer.endswith(shorter)
            else longer[len(shorter):]
        )

        if extra.isalpha() and len(extra) >= 2:
            return (
                SKU_OR_STRIPPED,
                "OR",
                f"Prefix or suffix '{extra}' removed",
            )

        return (
            SKU_OR_OTHER,
            "OR",
            f"Extra characters '{extra}' may be a size or variant code",
        )

    stem = len(os.path.commonprefix([a, b]))

    if stem >= max(_MIN_STRIP_LEN, int(0.6 * len(shorter))):
        return SKU_CONFLICT, "NONE", "Same stem but different codes"

    ratio = fuzz.ratio(a, b)

    return (
        min(SKU_PARTIAL_MAX, ratio * 0.5),
        "NONE",
        "Little in common",
    )


# ------------------------------------------------------------
# Product name scoring
# ------------------------------------------------------------

def score_name(
    supplier_name: str,
    woobe_name: str,
    attribute_conflict: bool,
) -> tuple[float, str, str]:

    supplier_name = _normalise_text(supplier_name)
    woobe_name = _normalise_text(woobe_name)

    ta = supplier_name.split()
    tb = woobe_name.split()

    if not ta or not tb:
        return 0.0, "NONE", "Name missing"

    if supplier_name == woobe_name:
        score, condition, note = (
            NAME_AND,
            "AND",
            "Names identical",
        )

    elif sorted(ta) == sorted(tb):
        score, condition, note = (
            NAME_REORDERED,
            "AND",
            "Same words in a different order",
        )

    else:
        sa, sb = set(ta), set(tb)

        if sa < sb or sb < sa:
            extra = sb - sa if sa < sb else sa - sb

            where = (
                "our site"
                if sa < sb
                else "the supplier catalogue"
            )

            if extra <= NON_DESCRIPTIVE_WORDS:
                score = NAME_OR_WORDING
                condition = "OR"
                note = (
                    f"Additional wording only on {where}: "
                    f"{' '.join(sorted(extra))}"
                )
            else:
                score = NAME_OR_FEATURE
                condition = "OR"
                note = (
                    f"Additional feature on {where}: "
                    f"{' '.join(sorted(extra))}"
                )

        else:
            ratio = fuzz.token_sort_ratio(
                supplier_name,
                woobe_name,
            )

            score = min(
                NAME_FUZZY_MAX,
                max(
                    0.0,
                    (ratio - 30.0) / 70.0 * NAME_FUZZY_MAX,
                ),
            )

            condition = "NONE"
            note = f"Word similarity {ratio:.0f}"

    if attribute_conflict:
        score = min(score, NAME_CONFLICT_CAP)

    return score, condition, note


# ------------------------------------------------------------
# Matching engine
# ------------------------------------------------------------

class MatchingEngine:
    """Matches supplier products against the WOOBE catalogue."""

    def __init__(
        self,
        thresholds: Optional[dict[str, float]] = None,
        price_jump_percent: Optional[float] = 30.0,
        fuzzy_threshold: Optional[float] = None,
        auto_match_min_score: Optional[float] = None,
        review_min_score: Optional[float] = None,
    ):

        self.thresholds = {
            **DEFAULT_THRESHOLDS,
            **(thresholds or {}),
        }

        if auto_match_min_score is not None and thresholds is None:
            self.thresholds["high"] = auto_match_min_score

        if review_min_score is not None and thresholds is None:
            self.thresholds["low"] = review_min_score

        self.price_jump_percent = price_jump_percent

        self.fuzzy_threshold = (
            FUZZY_MIN_SCORE
            if fuzzy_threshold is None
            else fuzzy_threshold
        )

        self._sku_index = {}
        self._alnum_index = {}
        self._head_index = {}
        self._tail_index = {}
        self._name_index = {}
        self._identity_index = {}

        self._titles = []
        self._title_products = []
        self._all_woobe = []

    # --------------------------------------------------------
    # Index construction
    # --------------------------------------------------------

    def build_indexes(
        self,
        woobe_products: list[NormalizedProduct],
    ) -> None:

        self._all_woobe = list(woobe_products or [])

        indexes = (
            self._sku_index,
            self._alnum_index,
            self._head_index,
            self._tail_index,
            self._name_index,
            self._identity_index,
        )

        for index in indexes:
            index.clear()

        self._titles = []
        self._title_products = []

        for product in self._all_woobe:

            if product.sku_normalized:
                self._sku_index.setdefault(
                    product.sku_normalized, []
                ).append(product)

                sku = _alnum(product.sku_normalized)

                if sku:
                    self._alnum_index.setdefault(
                        sku, []
                    ).append(product)

                if len(sku) >= _MIN_STRIP_LEN:
                    self._head_index.setdefault(
                        sku[:_MIN_STRIP_LEN], []
                    ).append(product)

                    self._tail_index.setdefault(
                        sku[-_MIN_STRIP_LEN:], []
                    ).append(product)

            if product.title_normalized:
                self._name_index.setdefault(
                    product.title_normalized, []
                ).append(product)

                self._titles.append(product.title_normalized)
                self._title_products.append(product)

            if product.identity_key:
                self._identity_index.setdefault(
                    product.identity_key, []
                ).append(product)

    # --------------------------------------------------------
    # SKU candidate discovery
    # --------------------------------------------------------

    def _sku_candidates(
        self,
        supplier: NormalizedProduct,
    ) -> tuple[list[NormalizedProduct], str]:

        if not supplier.sku_normalized:
            return [], ""

        exact = self._sku_index.get(
            supplier.sku_normalized, []
        )

        if exact:
            return exact, "EXACT_SKU"

        sku = _alnum(supplier.sku_normalized)

        if not sku:
            return [], ""

        same = self._alnum_index.get(sku, [])

        if same:
            return same, "STRIPPED_SKU"

        if len(sku) >= _MIN_STRIP_LEN:

            pool = {
                id(product): product
                for product in self._head_index.get(
                    sku[:_MIN_STRIP_LEN], []
                )
            }

            pool.update({
                id(product): product
                for product in self._tail_index.get(
                    sku[-_MIN_STRIP_LEN:], []
                )
            })

            found = []

            for product in pool.values():

                other = _alnum(product.sku_normalized)

                shorter, longer = sorted(
                    (sku, other),
                    key=len,
                )

                if (
                    len(shorter) >= _MIN_STRIP_LEN
                    and (
                        longer.startswith(shorter)
                        or longer.endswith(shorter)
                    )
                ):
                    found.append(product)

            if found:
                return found, "STRIPPED_SKU"

        return [], ""

    # --------------------------------------------------------
    # Confidence classification
    # --------------------------------------------------------

    def _score_to_class(
        self,
        score: float,
    ) -> MatchConfidence:

        thresholds = self.thresholds

        if score >= thresholds["very_high"]:
            return MatchConfidence.VERY_HIGH

        if score >= thresholds["high"]:
            return MatchConfidence.HIGH

        if score >= thresholds["medium"]:
            return MatchConfidence.MEDIUM

        if score >= thresholds["low"]:
            return MatchConfidence.LOW

        return MatchConfidence.VERY_LOW

    # --------------------------------------------------------
    # Price comparison
    # --------------------------------------------------------

    def _compare_prices(
        self,
        supplier: NormalizedProduct,
        woobe: NormalizedProduct,
    ) -> PriceChangeType:

        reg_changed = (
            supplier.regular_price is not None
            and woobe.regular_price is not None
            and abs(
                supplier.regular_price - woobe.regular_price
            ) > 1e-6
        )

        sale_changed = (
            supplier.sale_price is not None
            and woobe.sale_price is not None
            and abs(
                supplier.sale_price - woobe.sale_price
            ) > 1e-6
        )

        if (
            supplier.regular_price is not None
            and woobe.regular_price is None
        ):
            reg_changed = True

        if (
            supplier.sale_price is not None
            and woobe.sale_price is None
        ):
            sale_changed = True

        if reg_changed and sale_changed:
            return PriceChangeType.BOTH_PRICES_CHANGED

        if reg_changed:
            return PriceChangeType.REGULAR_PRICE_CHANGED

        if sale_changed:
            return PriceChangeType.SALE_PRICE_CHANGED

        if (
            supplier.regular_price is None
            and supplier.sale_price is None
        ):
            return PriceChangeType.NO_PRICE_DATA

        return PriceChangeType.PRICE_UNCHANGED

    def _price_jump_exceeded(
        self,
        supplier: NormalizedProduct,
        woobe: NormalizedProduct,
    ) -> bool:

        if not self.price_jump_percent:
            return False

        new = supplier.regular_price
        old = woobe.regular_price

        if new is None or old is None or float(old) <= 0:
            return False

        return (
            abs(float(new) - float(old))
            / float(old)
            * 100.0
        ) > self.price_jump_percent

    # --------------------------------------------------------
    # Attribute validation
    # --------------------------------------------------------

    def _attributes_conflict(
        self,
        supplier: NormalizedProduct,
        woobe: NormalizedProduct,
    ) -> list[str]:

        conflicts = []

        pairs = (
            (
                "Size",
                supplier.size_normalized,
                woobe.size_normalized,
                supplier.size,
                woobe.size,
            ),
            (
                "Colour",
                supplier.colour_normalized,
                woobe.colour_normalized,
                supplier.colour,
                woobe.colour,
            ),
            (
                "Brand",
                supplier.brand_normalized,
                woobe.brand_normalized,
                supplier.brand,
                woobe.brand,
            ),
            (
                "Model",
                _alnum(supplier.model),
                _alnum(woobe.model),
                supplier.model,
                woobe.model,
            ),
        )

        for label, a, b, raw_a, raw_b in pairs:

            if a and b and a != b:
                conflicts.append(
                    f"{label} conflict: "
                    f"supplier='{raw_a}' vs woobe='{raw_b}'"
                )

        return conflicts

    # --------------------------------------------------------
    # Ambiguous match result
    # --------------------------------------------------------

    def _ambiguous_result(
        self,
        supplier: NormalizedProduct,
        candidates: list[NormalizedProduct],
        match_type: str,
        reason: str,
    ) -> MatchResult:

        return MatchResult(
            supplier_product=supplier,
            match_type=match_type,
            confidence_score=60.0,
            confidence_class=MatchConfidence.LOW,
            status=ProductStatus.REVIEW_REQUIRED,
            requires_review=True,
            match_reasons=[reason],
            conflict_reasons=[
                f"{len(candidates)} possible WooCommerce matches found"
            ],
        )

    # --------------------------------------------------------
    # Product evaluation
    # --------------------------------------------------------

    def _evaluate(
        self,
        supplier: NormalizedProduct,
        woobe: NormalizedProduct,
        match_type: str,
        sku_linked: bool,
    ) -> MatchResult:

        high = self.thresholds["high"]
        low = self.thresholds["low"]

        conflicts = self._attributes_conflict(
            supplier,
            woobe,
        )

        sku_score, sku_cond, sku_note = score_sku(
            supplier.sku_normalized,
            woobe.sku_normalized,
        )

        name_score, name_cond, name_note = score_name(
            supplier.title_normalized,
            woobe.title_normalized,
            bool(conflicts),
        )

        reasons = [
            f"SKU: {sku_note}",
            f"Name: {name_note}",
        ]

        if sku_score is None:

            final = min(name_score, high - 1)

            reasons.append(
                "Missing SKU on one side: manual review required"
            )

        else:
            final = (sku_score + name_score) / 2.0

        final = float(_round_half_up(final))

        if conflicts:
            final = min(final, high - 1)

        if getattr(woobe, "is_duplicate_sku", False):
            final = min(final, high - 1)
            conflicts.append("WooCommerce SKU is duplicated")

        reasons.append(
            f"Final confidence: {final:.0f}"
        )

        common = {
            "supplier_product": supplier,
            "match_type": match_type,
            "confidence_score": final,
            "confidence_class": self._score_to_class(final),
            "sku_score": sku_score,
            "name_score": name_score,
            "sku_condition": sku_cond,
            "name_condition": name_cond,
            "match_reasons": reasons,
            "conflict_reasons": conflicts,
        }

        # High-confidence matches
        if final >= high:

            price_type = self._compare_prices(
                supplier,
                woobe,
            )

            changed = price_type not in (
                PriceChangeType.PRICE_UNCHANGED,
                PriceChangeType.NO_PRICE_DATA,
            )

            if changed and self._price_jump_exceeded(
                supplier,
                woobe,
            ):
                return MatchResult(
                    woobe_product=woobe,
                    price_change_type=price_type,
                    status=ProductStatus.REVIEW_REQUIRED,
                    requires_review=True,
                    price_jump_exceeded=True,
                    **common,
                )

            return MatchResult(
                woobe_product=woobe,
                price_change_type=price_type,
                status=(
                    ProductStatus.PRICE_CHANGED
                    if changed
                    else ProductStatus.UNCHANGED
                ),
                **common,
            )

        # Medium and Low confidence
        if final >= low:

            return MatchResult(
                woobe_product=woobe,
                status=ProductStatus.REVIEW_REQUIRED,
                requires_review=True,
                **common,
            )

        # SKU-linked but conflicting products must not be
        # incorrectly created as new products.
        if sku_linked:

            return MatchResult(
                woobe_product=woobe,
                status=ProductStatus.UNMATCHED,
                **common,
            )

        # No reliable counterpart
        common["match_reasons"].append(
            "No reliable counterpart found in the WooCommerce catalogue"
        )

        return MatchResult(
            status=ProductStatus.NEW,
            **common,
        )

    # --------------------------------------------------------
    # Main matching function
    # --------------------------------------------------------

    def match_one(
        self,
        supplier: NormalizedProduct,
    ) -> MatchResult:

        # Priority 0: duplicate supplier SKU
        if getattr(supplier, "is_duplicate_sku", False):

            return MatchResult(
                supplier_product=supplier,
                match_type="DUPLICATE_SKU",
                confidence_score=0.0,
                confidence_class=MatchConfidence.VERY_LOW,
                status=ProductStatus.DUPLICATE_SKU,
                requires_review=True,
                match_reasons=[
                    "Duplicate SKU detected in supplier file"
                ],
            )

        # Priority 1: SKU matching
        candidates, route = self._sku_candidates(supplier)

        if len(candidates) == 1:

            return self._evaluate(
                supplier,
                candidates[0],
                route,
                sku_linked=True,
            )

        if len(candidates) > 1:

            return self._ambiguous_result(
                supplier,
                candidates,
                route,
                f"SKU '{supplier.sku}' matches multiple WooCommerce products",
            )

        # Priority 2: exact name
        woobe = None
        match_type = "NONE"

        if supplier.title_normalized:

            same_name = self._name_index.get(
                supplier.title_normalized,
                [],
            )

            if len(same_name) == 1:
                woobe = same_name[0]
                match_type = "EXACT_NAME"

            elif len(same_name) > 1:

                return self._ambiguous_result(
                    supplier,
                    same_name,
                    "EXACT_NAME",
                    "Multiple WooCommerce products have the same name",
                )

        # Priority 3: identity matching
        if woobe is None and supplier.identity_key:

            same_identity = self._identity_index.get(
                supplier.identity_key,
                [],
            )

            if len(same_identity) == 1:
                woobe = same_identity[0]
                match_type = "NAME_ATTRIBUTES"

            elif len(same_identity) > 1:

                return self._ambiguous_result(
                    supplier,
                    same_identity,
                    "NAME_ATTRIBUTES",
                    "Multiple products have the same identity",
                )

        # Priority 4: conservative fuzzy matching
        if (
            woobe is None
            and supplier.title_normalized
            and self._titles
        ):

            hits = process.extract(
                supplier.title_normalized,
                self._titles,
                scorer=fuzz.token_sort_ratio,
                limit=2,
                score_cutoff=self.fuzzy_threshold,
            )

            if hits:

                best = hits[0]
                best_index = best[2]

                # Do not automatically select between
                # two similarly scored products.
                if len(hits) > 1:

                    second = hits[1]

                    if best[1] - second[1] < FUZZY_AMBIGUITY_GAP:

                        return self._ambiguous_result(
                            supplier,
                            [
                                self._title_products[best[2]],
                                self._title_products[second[2]],
                            ],
                            "FUZZY",
                            "Multiple possible product matches",
                        )

                woobe = self._title_products[best_index]
                match_type = "FUZZY"

        # No counterpart found
        if woobe is None:

            return MatchResult(
                supplier_product=supplier,
                match_type="NONE",
                confidence_score=0.0,
                confidence_class=MatchConfidence.VERY_LOW,
                status=ProductStatus.NEW,
                match_reasons=[
                    "No reliable match found in WooCommerce catalogue"
                ],
            )

        return self._evaluate(
            supplier,
            woobe,
            match_type,
            sku_linked=False,
        )

    # --------------------------------------------------------
    # Match all supplier products
    # --------------------------------------------------------

    def match_all(
        self,
        supplier_products: list[NormalizedProduct],
        woobe_products: list[NormalizedProduct],
    ) -> list[MatchResult]:

        self.build_indexes(woobe_products)

        return [
            self.match_one(product)
            for product in supplier_products
        ]
