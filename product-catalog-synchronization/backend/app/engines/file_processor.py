
"""File loading and initial extraction for CSV and Excel files.

Supports:
- CSV files with common encodings and delimiters
- Excel .xlsx files using openpyxl
- Legacy Excel .xls files using xlrd
- File paths, bytes and in-memory uploaded files

PDF processing is handled by PDFProcessor.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Optional

import pandas as pd
import polars as pl

from app.models.product import ProductRecord


SYSTEM_FIELDS = [
    "sku",
    "product_id",
    "title",
    "product_type",
    "regular_price",
    "sale_price",
    "brand",
    "status",
    "size",
    "colour",
    "model",
    "parent_sku",
]


class FileProcessor:
    """Loads CSV / Excel files into ProductRecord objects."""

    SUPPORTED_EXTENSIONS = {".csv", ".xlsx", ".xls", ".pdf"}

    def __init__(self, source: str = "supplier"):
        if source not in ("supplier", "woobe"):
            raise ValueError("source must be 'supplier' or 'woobe'")
        self.source = source

    def detect_format(self, file_path: str | Path) -> str:
        ext = Path(file_path).suffix.lower()

        if ext == ".csv":
            return "csv"
        if ext in (".xlsx", ".xls"):
            return "excel"
        if ext == ".pdf":
            return "pdf"

        raise ValueError(
            f"Unsupported file format: {ext}. "
            "Supported formats: CSV, XLSX, XLS."
        )

    def _get_file_bytes(self, file_path) -> bytes:
        """Read uploaded files safely without relying on stream position."""

        if isinstance(file_path, bytes):
            return file_path

        if isinstance(file_path, bytearray):
            return bytes(file_path)

        if isinstance(file_path, io.BytesIO):
            return file_path.getvalue()

        if hasattr(file_path, "read"):
            if hasattr(file_path, "seek"):
                file_path.seek(0)

            data = file_path.read()

            if hasattr(file_path, "seek"):
                file_path.seek(0)

            return data

        raise ValueError("Invalid file input. Expected a path or file bytes.")

    def _load_csv(self, file_data) -> pd.DataFrame:
        """Read CSV files with encoding and delimiter detection."""

        encodings = ["utf-8-sig", "utf-8", "cp1252", "latin1"]
        last_error = None

        for encoding in encodings:
            try:
                return pd.read_csv(
                    file_data,
                    dtype=object,
                    encoding=encoding,
                    sep=None,
                    engine="python",
                )
            except (UnicodeDecodeError, pd.errors.ParserError) as exc:
                last_error = exc

                if hasattr(file_data, "seek"):
                    file_data.seek(0)

        raise ValueError(f"Unable to read CSV file: {last_error}")

    def _load_excel(
        self,
        file_data,
        extension: str,
    ) -> pd.DataFrame:
        """Read modern and legacy Excel files using the correct engine."""

        if extension == ".xlsx":
            engine = "openpyxl"
        elif extension == ".xls":
            engine = "xlrd"
        else:
            raise ValueError(f"Unsupported Excel extension: {extension}")

        try:
            return pd.read_excel(
                file_data,
                engine=engine,
                dtype=object,
            )
        except ImportError as exc:
            raise ValueError(
                f"Missing Excel dependency for {extension} files. "
                f"Install the required package: "
                f"{'openpyxl' if extension == '.xlsx' else 'xlrd'}"
            ) from exc
        except Exception as exc:
            raise ValueError(f"Unable to read Excel file: {exc}") from exc

    def _to_polars(self, dataframe: pd.DataFrame) -> pl.DataFrame:
        """Convert pandas data safely into a Polars DataFrame."""

        if dataframe is None:
            raise ValueError("The uploaded file could not be read.")

        if dataframe.empty and len(dataframe.columns) == 0:
            raise ValueError("The uploaded file contains no columns.")

        # Normalize and make column names unique.
        original_columns = [
            str(column).strip() if column is not None else ""
            for column in dataframe.columns
        ]

        seen = {}
        clean_columns = []

        for column in original_columns:
            name = column or "unnamed_column"

            if name in seen:
                seen[name] += 1
                name = f"{name}_{seen[name]}"
            else:
                seen[name] = 0

            clean_columns.append(name)

        dataframe.columns = clean_columns

        # Convert missing values to None.
        data = {}

        for column in dataframe.columns:
            values = []

            for value in dataframe[column].tolist():
                if pd.isna(value):
                    values.append(None)
                elif hasattr(value, "item"):
                    values.append(value.item())
                else:
                    values.append(value)

            data[column] = values

        try:
            return pl.DataFrame(
                data,
                infer_schema_length=None,
                strict=False,
            )
        except Exception as exc:
            raise ValueError(
                f"Unable to convert uploaded file into a DataFrame: {exc}"
            ) from exc

    def load_dataframe(
        self,
        file_path,
        file_name: Optional[str] = None,
    ) -> pl.DataFrame:
        """Load a CSV or Excel file from disk or memory."""

        if isinstance(file_path, (str, Path)):
            path = Path(file_path)

            if not path.exists():
                raise FileNotFoundError(f"File not found: {path}")

            extension = path.suffix.lower()

            if extension not in self.SUPPORTED_EXTENSIONS - {".pdf"}:
                raise ValueError(f"Unsupported extension: {extension}")

            file_data = path
        else:
            if not file_name:
                raise ValueError(
                    "file_name is required when loading uploaded files."
                )

            extension = Path(file_name).suffix.lower()

            if extension not in self.SUPPORTED_EXTENSIONS - {".pdf"}:
                raise ValueError(f"Unsupported extension: {extension}")

            file_data = io.BytesIO(self._get_file_bytes(file_path))

        if extension == ".csv":
            dataframe = self._load_csv(file_data)

        elif extension in (".xlsx", ".xls"):
            dataframe = self._load_excel(file_data, extension)

        else:
            raise ValueError(f"Unsupported extension: {extension}")

        if dataframe.empty:
            raise ValueError("The uploaded file contains no product rows.")

        return self._to_polars(dataframe)

    def get_columns(self, df: pl.DataFrame) -> list[str]:
        return df.columns

    def apply_column_mapping(
        self,
        df: pl.DataFrame,
        column_mapping: dict[str, str],
    ) -> pl.DataFrame:
        """Map source columns to standard system fields."""

        rename_map = {}

        for source_column, system_field in column_mapping.items():
            if source_column in df.columns:
                if system_field not in SYSTEM_FIELDS:
                    continue

                if system_field not in rename_map.values():
                    rename_map[source_column] = system_field

        if not rename_map:
            return self._auto_map_columns(df)

        return df.select(list(rename_map.keys())).rename(rename_map)

    def _auto_map_columns(self, df: pl.DataFrame) -> pl.DataFrame:
        """Automatically detect common supplier column headers."""

        lower_cols = {
            str(column).lower().strip().replace("_", " "): column
            for column in df.columns
        }

        candidates = {
            "sku": [
                "sku", "product code", "item code", "code",
                "supplier code", "article number",
            ],
            "product_id": [
                "id", "product id", "item id",
            ],
            "title": [
                "title", "name", "product name",
                "description", "product description",
            ],
            "regular_price": [
                "regular price", "price", "selling price",
                "list price", "unit price",
            ],
            "sale_price": [
                "sale price", "discount price", "promo price",
            ],
            "brand": [
                "brand", "brands", "manufacturer",
            ],
            "size": [
                "size", "sizes",
            ],
            "colour": [
                "colour", "color", "colours", "colors",
            ],
            "status": [
                "status", "product status",
            ],
            "product_type": [
                "type", "product type",
            ],
            "model": [
                "model", "model number",
            ],
            "parent_sku": [
                "parent sku", "parent product sku",
            ],
        }

        mapping = {}

        for system_field, names in candidates.items():
            for candidate in names:
                if candidate in lower_cols:
                    source_column = lower_cols[candidate]

                    if source_column not in mapping:
                        mapping[source_column] = system_field

                    break

        if not mapping:
            return df

        return df.select(list(mapping.keys())).rename(mapping)

    def to_product_records(
        self,
        df: pl.DataFrame,
        column_mapping: Optional[dict[str, str]] = None,
    ) -> list[ProductRecord]:

        if column_mapping:
            df = self.apply_column_mapping(df, column_mapping)
        else:
            df = self._auto_map_columns(df)

        # Add missing system fields.
        missing_fields = [
            pl.lit(None).alias(field)
            for field in SYSTEM_FIELDS
            if field not in df.columns
        ]

        if missing_fields:
            df = df.with_columns(missing_fields)

        records = []

        for index, row in enumerate(df.to_dicts()):

            raw = {
                key: value
                for key, value in row.items()
                if key not in SYSTEM_FIELDS or value is not None
            }

            record = ProductRecord(
                source=self.source,
                row_index=index + 1,
                sku=row.get("sku"),
                product_id=row.get("product_id"),
                title=row.get("title"),
                product_type=row.get("product_type"),
                regular_price=row.get("regular_price"),
                sale_price=row.get("sale_price"),
                brand=row.get("brand"),
                status=row.get("status"),
                size=row.get("size"),
                colour=row.get("colour"),
                model=row.get("model"),
                parent_sku=row.get("parent_sku"),
                attributes={},
                raw_data=raw,
            )

            records.append(record)

        return records

    def process(
        self,
        file_path,
        column_mapping: Optional[dict[str, str]] = None,
        file_name: Optional[str] = None,
    ) -> list[ProductRecord]:
        """Load, map and convert uploaded files into product records."""

        name = file_name or (
            str(file_path)
            if isinstance(file_path, (str, Path))
            else ""
        )

        if name.lower().endswith(".pdf"):
            from app.engines.pdf_processor import PDFProcessor

            return PDFProcessor(source=self.source).process(
                file_path,
                column_mapping=column_mapping,
                file_name=file_name,
            )

        df = self.load_dataframe(
            file_path,
            file_name=file_name,
        )

        return self.to_product_records(
            df,
            column_mapping=column_mapping,
        )
