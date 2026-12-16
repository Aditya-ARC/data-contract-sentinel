"""Format readers: turn any vendor file into a table of strings.

After this step the pipeline no longer cares whether the data arrived as CSV,
JSON from an API, or an Excel workbook. Every value is read as text so that
validation, not the reader, decides what is valid.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pandas as pd

from contractsentinel.vendors.templates import Template


class ReaderError(ValueError):
    """The file cannot be read with the template's reader settings."""


def _to_strings(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    frame.columns = [str(c).strip() for c in frame.columns]
    for col in frame.columns:
        frame[col] = frame[col].map(lambda v: "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v))
    return frame.reset_index(drop=True)


def read_csv_bytes(data: bytes, options: dict[str, Any]) -> pd.DataFrame:
    try:
        frame = pd.read_csv(
            io.BytesIO(data),
            dtype=str,
            keep_default_na=False,
            sep=options.get("delimiter", ","),
            skiprows=int(options.get("header_row", 0)),
            encoding=options.get("encoding", "utf-8"),
        )
    except (pd.errors.ParserError, UnicodeDecodeError) as exc:
        raise ReaderError(f"could not parse CSV: {exc}") from exc
    return _to_strings(frame)


def read_json_bytes(data: bytes, options: dict[str, Any]) -> pd.DataFrame:
    try:
        doc = json.loads(data.decode(options.get("encoding", "utf-8")))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ReaderError(f"could not parse JSON: {exc}") from exc
    path = options.get("records_path")
    if path:
        for key in str(path).split("."):
            if not isinstance(doc, dict) or key not in doc:
                raise ReaderError(f"records_path {path!r} not found in JSON document")
            doc = doc[key]
    if not isinstance(doc, list):
        raise ReaderError("JSON records must be a list of objects")
    if not all(isinstance(r, dict) for r in doc):
        raise ReaderError("every JSON record must be an object")
    # Nested objects become dotted columns, e.g. {"agent": {"npn": 1}} -> "agent.npn".
    frame = pd.json_normalize(doc, sep=".") if doc else pd.DataFrame()
    return _to_strings(frame)


def read_excel_bytes(data: bytes, options: dict[str, Any]) -> pd.DataFrame:
    try:
        frame = pd.read_excel(
            io.BytesIO(data),
            sheet_name=options.get("sheet", 0),
            header=int(options.get("header_row", 0)),
            dtype=str,
            engine="openpyxl",
        )
    except (ValueError, KeyError) as exc:
        raise ReaderError(f"could not read Excel workbook: {exc}") from exc
    frame = frame.dropna(how="all")
    return _to_strings(frame)


READERS = {"csv": read_csv_bytes, "json": read_json_bytes, "excel": read_excel_bytes}


def read_bytes(data: bytes, template: Template) -> pd.DataFrame:
    return READERS[template.format](data, template.reader)


def read_file(path: str | Path, template: Template) -> pd.DataFrame:
    return read_bytes(Path(path).read_bytes(), template)


def detect_format(path: str | Path) -> str | None:
    suffix = Path(path).suffix.lower()
    return {".csv": "csv", ".txt": "csv", ".json": "json", ".xlsx": "excel"}.get(suffix)
