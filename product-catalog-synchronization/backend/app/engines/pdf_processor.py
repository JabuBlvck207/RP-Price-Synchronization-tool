"""
PDF extraction pipeline for supplier catalogs.

Supports:
- Text-based PDFs (native text extraction)
- Table-based PDFs (structured tables via pdfplumber / PyMuPDF)
- Scanned PDFs (OCR via Tesseract when available)
- Mixed documents

Extracted rows are converted into the same ProductRecord structure
used by CSV/Excel so the matching engine stays format-agnostic.

Changes from the previous version (Specification v1.6, Section 5.2):
  * Prices are parsed safely (R 1 234,50 / R1,234.50 / 1234.50) into Decimal.
    An unreadable price no longer crashes the whole file; the row is flagged.
  * Every record carries its page and row reference, the extraction method and
    flags in `attributes` (FR-EXT-16, FR-EXT-17).
  * OCR confidence is measured per line. Lines below 80 percent are flagged
    REQUIRES_REVIEW (FR-EXT-15).
  * Rows parsed from free text are flagged REQUIRES_REVIEW, and a SKU must
    contain a digit (headings such as CATALOGUE were becoming SKUs).
  * Header detection uses whole words and distinct fields, not substrings.
  * PyMuPDF table finding and word-position line rebuilding replace the
    "split on two spaces" idea, which fails on most PDFs.
  * Continuation pages of a table (no repeated header) keep their rows.
  * Unmapped columns are kept in raw_data (polars is no longer needed here).
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

from app.models.product import ProductRecord

logger = logging.getLogger(__name__)

# Optional heavy dependencies - degrade gracefully if not installed
try:
    import fitz  # PyMuPDF
    HAS_PYMUPDF = True
except ImportError:
    HAS_PYMUPDF = False

try:
    import pdfplumber
    HAS_PDFPLUMBER = True
except ImportError:
    HAS_PDFPLUMBER = False

try:
    import pytesseract
    from pdf2image import convert_from_bytes
    HAS_OCR = True
except ImportError:
    HAS_OCR = False

# Lines read by OCR below this confidence need review (FR-EXT-15)
OCR_REVIEW_CONFIDENCE = 80.0
_GAP_FOR_COLUMN = 10.0       # points between words that start a new column
_LINE_TOLERANCE = 4.0        # points: words this close vertically are on one line

# Hidden per-row metadata keys (never written to raw_data)
_PAGE, _ROW, _CONF, _FREE = "__page", "__row", "__conf", "__free_text"

# Heuristic column name patterns -> system fields
COLUMN_ALIASES: dict[str, list[str]] = {
    "sku": ["sku", "product code", "product_code", "item code", "item_code", "code", "part number", "part no", "ref", "reference"],
    "product_id": ["id", "product id", "product_id", "item id", "line"],
    "title": ["title", "name", "product name", "product_name", "description", "product description", "item description", "desc"],
    "regular_price": ["regular price", "regular_price", "price", "final price", "net price", "nett price", "trade price", "your price", "selling price", "list price", "unit price", "rrp", "retail price", "cost"],
    "sale_price": ["sale price", "sale_price", "discount price", "promo price", "special price", "offer price"],
    "brand": ["brand", "brands", "manufacturer", "make"],
    "size": ["size", "sizes", "sz"],
    "colour": ["colour", "color", "colours", "colors"],
    "status": ["status", "product status", "availability", "stock status"],
    "product_type": ["type", "product type", "product_type", "category"],
}


# ---------------------------------------------------------------- helpers
def _clean_header(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", str(val).strip())


def _clean_cell(val: Any) -> Optional[str]:
    """Trim and collapse whitespace (a cell split over two lines becomes one line)."""
    if val is None:
        return None
    s = re.sub(r"\s+", " ", str(val)).strip()
    return s if s else None


def _field_hits(text: str) -> int:
    """Number of DISTINCT system fields whose alias appears as a whole word."""
    low = text.lower()
    n = 0
    for aliases in COLUMN_ALIASES.values():
        for a in aliases:
            if re.search(r"(?<![a-z0-9])" + re.escape(a) + r"(?![a-z0-9])", low):
                n += 1
                break
    return n


def _is_header_row(cells: list[Any]) -> bool:
    return _field_hits(" ".join(str(c) for c in cells if c)) >= 2


_GROUPED = re.compile(r"^\d{1,3}( \d{3})+([.,]\d+)?$")


def parse_price(text: Any) -> Optional[Decimal]:
    """Parse a price from supplier text into an exact Decimal, or None.

    Handles: 1234.50 | 1,234.50 | 1 234,50 | R 1 234,50 | R1234,5 | $12.00.
    A single separator followed by exactly three digits (1,234) is read as a
    thousands separator. Text with several separate numbers is rejected
    rather than guessed.
    """
    if text is None:
        return None
    s = re.sub(r"[^\d.,\- ]", "", str(text)).strip()
    if not s or not re.search(r"\d", s):
        return None
    negative = s.startswith("-")
    s = s.lstrip("-").strip()
    if " " in s:
        if not _GROUPED.match(s):
            return None  # for example "6 120.00" (pack size and price): do not guess
        s = s.replace(" ", "")
    if "," in s and "." in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        thou = "." if dec == "," else ","
        s = s.replace(thou, "").replace(dec, ".")
    elif "," in s or "." in s:
        sep = "," if "," in s else "."
        parts = s.split(sep)
        if len(parts) > 2 or (len(parts[1]) == 3 and 1 <= len(parts[0]) <= 3):
            s = "".join(parts)               # thousands separator
        else:
            s = parts[0] + "." + parts[1]    # decimal separator
    try:
        value = Decimal(s)
    except InvalidOperation:
        return None
    return -value if negative else value


def _lines_from_words(words: list[tuple]) -> list[str]:
    """Rebuild text lines from PyMuPDF words, with wide gaps between columns."""
    ordered = sorted(words, key=lambda w: (w[1], w[0]))
    groups: list[list[tuple]] = []
    for w in ordered:
        if groups and abs(w[1] - groups[-1][0][1]) <= _LINE_TOLERANCE:
            groups[-1].append(w)
        else:
            groups.append([w])
    lines = []
    for g in groups:
        g.sort(key=lambda w: w[0])
        parts = [g[0][4]]
        for prev, cur in zip(g, g[1:]):
            parts.append(("   " if cur[0] - prev[2] > _GAP_FOR_COLUMN else " ") + cur[4])
        lines.append("".join(parts))
    return lines


@dataclass
class PDFExtractionResult:
    """Result of extracting structured data from a PDF."""

    success: bool
    method: str  # pdfplumber | pymupdf_tables | pymupdf_text | ocr | failed
    columns: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    page_count: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    ocr_used: bool = False
    confidence_notes: list[str] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.rows)


class PDFProcessor:
    """Extract product tables from supplier PDF catalogs."""

    def __init__(self, source: str = "supplier", ocr_enabled: bool = True):
        self.source = source
        self.ocr_enabled = ocr_enabled and HAS_OCR

    # ------------------------------------------------------------ pipeline
    def process(
        self,
        file_path: str | Path | bytes | io.BytesIO,
        column_mapping: Optional[dict[str, str]] = None,
        file_name: Optional[str] = None,
    ) -> list[ProductRecord]:
        """Full pipeline: extract -> map columns -> ProductRecords."""
        result = self.extract(file_path)
        if not result.success or not result.rows:
            raise ValueError(
                "; ".join(result.errors) or "PDF extraction produced no product rows"
            )
        return self._to_records(result, column_mapping)

    def extract(self, file_path: str | Path | bytes | io.BytesIO) -> PDFExtractionResult:
        """Try several strategies. Prefer a result whose headers are recognised."""
        data = self._read_bytes(file_path)
        warnings: list[str] = []
        errors: list[str] = []
        page_count = self._page_count(data)
        lenient: list[PDFExtractionResult] = []

        def consider(result: PDFExtractionResult) -> Optional[PDFExtractionResult]:
            result.page_count = page_count
            warnings.extend(result.warnings)
            errors.extend(result.errors)
            if result.success and result.row_count > 0:
                if _field_hits(" ".join(result.columns)) >= 2 and self._quality(result) >= 0.5:
                    return result
                lenient.append(result)
            return None

        strategies = []
        if HAS_PDFPLUMBER:
            strategies.append(("pdfplumber", self._extract_pdfplumber))
        if HAS_PYMUPDF:
            strategies.append(("PyMuPDF tables", self._extract_pymupdf_tables))
            strategies.append(("PyMuPDF text", self._extract_pymupdf_text))
        for name, fn in strategies:
            try:
                good = consider(fn(data))
                if good:
                    return good
            except Exception as e:  # one strategy failing must not stop the others
                logger.exception("%s extraction failed", name)
                warnings.append(f"{name} failed: {e}")

        if self.ocr_enabled:
            try:
                ocr = self._extract_ocr(data)
                ocr.ocr_used = True
                good = consider(ocr)
                if good:
                    good.confidence_notes.append("OCR was used - verify SKUs and prices carefully")
                    return good
            except Exception as e:
                logger.exception("OCR extraction failed")
                warnings.append(f"OCR failed: {e}")
        elif not HAS_OCR:
            warnings.append("OCR libraries not installed - scanned PDFs cannot be processed")

        if lenient:
            first = lenient[0]
            first.warnings = warnings + ["Column headers were not recognised: map the columns manually"]
            return first

        return PDFExtractionResult(
            success=False,
            method="failed",
            page_count=page_count,
            warnings=warnings,
            errors=errors or ["Could not extract structured product data from PDF"],
        )

    def _quality(self, result: PDFExtractionResult) -> float:
        """Share of sampled rows that have a SKU and a readable price (0.0 without SKU and price columns).

        Stops a badly split table (merged cells, wrong columns) from being accepted
        when another strategy can read the same PDF properly.
        """
        mapping = self._auto_mapping(result.columns)
        inverse = {sys_field: src for src, sys_field in mapping.items()}
        sku_col, price_col = inverse.get("sku"), inverse.get("regular_price")
        sample = result.rows[:30]
        if not sku_col or not price_col or not sample:
            return 0.0  # no recognisable SKU and price columns: try another strategy first
        good = sum(
            1 for r in sample
            if _clean_cell(r.get(sku_col)) and parse_price(r.get(price_col)) is not None
        )
        return good / len(sample)

    def preview(self, file_path: str | Path | bytes | io.BytesIO) -> dict[str, Any]:
        """Return extraction preview suitable for the column-mapping UI."""
        result = self.extract(file_path)
        suggested = self._auto_mapping(result.columns)
        return {
            "success": result.success,
            "method": result.method,
            "ocr_used": result.ocr_used,
            "page_count": result.page_count,
            "columns": result.columns,
            "row_count": result.row_count,
            "preview": [
                {k: v for k, v in r.items() if not k.startswith("__")} for r in result.rows[:10]
            ],
            "suggested_mapping": suggested,
            "warnings": result.warnings,
            "errors": result.errors,
            "confidence_notes": result.confidence_notes,
        }

    # ------------------------------------------------------------------
    # Extraction strategies
    # ------------------------------------------------------------------
    def _extract_pdfplumber(self, data: bytes) -> PDFExtractionResult:
        rows: list[dict[str, Any]] = []
        columns: list[str] = []
        self._last_header = []

        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for page_num, page in enumerate(pdf.pages, start=1):
                for table in page.extract_tables() or []:
                    self._add_table(table, page_num, rows, columns)

        if not rows:
            return PDFExtractionResult(
                success=False, method="pdfplumber", warnings=["No tables found via pdfplumber"]
            )
        return self._finish(rows, columns, "pdfplumber")

    def _extract_pymupdf_tables(self, data: bytes) -> PDFExtractionResult:
        doc = fitz.open(stream=data, filetype="pdf")
        rows: list[dict[str, Any]] = []
        columns: list[str] = []
        self._last_header = []
        try:
            for page_num, page in enumerate(doc, start=1):
                if not hasattr(page, "find_tables"):
                    return PDFExtractionResult(
                        success=False, method="pymupdf_tables",
                        warnings=["This PyMuPDF version cannot find tables"],
                    )
                for table in page.find_tables().tables:
                    self._add_table(table.extract(), page_num, rows, columns)
        finally:
            doc.close()
        if not rows:
            return PDFExtractionResult(
                success=False, method="pymupdf_tables", warnings=["No tables found via PyMuPDF"]
            )
        return self._finish(rows, columns, "pymupdf_tables")

    def _extract_pymupdf_text(self, data: bytes) -> PDFExtractionResult:
        doc = fitz.open(stream=data, filetype="pdf")
        lines: list[str] = []
        meta: list[tuple[int, int, Optional[float]]] = []
        try:
            for page_num, page in enumerate(doc, start=1):
                page_lines = _lines_from_words(page.get_text("words"))
                for n, line in enumerate(page_lines, start=1):
                    lines.append(line)
                    meta.append((page_num, n, None))
        finally:
            doc.close()

        rows, columns = self._parse_text_as_table(lines, meta)
        if not rows:
            return PDFExtractionResult(
                success=False, method="pymupdf_text",
                warnings=["Could not parse tabular structure from text"],
            )
        return PDFExtractionResult(success=True, method="pymupdf_text", columns=columns, rows=rows)

    def _extract_ocr(self, data: bytes) -> PDFExtractionResult:
        if not HAS_OCR:
            return PDFExtractionResult(success=False, method="ocr", errors=["OCR not available"])

        lines: list[str] = []
        meta: list[tuple[int, int, Optional[float]]] = []
        for page_num, img in enumerate(convert_from_bytes(data, dpi=200), start=1):
            d = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
            grouped: dict[tuple, list[tuple]] = {}
            for i, txt in enumerate(d["text"]):
                if not str(txt).strip():
                    continue
                try:
                    conf = float(d["conf"][i])
                except (TypeError, ValueError):
                    continue
                if conf < 0:
                    continue
                key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
                grouped.setdefault(key, []).append(
                    (d["left"][i], d["top"][i], d["left"][i] + d["width"][i], str(txt), conf)
                )
            page_lines = sorted(grouped.values(), key=lambda g: min(w[1] for w in g))
            for n, g in enumerate(page_lines, start=1):
                g.sort(key=lambda w: w[0])
                text = g[0][3]
                for prev, cur in zip(g, g[1:]):
                    text += ("   " if cur[0] - prev[2] > 25 else " ") + cur[3]
                lines.append(text)
                meta.append((page_num, n, sum(w[4] for w in g) / len(g)))

        rows, columns = self._parse_text_as_table(lines, meta)
        if not rows:
            return PDFExtractionResult(
                success=False, method="ocr",
                warnings=["OCR produced text but no tabular product data detected"],
            )
        return PDFExtractionResult(success=True, method="ocr", columns=columns, rows=rows, ocr_used=True)

    # ------------------------------------------------------------------
    # Table and text parsing
    # ------------------------------------------------------------------
    def _add_table(self, table: list, page_num: int, rows: list, columns: list[str]) -> None:
        """Add one extracted table, with page and row references."""
        if not table:
            return
        first = [_clean_header(c) for c in table[0]]
        if _is_header_row(first):
            header, body = first, table[1:]
            if not columns:
                columns.extend(h for h in header if h)
        elif columns and len(first) >= 2 and len(table[0]) == len(self._last_header):
            # Continuation of a table: no repeated header row, so keep every row
            header, body = self._last_header, table
        else:
            if len([h for h in first if h]) < 2 or len(table) < 2:
                return
            header, body = first, table[1:]  # unknown headers: keep for manual mapping
            if not columns:
                columns.extend(h for h in header if h)
        self._last_header = header
        for row_no, raw_row in enumerate(body, start=1):
            if not raw_row or all(c is None or str(c).strip() == "" for c in raw_row):
                continue
            row_dict: dict[str, Any] = {}
            for i, col in enumerate(header):
                if col:
                    row_dict[col] = _clean_cell(raw_row[i] if i < len(raw_row) else None)
            if any(v for v in row_dict.values()):
                row_dict[_PAGE] = page_num
                row_dict[_ROW] = row_no
                rows.append(row_dict)

    _last_header: list[str] = []

    def _finish(self, rows: list[dict[str, Any]], columns: list[str], method: str) -> PDFExtractionResult:
        all_cols = list(dict.fromkeys(columns + [k for r in rows for k in r if not k.startswith("__")]))
        return PDFExtractionResult(success=True, method=method, columns=all_cols, rows=rows)

    def _parse_text_as_table(
        self, lines: list[str], meta: list[tuple[int, int, Optional[float]]]
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Find a header line, then read the following lines as columns split by wide gaps."""
        header_idx = None
        header_cols: list[str] = []
        for i, line in enumerate(lines):
            if _field_hits(line) >= 2:
                parts = re.split(r"\s{2,}|\t", line.strip())
                if len(parts) >= 2:
                    header_idx, header_cols = i, [_clean_header(p) for p in parts]
                    break

        if header_idx is None:
            return (
                self._parse_lines_as_products(lines, meta),
                ["raw_text", "sku", "title", "regular_price"],
            )

        rows: list[dict[str, Any]] = []
        for i in range(header_idx + 1, len(lines)):
            line = lines[i].strip()
            if not line:
                continue
            parts = re.split(r"\s{2,}|\t", line)
            if len(parts) < 2:
                continue
            row: dict[str, Any] = {}
            for j, col in enumerate(header_cols):
                if col and j < len(parts):
                    row[col] = _clean_cell(parts[j])
            if any(row.values()):
                row[_PAGE], row[_ROW], row[_CONF] = meta[i]
                rows.append(row)
        return rows, [c for c in header_cols if c]

    def _parse_lines_as_products(
        self, lines: list[str], meta: list[tuple[int, int, Optional[float]]]
    ) -> list[dict[str, Any]]:
        """Last resort: SKU-like tokens and prices from free text. Always flagged for review."""
        rows = []
        sku_re = re.compile(r"\b([A-Z0-9][A-Z0-9\-]{3,20})\b")
        price_re = re.compile(r"(?:R|\$|€|£)?\s*(\d+[.,]\d{2})\b")
        for i, line in enumerate(lines):
            line = line.strip()
            if len(line) < 5:
                continue
            skus = [s for s in sku_re.findall(line) if re.search(r"\d", s)]  # must contain a digit
            prices = price_re.findall(line)
            if not skus and not prices:
                continue
            page, row_no, conf = meta[i]
            rows.append({
                "raw_text": line,
                "sku": skus[0] if skus else None,
                "title": line,
                "regular_price": prices[0] if prices else None,
                _PAGE: page, _ROW: row_no, _CONF: conf, _FREE: True,
            })
        return rows

    # ------------------------------------------------------------------
    # Records
    # ------------------------------------------------------------------
    @staticmethod
    def _auto_mapping(columns: list[str]) -> dict[str, str]:
        """source column -> system field, from header names."""
        lower = {c.lower().strip(): c for c in columns}
        mapping: dict[str, str] = {}
        for sys_field, aliases in COLUMN_ALIASES.items():
            for alias in aliases:
                if alias in lower and lower[alias] not in mapping:
                    mapping[lower[alias]] = sys_field
                    break
        return mapping

    def _to_records(
        self, extraction: PDFExtractionResult, column_mapping: Optional[dict[str, str]]
    ) -> list[ProductRecord]:
        mapping = (
            {src: sys for src, sys in column_mapping.items() if src in extraction.columns}
            if column_mapping
            else self._auto_mapping(extraction.columns)
        )
        col_for: dict[str, str] = {}
        for src, sys_field in mapping.items():
            col_for.setdefault(sys_field, src)  # first column wins if two map to one field

        def get(row: dict[str, Any], sys_field: str) -> Optional[str]:
            col = col_for.get(sys_field)
            return _clean_cell(row.get(col)) if col else None

        records = []
        for idx, row in enumerate(extraction.rows, start=1):
            flags: list[str] = []
            sku = get(row, "sku")
            reg_text, sale_text = get(row, "regular_price"), get(row, "sale_price")
            regular, sale = parse_price(reg_text), parse_price(sale_text)

            if not sku:
                flags.append("MISSING_SKU")
            if reg_text is None:
                flags.append("MISSING_PRICE")
            elif regular is None:
                flags.append("INVALID_PRICE")
            if sale_text is not None and sale is None:
                flags.append("INVALID_SALE_PRICE")
            conf = row.get(_CONF)
            if extraction.ocr_used:
                flags.append("OCR")
                if conf is not None and conf < OCR_REVIEW_CONFIDENCE:
                    flags.append("LOW_OCR_CONFIDENCE")
            if row.get(_FREE):
                flags.append("FREE_TEXT_ROW")

            needs_review = any(
                f in flags
                for f in ("MISSING_SKU", "MISSING_PRICE", "INVALID_PRICE", "INVALID_SALE_PRICE",
                          "LOW_OCR_CONFIDENCE", "FREE_TEXT_ROW")
            )
            records.append(
                ProductRecord(
                    source=self.source,
                    row_index=idx,
                    sku=sku,
                    product_id=get(row, "product_id"),
                    title=get(row, "title"),
                    product_type=get(row, "product_type"),
                    regular_price=regular,
                    sale_price=sale,
                    brand=get(row, "brand"),
                    status=get(row, "status"),
                    size=get(row, "size"),
                    colour=get(row, "colour"),
                    model=get(row, "model"),
                    parent_sku=get(row, "parent_sku"),
                    attributes={
                        "source_page": row.get(_PAGE),
                        "source_row": row.get(_ROW),
                        "extraction_method": extraction.method,
                        "ocr_confidence": round(conf, 1) if conf is not None else None,
                        "price_text": reg_text,
                        "flags": flags,
                        "requires_review": needs_review,
                    },
                    raw_data={k: v for k, v in row.items() if not k.startswith("__") and v is not None},
                )
            )
        return records

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _read_bytes(self, file_path: str | Path | bytes | io.BytesIO) -> bytes:
        if isinstance(file_path, bytes):
            return file_path
        if isinstance(file_path, io.BytesIO):
            return file_path.getvalue()
        return Path(file_path).read_bytes()

    def _page_count(self, data: bytes) -> int:
        if HAS_PYMUPDF:
            try:
                doc = fitz.open(stream=data, filetype="pdf")
                n = len(doc)
                doc.close()
                return n
            except Exception:
                pass
        if HAS_PDFPLUMBER:
            try:
                with pdfplumber.open(io.BytesIO(data)) as pdf:
                    return len(pdf.pages)
            except Exception:
                pass
        return 0
