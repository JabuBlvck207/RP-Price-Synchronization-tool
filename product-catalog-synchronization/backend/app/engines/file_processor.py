"""File processor: reads supplier and WOOBE files into ProductRecords.

Reads EVERY common spreadsheet format, whatever the file is called:

    .xlsx .xlsm .xltx .xltm   Excel 2007+   (openpyxl)
    .xls                      Excel 97-2003 (xlrd)
    .xlsb                     Excel binary  (pyxlsb)
    .ods                      OpenDocument  (pandas + odfpy)
    .csv .tsv .txt            delimited text (encoding and delimiter detected)
    .pdf                      handed to PDFProcessor

The format is detected from the file CONTENT, not the extension, so an old
.xls saved as ".xlsx" (or the other way round) still opens.

Rules (Specification v1.6, Section 5.2):
  * Nothing is guessed from data types. Every cell is read as text, so a SKU
    such as 00123 never becomes 123 and a price never becomes a float.
  * raw_data keeps every original cell EXACTLY as read (all columns, not only
    the mapped ones), so woocommerce_updated.csv can be written back without
    changing descriptions, HTML, line breaks or leading zeros.
  * Prices become exact Decimals. An unreadable price never crashes the file:
    the row is flagged.
  * All visible sheets with recognisable product headers are read by default.
    Pass sheet_name to limit processing to one sheet.
  * Title rows above the header are skipped.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional

from app.models.product import ProductRecord
from app.engines.pdf_processor import (
    COLUMN_ALIASES,
    PDFProcessor,
    _clean_cell,
    _field_hits,
    parse_price,
)

logger = logging.getLogger(__name__)

# WooCommerce / WOOBE exports use a "Parent" column for variations
ALIASES: dict[str, list[str]] = {
    **COLUMN_ALIASES,
    "parent_sku": ["parent", "parent sku", "parent_sku", "parent code"],
}

# Standard system fields that users map source columns onto
SYSTEM_FIELDS = [
    "sku", "product_id", "title", "product_type", "regular_price", "sale_price",
    "brand", "status", "size", "colour", "model", "parent_sku",
]

EXCEL_EXTENSIONS = {".xlsx", ".xlsm", ".xltx", ".xltm", ".xls", ".xlsb", ".ods"}
TEXT_EXTENSIONS = {".csv", ".tsv", ".txt"}

_HEADER_SEARCH_ROWS = 20
_PREVIEW_ROWS = 10
_SIZE_NAMES = {"size", "sizes"}
_COLOUR_NAMES = {"colour", "color", "colours", "colors"}


class FileProcessingError(ValueError):
    """The file could not be read into product records."""


# ----------------------------------------------------------- detection
def _sniff(data: bytes) -> str:
    """Detect the real format from the first bytes: xlsx, xlsb, xls, ods, pdf, html or csv."""
    if data.startswith(b"%PDF"):
        return "pdf"
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        return "xls"  # OLE2 container (a password-protected .xlsx is also OLE2)
    if data.startswith(b"PK"):
        try:
            names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
        except zipfile.BadZipFile:
            raise FileProcessingError("The file looks like a spreadsheet but is damaged (bad zip).")
        if "xl/workbook.bin" in names:
            return "xlsb"
        if "content.xml" in names and "mimetype" in names:
            return "ods"
        return "xlsx"
    if data[:512].lstrip().lower().startswith((b"<html", b"<!doctype html", b"<table", b"<?xml")):
        return "html"
    return "csv"


# ------------------------------------------------------------- reading
def _decode(data: bytes) -> tuple[str, str]:
    """Decode text: UTF-8 (with or without BOM), then Windows-1252, then Latin-1."""
    try:
        return data.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1252"), "cp1252"
    except UnicodeDecodeError:
        return data.decode("latin-1"), "latin-1"


def _detect_delimiter(text: str) -> str:
    sample = text[:8192]
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        lines = sample.splitlines()
        first = lines[0] if lines else ""
        counts = {d: first.count(d) for d in (",", ";", "\t", "|")}
        best = max(counts, key=counts.get)
        return best if counts[best] > 0 else ","


def _cell_to_text(value: Any) -> str:
    """Spreadsheet cell value -> text, without scientific notation or lost precision."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value:  # NaN
            return ""
        if value == int(value) and abs(value) < 1e15:
            return str(int(value))
        return format(Decimal(repr(value)), "f")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _xlsx_cell_text(cell: Any) -> str:
    """openpyxl cell -> text. Restores zero padding from formats such as 00000."""
    v = cell.value
    fmt = getattr(cell, "number_format", "") or ""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and re.fullmatch(r"0+", fmt) \
            and v == int(v):
        return str(int(v)).zfill(len(fmt))
    return _cell_to_text(v)


def _pick_header(rows: list[list[str]]) -> int:
    """First row with two recognised column names, else the first non-empty row."""
    for i, row in enumerate(rows[:_HEADER_SEARCH_ROWS]):
        if _field_hits(" ".join(c for c in row if c)) >= 2:
            return i
    for i, row in enumerate(rows[:_HEADER_SEARCH_ROWS]):
        if any(str(c).strip() for c in row):
            return i
    return 0


def _unique_headers(header: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for i, h in enumerate(header, start=1):
        name = re.sub(r"\s+", " ", str(h or "")).strip() or f"Column {i}"
        seen[name] = seen.get(name, 0) + 1
        out.append(name if seen[name] == 1 else f"{name} ({seen[name]})")
    return out


def _drop_blank(grid: list[list[str]]) -> list[list[str]]:
    return [r for r in grid if any(str(c).strip() for c in r)]


class FileProcessor:
    """Reads a product file into a list of ProductRecord."""

    SUPPORTED_EXTENSIONS = EXCEL_EXTENSIONS | TEXT_EXTENSIONS | {".pdf"}

    # Which package reads which Excel type (kept for code that reads this table)
    EXCEL_ENGINES = {
        ".xlsx": "openpyxl", ".xlsm": "openpyxl", ".xltx": "openpyxl", ".xltm": "openpyxl",
        ".xls": "xlrd", ".xlsb": "pyxlsb", ".ods": "odf",
    }

    def __init__(self, source: str = "supplier", ocr_enabled: bool = True):
        """
        Args:
            source: "supplier" or "woobe"
        """
        if source not in ("supplier", "woobe"):
            raise ValueError("source must be 'supplier' or 'woobe'")
        self.source = source
        self.ocr_enabled = ocr_enabled
        self.last_warnings: list[str] = []  # notes from the last process() call

    # ------------------------------------------------------------ public
    def detect_format(self, file_path: str | Path) -> str:
        """Return 'csv', 'excel' or 'pdf'. The file content decides, the extension is the fallback."""
        path = Path(file_path)
        ext = path.suffix.lower()
        if path.exists():
            kind = _sniff(path.read_bytes())
        elif ext in self.SUPPORTED_EXTENSIONS:
            kind = "pdf" if ext == ".pdf" else "csv" if ext in TEXT_EXTENSIONS else "xlsx"
        else:
            raise ValueError(
                f"Unsupported file format: {ext}. Supported: {', '.join(sorted(self.SUPPORTED_EXTENSIONS))}"
            )
        if kind == "pdf":
            return "pdf"
        return "csv" if kind == "csv" else "excel"

    def list_sheets(
        self, file_path: str | Path | bytes | io.BytesIO, file_name: Optional[str] = None
    ) -> list[str]:
        """Sheet names of a workbook (empty for CSV and PDF). For a sheet picker in the UI."""
        data = self._read_bytes(file_path)
        kind = _sniff(data)
        if kind not in ("xlsx", "xls", "xlsb", "ods"):
            return []
        names, _ = self._open_workbook(kind, data)
        return names

    def process(
        self,
        file_path: str | Path | bytes | io.BytesIO,
        column_mapping: Optional[dict[str, str]] = None,
        file_name: Optional[str] = None,
        sheet_name: Optional[str] = None,
    ) -> list[ProductRecord]:
        """Read the file and return one ProductRecord per product row."""
        data = self._read_bytes(file_path)
        kind = _sniff(data)
        if kind == "pdf":
            return PDFProcessor(source=self.source, ocr_enabled=self.ocr_enabled).process(
                data, column_mapping=column_mapping, file_name=file_name
            )
        columns, rows, info = self._read_table(data, kind, sheet_name)
        if not rows:
            raise FileProcessingError("The file has column headers but no product rows")
        records = self._to_records(columns, rows, column_mapping, kind)
        self.last_warnings.extend(info.get("warnings", []))
        return records

    def preview(
        self,
        file_path: str | Path | bytes | io.BytesIO,
        file_name: Optional[str] = None,
        sheet_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """Detection result for the preview and column-mapping screens (WF-04, WF-05)."""
        data = self._read_bytes(file_path)
        try:
            kind = _sniff(data)
            if kind == "pdf":
                return PDFProcessor(source=self.source, ocr_enabled=self.ocr_enabled).preview(data)
            columns, rows, info = self._read_table(data, kind, sheet_name)
        except Exception as e:
            logger.exception("Preview failed")
            return {"success": False, "file_type": None, "columns": [], "row_count": 0,
                    "preview": [], "suggested_mapping": {}, "warnings": [], "errors": [str(e)]}
        warnings = list(info.get("warnings", []))
        if not rows:
            warnings.append("No product rows found below the header")
        elif self.source == "supplier":
            col_for = self._field_columns(columns, None)
            ignored = sum(1 for r in rows if self._is_heading_row(r, col_for))
            if ignored:
                warnings.append(
                    f"{ignored} row(s) with no price and no description will be ignored (headings or notes)."
                )
        return {
            "success": bool(rows),
            "file_type": kind,
            "columns": columns,
            "row_count": len(rows),
            "preview": rows[:_PREVIEW_ROWS],
            "suggested_mapping": self._auto_mapping(columns),
            "warnings": warnings,
            "errors": [],
            **{k: v for k, v in info.items() if k != "warnings"},
        }

    # ---- methods kept for existing callers (all values are text, nothing is guessed) ----
    def load_dataframe(
        self,
        file_path: str | Path | bytes | io.BytesIO,
        file_name: Optional[str] = None,
        sheet_name: Optional[str] = None,
    ):
        """Load a CSV or Excel file into a Polars DataFrame of TEXT columns."""
        import polars as pl

        data = self._read_bytes(file_path)
        columns, rows, info = self._read_table(data, _sniff(data), sheet_name)
        self.last_warnings = list(info.get("warnings", []))
        return pl.DataFrame(
            {c: [r.get(c) for r in rows] for c in columns},
            schema={c: pl.Utf8 for c in columns},
        )

    def get_columns(self, df: Any) -> list[str]:
        return list(df.columns)

    def apply_column_mapping(self, df: Any, column_mapping: dict[str, str]) -> Any:
        """Rename source columns to system fields (keeps only the mapped columns)."""
        rename_map = {s: t for s, t in column_mapping.items() if s in df.columns}
        if not rename_map:
            rename_map = self._auto_mapping(list(df.columns))
        if not rename_map:
            return df
        return df.select(list(rename_map.keys())).rename(rename_map)

    def to_product_records(self, df: Any, column_mapping: Optional[dict[str, str]] = None) -> list[ProductRecord]:
        """Convert a DataFrame (from load_dataframe) into ProductRecords."""
        columns = list(df.columns)
        rows = [{c: ("" if v is None else str(v)) for c, v in r.items()} for r in df.to_dicts()]
        return self._to_records(columns, rows, column_mapping, "dataframe")

    # ------------------------------------------------------------ reading
    @staticmethod
    def _read_bytes(file_path: Any) -> bytes:
        if isinstance(file_path, bytes):
            return file_path
        if isinstance(file_path, io.BytesIO):
            return file_path.getvalue()
        return Path(file_path).read_bytes()

    def _open_workbook(self, kind: str, data: bytes) -> tuple[list[str], Callable[[str], list[list[str]]]]:
        """Return (visible sheet names, function that reads one sheet into a text grid)."""
        try:
            if kind == "xlsx":
                from openpyxl import load_workbook

                wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
                names = [ws.title for ws in wb.worksheets if getattr(ws, "sheet_state", "visible") == "visible"]

                def read(name: str) -> list[list[str]]:
                    ws = wb[name]
                    try:
                        ws.reset_dimensions()  # some tools write a wrong sheet size
                    except Exception:
                        pass
                    return [[_xlsx_cell_text(c) for c in row] for row in ws.iter_rows()]

                return names or wb.sheetnames, read

            if kind == "xls":
                import xlrd

                book = xlrd.open_workbook(file_contents=data, on_demand=True)
                names = [s.name for s in book.sheets() if getattr(s, "visibility", 0) == 0] or book.sheet_names()

                def read(name: str) -> list[list[str]]:
                    sh = book.sheet_by_name(name)
                    grid = []
                    for r in range(sh.nrows):
                        row = []
                        for c in range(sh.ncols):
                            cell = sh.cell(r, c)
                            if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
                                row.append("")
                            elif cell.ctype == xlrd.XL_CELL_DATE:
                                row.append(xlrd.xldate_as_datetime(cell.value, book.datemode).isoformat())
                            elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                                row.append("true" if cell.value else "false")
                            else:
                                row.append(_cell_to_text(cell.value))
                        grid.append(row)
                    return grid

                return names, read

            if kind == "xlsb":
                from pyxlsb import open_workbook

                wb = open_workbook(io.BytesIO(data))
                names = list(wb.sheets)

                def read(name: str) -> list[list[str]]:
                    with wb.get_sheet(name) as sh:
                        return [[_cell_to_text(c.v) for c in row] for row in sh.rows()]

                return names, read

            if kind == "ods":
                import pandas as pd

                sheets = pd.read_excel(io.BytesIO(data), sheet_name=None, header=None,
                                       dtype=object, engine="odf")
                return list(sheets), lambda name: [
                    [_cell_to_text(v) for v in row] for row in sheets[name].values.tolist()
                ]
        except ImportError as e:
            pkg = {"xlsx": "openpyxl", "xls": "xlrd", "xlsb": "pyxlsb", "ods": "pandas odfpy"}[kind]
            raise FileProcessingError(
                f"Reading .{kind} files needs a Python package that is not installed. "
                f"Run: pip install {pkg}"
            ) from e
        except zipfile.BadZipFile as e:
            raise FileProcessingError("The Excel file is damaged and cannot be opened.") from e
        except Exception as e:
            text = str(e).lower()
            if "encrypt" in text or "password" in text or "expected bof" in text or "unsupported format" in text:
                raise FileProcessingError(
                    "The Excel file could not be opened. It may be password-protected or damaged. "
                    "Remove the password in Excel, save it again and upload it."
                ) from e
            raise FileProcessingError(f"The Excel file could not be read: {e}") from e
        raise FileProcessingError(f"Unsupported spreadsheet type: {kind}")

    def _read_table(
        self, data: bytes, kind: str, sheet_name: Optional[str]
    ) -> tuple[list[str], list[dict[str, Any]], dict[str, Any]]:
        """Return (columns, rows, info). Each row maps column name -> original text."""
        warnings: list[str] = []
        info: dict[str, Any] = {}

        if kind == "html":
            raise FileProcessingError(
                "This file is a web page saved with an Excel extension. Open it in Excel, "
                "save it as .xlsx or .csv and upload it again."
            )

        if kind == "csv":
            text, encoding = _decode(data)
            delimiter = _detect_delimiter(text)
            grid = _drop_blank(list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)))
            info.update(encoding=encoding, delimiter=delimiter)
        else:
            names, read = self._open_workbook(kind, data)
            info["sheets"] = names
            if sheet_name:
                if sheet_name not in names:
                    raise FileProcessingError(
                        f"Sheet '{sheet_name}' was not found. Sheets in this file: {', '.join(names)}"
                    )
                selected = [(sheet_name, _drop_blank(read(sheet_name)))]
            else:
                fallback: Optional[tuple[str, list[list[str]]]] = None
                selected: list[tuple[str, list[list[str]]]] = []
                for name in names:
                    candidate = _drop_blank(read(name))
                    if not candidate:
                        continue
                    h = _pick_header(candidate)
                    field_hits = _field_hits(" ".join(c for c in candidate[h] if c))
                    good = field_hits >= 1 and len(candidate) > h + 1
                    if good:
                        selected.append((name, candidate))
                        if field_hits == 1:
                            warnings.append(
                                f"Sheet '{name}' was included because it has a partial product header; "
                                "review its column mapping."
                            )
                    if fallback is None:
                        fallback = (name, candidate)
                if not selected and fallback is not None:
                    selected = [fallback]
                if len(selected) > 1:
                    warnings.append(
                        f"Product data found on {len(selected)} sheets: "
                        f"{', '.join(name for name, _ in selected)}."
                    )
            info["sheet"] = selected[0][0] if len(selected) == 1 else None
            info["selected_sheets"] = [name for name, _ in selected]

        if kind == "csv":
            selected = [("", grid)]
        if not selected or not any(grid for _, grid in selected):
            raise FileProcessingError("The file is empty")

        columns: list[str] = []
        rows: list[dict[str, Any]] = []
        header_rows: list[int] = []
        for _, grid in selected:
            if not grid:
                continue
            h = _pick_header(grid)
            sheet_columns = _unique_headers(grid[h])
            header_rows.append(h + 1)
            if h > 0:
                warnings.append(
                    f"Header found on row {h + 1}. The {h} row(s) above it were ignored."
                )
            width = len(sheet_columns)
            columns.extend(c for c in sheet_columns if c not in columns)
            for raw in grid[h + 1:]:
                cells = list(raw) + [""] * (width - len(raw))
                rows.append({sheet_columns[i]: cells[i] for i in range(width)})
        info["header_row"] = header_rows[0] if len(header_rows) == 1 else header_rows
        info["warnings"] = warnings
        return columns, rows, info

    # ------------------------------------------------------------ mapping
    @staticmethod
    def _auto_mapping(columns: list[str]) -> dict[str, str]:
        """source column -> system field, from header names (first alias wins)."""
        lower = {c.lower().strip(): c for c in columns}
        mapping: dict[str, str] = {}
        for sys_field, aliases in ALIASES.items():
            for alias in aliases:
                if alias in lower and lower[alias] not in mapping:
                    mapping[lower[alias]] = sys_field
                    break
        return mapping

    @staticmethod
    def suggest_column_mapping(columns: list[str]) -> dict[str, str]:
        """Suggest source-to-system column mappings for UI/API clients."""
        mapping = FileProcessor._auto_mapping(list(columns))
        return {source: system for source, system in mapping.items()}

    @staticmethod
    def _woo_attribute(raw: dict[str, Any], wanted: set[str]) -> Optional[str]:
        """WooCommerce 'Attribute N name' / 'Attribute N value(s)' pairs (size, colour)."""
        for key, value in raw.items():
            m = re.match(r"^attribute (\d+) name$", key.strip().lower())
            if m and str(value).strip().lower() in wanted:
                v = _clean_cell(raw.get(f"Attribute {m.group(1)} value(s)"))
                if v and "," not in v:  # a list of values belongs to the parent, not a variation
                    return v
        return None

    # ------------------------------------------------------------ records
    @staticmethod
    def _field_columns(
        columns: list[str], column_mapping: Optional[dict[str, str]]
    ) -> dict[str, list[str]]:
        """system field -> source columns, from user mappings and recognised headers."""
        mapping = FileProcessor._auto_mapping(columns)
        for system_field, aliases in ALIASES.items():
            for column in columns:
                if column.lower().strip() in aliases and column not in mapping:
                    mapping[column] = system_field
        if column_mapping:
            mapping.update({src: sys for src, sys in column_mapping.items() if src in columns})
        col_for: dict[str, list[str]] = {}
        for src, sys_field in mapping.items():
            col_for.setdefault(sys_field, []).append(src)
        return col_for

    @staticmethod
    def _is_heading_row(raw: dict[str, Any], col_for: dict[str, list[str]]) -> bool:
        """A supplier row with no price and no product description is a section heading or a note.

        Example: 'HAND & ARM PROTECTION' sits in the code column but has no description or price.
        Rows with a product identifier are kept and flagged, even when other product fields
        are missing, so incomplete catalog entries are not silently lost.
        """
        def blank(field: str) -> bool:
            return not any(_clean_cell(raw.get(col)) for col in col_for.get(field, []))
        has_identifier = not blank("sku") or not blank("product_id")
        return (
            not has_identifier
            and blank("regular_price")
            and blank("sale_price")
            and blank("title")
        )

    def _to_records(
        self,
        columns: list[str],
        rows: list[dict[str, Any]],
        column_mapping: Optional[dict[str, str]],
        kind: str,
    ) -> list[ProductRecord]:
        col_for = self._field_columns(columns, column_mapping)
        is_supplier = self.source == "supplier"

        records: list[ProductRecord] = []
        ignored = 0
        self.last_warnings = []
        for idx, raw in enumerate(rows, start=1):   # idx = row number below the header
            if is_supplier and self._is_heading_row(raw, col_for):
                ignored += 1                         # heading or note row: not a product
                continue

            def get(field: str) -> Optional[str]:
                for col in col_for.get(field, []):
                    value = _clean_cell(raw.get(col))
                    if value is not None:
                        return value
                return None

            sku = get("sku")
            reg_text, sale_text = get("regular_price"), get("sale_price")
            regular, sale = parse_price(reg_text), parse_price(sale_text)
            size = get("size") or self._woo_attribute(raw, _SIZE_NAMES)
            colour = get("colour") or self._woo_attribute(raw, _COLOUR_NAMES)

            flags: list[str] = []
            if not sku:
                flags.append("MISSING_SKU")
            if reg_text is None:
                flags.append("MISSING_PRICE")
            elif regular is None:
                flags.append("INVALID_PRICE")
            if sale_text is not None and sale is None:
                flags.append("INVALID_SALE_PRICE")

            records.append(
                ProductRecord(
                    source=self.source,
                    row_index=idx,
                    sku=sku,
                    product_id=get("product_id"),
                    title=get("title"),
                    product_type=get("product_type"),
                    regular_price=regular,
                    sale_price=sale,
                    brand=get("brand"),
                    status=get("status"),
                    size=size,
                    colour=colour,
                    model=get("model"),
                    parent_sku=get("parent_sku"),
                    attributes={
                        "source_row": idx,
                        "extraction_method": kind,
                        "price_text": reg_text,
                        "flags": flags,
                        "requires_review": is_supplier and bool(flags),
                    },
                    raw_data=raw,
                )
            )
        if ignored:
            self.last_warnings.append(
                f"{ignored} row(s) with no price and no description were ignored (headings or notes)."
            )
        return records