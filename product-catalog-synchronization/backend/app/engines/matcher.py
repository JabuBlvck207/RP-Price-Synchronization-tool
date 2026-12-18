"""Product Matching Engine.

Implements the matching cascade and the scoring rules in Specification v1.6,
Sections 5.5 and 5.6:

  SKU score  = (SKU && SKU) || (SKU || SKU)      -> 0 to 99
  Name score = (NAME && NAME) || (NAME || NAME)  -> 0 to 99
  Final confidence = average of the two, rounded to a whole number.

The final confidence selects the threshold:
  Very high 95-99 | High 85-94 | Medium 70-84 | Low 50-69 | Very low 0-49

Match labels (client feedback, applied to the numbers above):
  Exact match achieved    identical SKU (trusted, see trust_exact_sku)
  Strong match achieved   fuzzy SKU match AND fuzzy name match are both true
  Possible match achieved fuzzy SKU match OR fuzzy name match is true
  No match found          neither is true
"Fuzzy true" means the score reaches the Medium boundary (70) or more.

A record is matched automatically only when its final confidence is High or
Very high and no important attribute conflict exists. A Possible match is never
lower than Low, so it reaches a reviewer instead of being lost as unmatched.
Matching on the title alone can never be automatic: without a SKU link the
final confidence stays below the automatic band.

All score values below are PROPOSED starting values (Spec 13.3). They are
constants at the top of this file so they can be tuned on real data (T-411).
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

# ---- SKU score values (Spec 5.5.1 Rule 1) -------------------------------
SKU_AND = 99.0            # identical SKUs
SKU_OR_STRIPPED = 90.0    # equal after stripping a prefix, suffix, space or hyphen
SKU_OR_OTHER = 78.0       # stripping alone is not enough (for example a size code)
SKU_CONFLICT = 60.0       # same stem, different codes (ABC-123-10 against ABC-123-12)
SKU_FUZZY = 70.0          # one or two characters differ (never automatic on its own)
SKU_FUZZY_MIN_RATIO = 90  # alphanumeric similarity needed for the line above
SKU_PARTIAL_MAX = 49.0    # nothing in common stays Very low

# ---- Name score values (Spec 5.5.1 Rule 2) ------------------------------
NAME_AND = 97.0           # identical after normalization
NAME_REORDERED = 95.0     # same words in a different order
NAME_OR_WORDING = 90.0    # one name has extra non-descriptive wording only
NAME_OR_FEATURE = 78.0    # one name has an additional feature (capped at Medium)
NAME_FUZZY_MAX = 84.0     # neither condition: never above Medium
NAME_CONFLICT_CAP = 72.0  # important attribute conflict (size 10 against 12)

# Words that add no product meaning (configurable, proposed addition)
NON_DESCRIPTIVE_WORDS = frozenset(
    {"new", "style", "promo", "promotion", "sale", "special", "offer",
     "edition", "updated", "latest", "genuine", "original"}
)

DEFAULT_THRESHOLDS = {"very_high": 95.0, "high": 85.0, "medium": 70.0, "low": 50.0}

_MIN_STRIP_LEN = 4  # shorter SKUs are never matched by stripping
_TOP_CANDIDATES = 5  # title candidates scored together with their SKU

LABEL_EXACT = "Exact match achieved"
LABEL_STRONG = "Strong match achieved"
LABEL_POSSIBLE = "Possible match achieved"
LABEL_NONE = "No match found"


def _alnum(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def _round_half_up(x: float) -> int:
    return int(x + 0.5)


def score_sku(supplier_sku: Optional[str], woobe_sku: Optional[str]) -> tuple[Optional[float], str, str]:
    """Return (score, condition, note). condition is AND, OR, FUZZY, NONE or MISSING."""
    a, b = _alnum(supplier_sku), _alnum(woobe_sku)
    if not a or not b:
        return None, "MISSING", "SKU missing on one side"
    if supplier_sku == woobe_sku:
        return SKU_AND, "AND", "SKUs identical"
    if a == b:
        return SKU_OR_STRIPPED, "OR", "SKUs equal after removing spaces or hyphens"

    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= _MIN_STRIP_LEN and (longer.startswith(shorter) or longer.endswith(shorter)):
        extra = longer[: len(longer) - len(shorter)] if longer.endswith(shorter) else longer[len(shorter):]
        if extra.isalpha() and len(extra) >= 2:
            return SKU_OR_STRIPPED, "OR", f"Prefix or suffix '{extra}' removed"
        return SKU_OR_OTHER, "OR", f"Extra characters '{extra}' may be a size or variant code"

    stem = len(os.path.commonprefix([a, b]))
    if stem >= max(_MIN_STRIP_LEN, int(0.6 * len(shorter))):
        return SKU_CONFLICT, "NONE", "Same stem but different codes"

    ratio = fuzz.ratio(a, b)
    if ratio >= SKU_FUZZY_MIN_RATIO and len(shorter) >= _MIN_STRIP_LEN:
        return SKU_FUZZY, "FUZZY", f"Similar SKU ({ratio:.0f} percent alike)"
    return min(SKU_PARTIAL_MAX, ratio * 0.5), "NONE", "Little in common"


def score_name(supplier_name: str, woobe_name: str, attribute_conflict: bool) -> tuple[float, str, str]:
    """Return (score, condition, note) for two normalized product names."""
    ta, tb = (supplier_name or "").split(), (woobe_name or "").split()
    if not ta or not tb:
        return 0.0, "NONE", "Name missing"

    if supplier_name == woobe_name:
        score, cond, note = NAME_AND, "AND", "Names identical"
    elif sorted(ta) == sorted(tb):
        score, cond, note = NAME_REORDERED, "AND", "Same words in a different order"
    else:
        sa, sb = set(ta), set(tb)
        if sa < sb or sb < sa:
            extra = (sb - sa) if sa < sb else (sa - sb)
            where = "our site" if sa < sb else "the supplier catalogue"
            if extra <= NON_DESCRIPTIVE_WORDS:
                score, cond = NAME_OR_WORDING, "OR"
                note = f"Additional wording only on {where}: {' '.join(sorted(extra))}"
            else:
                score, cond = NAME_OR_FEATURE, "OR"
                note = f"Additional feature on {where}: {' '.join(sorted(extra))}"
        else:
            ratio = fuzz.token_sort_ratio(supplier_name, woobe_name)
            score = min(NAME_FUZZY_MAX, max(0.0, (ratio - 30.0) / 70.0 * NAME_FUZZY_MAX))
            cond, note = "NONE", f"Word similarity {ratio:.0f}"
    if attribute_conflict:
        score = min(score, NAME_CONFLICT_CAP)
    return score, cond, note


class MatchingEngine:
    """Matches supplier products against the WOOBE catalog."""

    def __init__(
        self,
        thresholds: Optional[dict[str, float]] = None,
        price_jump_percent: Optional[float] = 30.0,
        trust_exact_sku: bool = True,
        matching_method: str = "NORMALIZED",
        # legacy arguments, still accepted
        fuzzy_threshold: Optional[float] = None,
        auto_match_min_score: Optional[float] = None,
        review_min_score: Optional[float] = None,
    ):
        t = dict(thresholds or DEFAULT_THRESHOLDS)
        if auto_match_min_score is not None and thresholds is None:
            t["high"] = auto_match_min_score
        if review_min_score is not None and thresholds is None:
            t["low"] = review_min_score
        self.thresholds = t
        self.price_jump_percent = price_jump_percent
        # Client feedback: exact SKU matching is reliable. True = an identical SKU is matched
        # automatically as "Exact match achieved" even when the titles are worded differently
        # (an attribute conflict still sends it to review).
        # False = the title must also agree (final confidence = average of both scores).
        self.trust_exact_sku = trust_exact_sku
        method = str(matching_method or "NORMALIZED").upper()
        aliases = {"EXACT_SKU": "EXACT_SKU", "SKU": "EXACT_SKU",
                   "EXACT_NAME": "EXACT_NAME", "NAME": "EXACT_NAME",
                   "NORMALIZED": "NORMALIZED", "NORMALISED": "NORMALIZED",
                   "FUZZY": "NORMALIZED"}
        self.matching_method = aliases.get(method, "NORMALIZED")

        self._sku_index: dict[str, list[NormalizedProduct]] = {}
        self._alnum_index: dict[str, list[NormalizedProduct]] = {}
        self._head_index: dict[str, list[NormalizedProduct]] = {}
        self._tail_index: dict[str, list[NormalizedProduct]] = {}
        self._name_index: dict[str, list[NormalizedProduct]] = {}
        self._identity_index: dict[str, list[NormalizedProduct]] = {}
        self._titles: list[str] = []
        self._title_products: list[NormalizedProduct] = []
        self._all_woobe: list[NormalizedProduct] = []

    # ------------------------------------------------------------ indexes
    def build_indexes(self, woobe_products: list[NormalizedProduct]) -> None:
        """Build lookup indexes from the WOOBE catalog."""
        self._all_woobe = woobe_products
        for idx in (self._sku_index, self._alnum_index, self._head_index,
                    self._tail_index, self._name_index, self._identity_index):
            idx.clear()
        self._titles, self._title_products = [], []

        for p in woobe_products:
            if p.sku_normalized:
                self._sku_index.setdefault(p.sku_normalized, []).append(p)
                a = _alnum(p.sku_normalized)
                if a:
                    self._alnum_index.setdefault(a, []).append(p)
                if len(a) >= _MIN_STRIP_LEN:
                    self._head_index.setdefault(a[:_MIN_STRIP_LEN], []).append(p)
                    self._tail_index.setdefault(a[-_MIN_STRIP_LEN:], []).append(p)
            if p.title_normalized:
                self._name_index.setdefault(p.title_normalized, []).append(p)
                self._titles.append(p.title_normalized)
                self._title_products.append(p)
            if p.identity_key:
                self._identity_index.setdefault(p.identity_key, []).append(p)

    def _sku_candidates(self, supplier: NormalizedProduct) -> tuple[list[NormalizedProduct], str]:
        """Find WOOBE products linked by SKU: exact first, then stripped."""
        if not supplier.sku_normalized:
            return [], ""
        exact = self._sku_index.get(supplier.sku_normalized, [])
        if exact:
            return exact, "EXACT_SKU"
        a = _alnum(supplier.sku_normalized)
        if not a:
            return [], ""
        same = self._alnum_index.get(a, [])
        if same:
            return same, "STRIPPED_SKU"
        if len(a) >= _MIN_STRIP_LEN:
            pool = {id(p): p for p in self._head_index.get(a[:_MIN_STRIP_LEN], [])}
            pool.update({id(p): p for p in self._tail_index.get(a[-_MIN_STRIP_LEN:], [])})
            found = []
            for p in pool.values():
                b = _alnum(p.sku_normalized)
                shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
                if len(shorter) >= _MIN_STRIP_LEN and (longer.startswith(shorter) or longer.endswith(shorter)):
                    found.append(p)
            if found:
                return found, "STRIPPED_SKU"
        return [], ""

    # ------------------------------------------------------------ helpers
    def _score_to_class(self, score: float) -> MatchConfidence:
        t = self.thresholds
        if score >= t["very_high"]:
            return MatchConfidence.VERY_HIGH
        if score >= t["high"]:
            return MatchConfidence.HIGH
        if score >= t["medium"]:
            return MatchConfidence.MEDIUM
        if score >= t["low"]:
            return MatchConfidence.LOW
        return MatchConfidence.VERY_LOW

    def _compare_prices(self, supplier: NormalizedProduct, woobe: NormalizedProduct) -> PriceChangeType:
        reg_changed = (
            supplier.regular_price is not None
            and woobe.regular_price is not None
            and abs(supplier.regular_price - woobe.regular_price) > 1e-6
        )
        sale_changed = (
            (supplier.sale_price is None) != (woobe.sale_price is None)
            or (
                supplier.sale_price is not None
                and woobe.sale_price is not None
                and abs(supplier.sale_price - woobe.sale_price) > 1e-6
            )
        )
        if supplier.regular_price is not None and woobe.regular_price is None:
            reg_changed = True

        if reg_changed and sale_changed:
            return PriceChangeType.BOTH_PRICES_CHANGED
        if reg_changed:
            return PriceChangeType.REGULAR_PRICE_CHANGED
        if sale_changed:
            return PriceChangeType.SALE_PRICE_CHANGED
        if supplier.regular_price is None and supplier.sale_price is None:
            return PriceChangeType.NO_PRICE_DATA
        return PriceChangeType.PRICE_UNCHANGED

    def _price_jump_exceeded(self, supplier: NormalizedProduct, woobe: NormalizedProduct) -> bool:
        if not self.price_jump_percent:
            return False
        new, old = supplier.regular_price, woobe.regular_price
        if new is None or old is None or float(old) <= 0:
            return False
        return abs(float(new) - float(old)) / float(old) * 100.0 > self.price_jump_percent

    def _attributes_conflict(self, supplier: NormalizedProduct, woobe: NormalizedProduct) -> list[str]:
        """Return the list of important attribute conflicts (block automatic acceptance)."""
        conflicts: list[str] = []
        pairs = (
            ("Size", supplier.size_normalized, woobe.size_normalized, supplier.size, woobe.size),
            ("Colour", supplier.colour_normalized, woobe.colour_normalized, supplier.colour, woobe.colour),
            ("Brand", supplier.brand_normalized, woobe.brand_normalized, supplier.brand, woobe.brand),
            ("Model", _alnum(supplier.model), _alnum(woobe.model), supplier.model, woobe.model),
        )
        for label, a, b, raw_a, raw_b in pairs:
            if a and b and a != b:
                conflicts.append(f"{label} conflict: supplier='{raw_a}' vs woobe='{raw_b}'")
        return conflicts

    # ----------------------------------------------------------- scoring
    def _evaluate(
        self,
        supplier: NormalizedProduct,
        woobe: NormalizedProduct,
        match_type: str,
        sku_linked: bool,
        trust_exact_sku: Optional[bool] = None,
    ) -> MatchResult:
        """Score one supplier/WOOBE pair and decide its outcome."""
        high, low = self.thresholds["high"], self.thresholds["low"]
        conflicts = self._attributes_conflict(supplier, woobe)
        attr_conflict = bool(conflicts)  # size, colour, brand or model differ

        sku_score, sku_cond, sku_note = score_sku(supplier.sku_normalized, woobe.sku_normalized)
        name_score, name_cond, name_note = score_name(
            supplier.title_normalized, woobe.title_normalized, bool(conflicts)
        )
        reasons = [f"SKU: {sku_note}", f"Name: {name_note}"]

        if sku_score is None:
            # No SKU on one side: never automatic (FR-REC-09)
            final = min(name_score, high - 1)
            reasons.append("No SKU on one side, so the match is never automatic")
        else:
            final = (sku_score + name_score) / 2.0
        final = float(_round_half_up(final))

        if conflicts:
            final = min(final, high - 1)  # an attribute conflict blocks automatic acceptance
        if (
            getattr(woobe, "is_duplicate_sku", False)
            and not (sku_linked and sku_cond == "AND")
        ):
            final = min(final, high - 1)
            conflicts.append("WOOBE SKU is duplicated")

        medium = self.thresholds["medium"]
        sku_true = sku_score is not None and sku_score >= medium
        name_true = name_score >= medium
        duplicate_woobe = bool(getattr(woobe, "is_duplicate_sku", False)) and not (
            sku_linked and sku_cond == "AND"
        )

        reasons.append(f"Final confidence {final:.0f} = average of SKU score and Name score")
        # Exact SKU is trusted (client feedback): it keeps its place in the Very high band
        should_trust_exact_sku = (
            self.trust_exact_sku if trust_exact_sku is None else trust_exact_sku
        )
        if (
            should_trust_exact_sku
            and sku_cond == "AND"
            and not conflicts
            and not duplicate_woobe
            and final < self.thresholds["very_high"]
        ):
            final = 100.0
            reasons.append("Exact SKU match is trusted, so the title difference does not lower it")
        # A fuzzy SKU or fuzzy name is a Possible match: never lost, at least Low (reaches review).
        # A name match that only differs by size or colour is a new variation, not a match.
        if final < low and (sku_true or (name_true and not conflicts)):
            final = float(low)
            reasons.append("Possible match: the SKU or the name matches, so it is sent to review")

        if sku_cond == "AND" and final >= high and not conflicts and not duplicate_woobe:
            label = LABEL_EXACT
        elif sku_true and name_true:
            label = LABEL_STRONG
        elif sku_true or name_true:
            label = LABEL_POSSIBLE
        else:
            label = LABEL_NONE
        if attr_conflict and label == LABEL_STRONG:
            label = LABEL_POSSIBLE  # a size, colour, brand or model difference is never "strong"
        reasons.append(label)

        common = dict(
            supplier_product=supplier,
            match_type=match_type,
            match_label=label,
            confidence_score=final,
            confidence_class=self._score_to_class(final),
            sku_score=sku_score,
            name_score=name_score,
            sku_condition=sku_cond,
            name_condition=name_cond,
            match_reasons=reasons,
            conflict_reasons=conflicts,
        )

        if sku_linked and sku_cond == "AND" and not duplicate_woobe:
            price_type = self._compare_prices(supplier, woobe)
            changed = price_type not in (
                PriceChangeType.PRICE_UNCHANGED,
                PriceChangeType.NO_PRICE_DATA,
            )
            reasons.append("Exact SKU: supplier prices are synchronized automatically")
            return MatchResult(
                woobe_product=woobe,
                price_change_type=price_type,
                status=ProductStatus.PRICE_CHANGED if changed else ProductStatus.UNCHANGED,
                **common,
            )

        if not sku_linked and attr_conflict and not sku_true:
            # Different SKU AND a different size, colour, brand or model: another variant or
            # product, not a match. (Full variation matching is task T-116.)
            common["match_label"] = LABEL_NONE
            common["match_reasons"] = reasons + ["Different attribute and no SKU link: treated as a new product"]
            return MatchResult(status=ProductStatus.NEW, **common)

        if final >= high:
            price_type = self._compare_prices(supplier, woobe)
            changed = price_type not in (PriceChangeType.PRICE_UNCHANGED, PriceChangeType.NO_PRICE_DATA)
            if changed and self._price_jump_exceeded(supplier, woobe):
                return MatchResult(
                    woobe_product=woobe, price_change_type=price_type,
                    status=ProductStatus.REVIEW_REQUIRED, requires_review=True,
                    price_jump_exceeded=True, **common,
                )
            return MatchResult(
                woobe_product=woobe, price_change_type=price_type,
                status=ProductStatus.PRICE_CHANGED if changed else ProductStatus.UNCHANGED,
                **common,
            )
        if final >= low:  # Medium and Low go to a person
            return MatchResult(
                woobe_product=woobe, status=ProductStatus.REVIEW_REQUIRED,
                requires_review=True, **common,
            )
        if sku_linked:
            # The SKU says "same product" but the rest disagrees: do not create a
            # duplicate listing and do not update (FR-REC-06).
            return MatchResult(woobe_product=woobe, status=ProductStatus.UNMATCHED, **common)
        common["match_reasons"] = reasons + ["No reliable counterpart found in the WOOBE catalog"]
        return MatchResult(status=ProductStatus.NEW, **common)

    # ------------------------------------------------------------- match
    def match_one(self, supplier: NormalizedProduct) -> MatchResult:
        """Match a single supplier product against the indexed WOOBE catalog."""

        # Priority 0 - duplicate SKU in the supplier file
        if getattr(supplier, "is_duplicate_sku", False):
            return MatchResult(
                supplier_product=supplier, match_type="DUPLICATE_SKU", match_label=LABEL_NONE,
                confidence_score=0.0, confidence_class=MatchConfidence.VERY_LOW,
                status=ProductStatus.DUPLICATE_SKU, requires_review=True,
                match_reasons=["Duplicate SKU detected in supplier file"],
            )

        if self.matching_method == "EXACT_SKU":
            exact = self._sku_index.get(supplier.sku_normalized, []) if supplier.sku_normalized else []
            if len(exact) == 1:
                return self._evaluate(supplier, exact[0], "EXACT_SKU", sku_linked=True)
            if len(exact) > 1:
                return MatchResult(
                    supplier_product=supplier, match_type="EXACT_SKU", match_label=LABEL_POSSIBLE,
                    confidence_score=60.0, confidence_class=MatchConfidence.LOW,
                    status=ProductStatus.REVIEW_REQUIRED, requires_review=True,
                    match_reasons=[f"Exact SKU '{supplier.sku}' matches {len(exact)} WOOBE records"],
                    conflict_reasons=["Multiple WOOBE products share this SKU"],
                )
            return MatchResult(
                supplier_product=supplier, match_type="NONE", match_label=LABEL_NONE,
                confidence_score=0.0, confidence_class=MatchConfidence.VERY_LOW,
                status=ProductStatus.NEW,
                match_reasons=["No exact SKU match found in WOOBE catalog"],
            )

        if self.matching_method == "EXACT_NAME":
            if supplier.title:
                supplier_name = str(supplier.title).strip().lower()
                matches = [
                    p for p in self._all_woobe
                    if p.title and str(p.title).strip().lower() == supplier_name
                ]
                if len(matches) == 1:
                    result = self._evaluate(supplier, matches[0], "EXACT_NAME", sku_linked=False)
                    if result.conflict_reasons:
                        return result.model_copy(update={
                            "confidence_score": 100.0,
                            "confidence_class": MatchConfidence.VERY_HIGH,
                            "requires_review": True,
                            "status": ProductStatus.REVIEW_REQUIRED,
                        })
                    price_type = self._compare_prices(supplier, matches[0])
                    changed = price_type not in (
                        PriceChangeType.PRICE_UNCHANGED,
                        PriceChangeType.NO_PRICE_DATA,
                    )
                    return result.model_copy(update={
                        "confidence_score": 100.0,
                        "confidence_class": MatchConfidence.VERY_HIGH,
                        "match_label": LABEL_EXACT,
                        "requires_review": False,
                        "status": ProductStatus.PRICE_CHANGED if changed else ProductStatus.UNCHANGED,
                        "price_change_type": price_type,
                        "match_reasons": result.match_reasons + ["Exact product name match is trusted"],
                    })
                if len(matches) > 1:
                    return MatchResult(
                        supplier_product=supplier, match_type="EXACT_NAME", match_label=LABEL_POSSIBLE,
                        confidence_score=60.0, confidence_class=MatchConfidence.LOW,
                        status=ProductStatus.REVIEW_REQUIRED, requires_review=True,
                        match_reasons=[f"Exact name '{supplier.title}' matches {len(matches)} WOOBE records"],
                        conflict_reasons=["Multiple WOOBE products have this name"],
                    )
            return MatchResult(
                supplier_product=supplier, match_type="NONE", match_label=LABEL_NONE,
                confidence_score=0.0, confidence_class=MatchConfidence.VERY_LOW,
                status=ProductStatus.NEW,
                match_reasons=["No exact product name match found in WOOBE catalog"],
            )

        # Priority 1 - normalized/fuzzy mode uses the existing SKU and title cascade
        candidates, route = self._sku_candidates(supplier)
        if len(candidates) == 1:
            return self._evaluate(supplier, candidates[0], route, sku_linked=True)
        if len(candidates) > 1:
            return MatchResult(
                supplier_product=supplier, match_type=route, match_label=LABEL_POSSIBLE,
                confidence_score=60.0, confidence_class=MatchConfidence.LOW,
                status=ProductStatus.REVIEW_REQUIRED, requires_review=True,
                match_reasons=[f"SKU '{supplier.sku}' matches {len(candidates)} WOOBE records"],
                conflict_reasons=["Multiple WOOBE products share this SKU"],
            )

        # Priorities 2-3 - no SKU link: look for a counterpart by name
        woobe: Optional[NormalizedProduct] = None
        match_type = "NONE"
        if supplier.title_normalized:
            same_name = self._name_index.get(supplier.title_normalized, [])
            if len(same_name) == 1:
                woobe, match_type = same_name[0], "EXACT_NAME"
        if woobe is None and supplier.identity_key:
            same_identity = self._identity_index.get(supplier.identity_key, [])
            if len(same_identity) == 1:
                woobe, match_type = same_identity[0], "NAME_ATTRIBUTES"

        # Priority 4 - variation-level matching: TODO (task T-116), needs parent_sku data.

        # Priority 5 - fuzzy title search. The title alone is never trusted: the best few title
        # candidates are scored together with their SKU, and the best overall result is kept.
        # Ties are broken by catalogue order, so the same files always give the same result.
        if woobe is None and supplier.title_normalized and self._titles:
            best: Optional[MatchResult] = None
            for _name, _ratio, i in process.extract(
                supplier.title_normalized, self._titles,
                scorer=fuzz.token_sort_ratio, limit=_TOP_CANDIDATES,
            ):
                result = self._evaluate(supplier, self._title_products[i], "FUZZY", sku_linked=False)
                if best is None or (result.confidence_score, result.name_score or 0.0) > (
                    best.confidence_score, best.name_score or 0.0
                ):
                    best = result
            if best is not None:
                return best

        if woobe is None:
            return MatchResult(
                supplier_product=supplier, match_type="NONE", match_label=LABEL_NONE,
                confidence_score=0.0, confidence_class=MatchConfidence.VERY_LOW,
                status=ProductStatus.NEW,
                match_reasons=["No reliable match found in WOOBE catalog"],
            )
        return self._evaluate(supplier, woobe, match_type, sku_linked=False)

    def match_all(
        self,
        supplier_products: list[NormalizedProduct],
        woobe_products: list[NormalizedProduct],
        matching_methods: Optional[list[str]] = None,
    ) -> list[MatchResult]:
        """Match every supplier product against the WOOBE catalog."""
        self.build_indexes(woobe_products)
        if matching_methods is not None:
            return self._match_selected_methods(supplier_products, matching_methods)

        results: list[MatchResult] = []
        for supplier in supplier_products:
            exact = (
                self._sku_index.get(supplier.sku_normalized, [])
                if supplier.sku_normalized
                else []
            )
            if (
                not supplier.is_duplicate_sku
                and len(exact) > 1
                and self.matching_method != "EXACT_NAME"
            ):
                results.extend(
                    self._evaluate(supplier, product, "EXACT_SKU", sku_linked=True)
                    for product in exact
                )
            else:
                results.append(self.match_one(supplier))
        return results

    def _match_selected_methods(
        self,
        supplier_products: list[NormalizedProduct],
        matching_methods: list[str],
    ) -> list[MatchResult]:
        """Evaluate selected methods independently instead of filtering a cascade result."""
        results: list[MatchResult] = []
        medium = self.thresholds["medium"]

        for supplier in supplier_products:
            if getattr(supplier, "is_duplicate_sku", False):
                results.append(self.match_one(supplier))
                continue

            exact = (
                self._sku_index.get(supplier.sku_normalized, [])
                if supplier.sku_normalized
                else []
            )
            if exact and "EXACT_SKU" in matching_methods:
                results.extend(
                    self._evaluate(
                        supplier, product, "EXACT_SKU", sku_linked=True
                    ).model_copy(update={"matched_by": "EXACT_SKU"})
                    for product in exact
                )
                continue

            selected_match: Optional[MatchResult] = None
            # Prefer the stricter AND result when both fuzzy methods are enabled.
            for method in ("FUZZY_SKU_AND_NAME", "FUZZY_SKU_OR_NAME"):
                if method not in matching_methods:
                    continue

                candidates: list[MatchResult] = []
                for product in self._all_woobe:
                    sku_score, sku_condition, _ = score_sku(
                        supplier.sku_normalized, product.sku_normalized
                    )
                    if sku_condition == "AND":
                        continue
                    conflicts = self._attributes_conflict(supplier, product)
                    name_score, _, _ = score_name(
                        supplier.title_normalized,
                        product.title_normalized,
                        bool(conflicts),
                    )
                    fuzzy_sku_matches = (
                        sku_score is not None
                        and sku_score >= medium
                    )
                    name_matches = name_score >= medium

                    if method == "FUZZY_SKU_AND_NAME":
                        qualifies = fuzzy_sku_matches and name_matches
                    else:
                        qualifies = fuzzy_sku_matches or name_matches
                    if not qualifies:
                        continue

                    candidates.append(
                        self._evaluate(
                            supplier,
                            product,
                            method,
                            sku_linked=False,
                            trust_exact_sku=False,
                        ).model_copy(update={"matched_by": method})
                    )

                if candidates:
                    selected_match = max(
                        candidates,
                        key=lambda candidate: (
                            candidate.confidence_score,
                            candidate.name_score or 0.0,
                            candidate.sku_score or 0.0,
                        ),
                    )
                    break

            if selected_match is not None:
                results.append(selected_match)
            else:
                results.append(
                    MatchResult(
                        supplier_product=supplier,
                        match_type="NONE",
                        match_label=LABEL_NONE,
                        confidence_score=0.0,
                        confidence_class=MatchConfidence.VERY_LOW,
                        status=ProductStatus.UNMATCHED,
                        match_reasons=[
                            "No selected matching method found a counterpart"
                        ],
                    )
                )
        return results
