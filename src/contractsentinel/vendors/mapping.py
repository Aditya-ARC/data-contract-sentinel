"""Mapping: translate one vendor's table into the canonical contract's shape.

Steps, in order:
  1. Drift check: compare the vendor's columns with what its template expects.
  2. Rename source columns to canonical field names; fill constants.
  3. Convert values (dates, cents, percent, code lists, case). A value that
     cannot be converted is left as it arrived, so validation reports it with
     the real value instead of a silent guess.
  4. Stamp vendor_id from the landing folder, never from the file.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import pandas as pd

from contractsentinel.vendors.registry import VendorConfig

ISO_DATE = "%Y-%m-%d"


@dataclass
class Drift:
    missing_columns: list[str] = field(default_factory=list)  # template expects, file lacks
    unexpected_columns: list[str] = field(default_factory=list)  # file has, template does not know

    @property
    def detected(self) -> bool:
        return bool(self.missing_columns or self.unexpected_columns)

    def to_dict(self) -> dict[str, Any]:
        return {
            "detected": self.detected,
            "missing_columns": self.missing_columns,
            "unexpected_columns": self.unexpected_columns,
        }


@dataclass
class MappedBatch:
    canonical: pd.DataFrame  # converted, canonical column names, all strings
    renamed: pd.DataFrame  # canonical names, values exactly as the vendor sent them
    source: pd.DataFrame  # the vendor's original columns
    drift: Drift
    conversion_failures: dict[str, int]


def _convert_date(value: str, fmt: str) -> str:
    try:
        return datetime.strptime(value, fmt).strftime(ISO_DATE)
    except ValueError:
        return value


def _convert_unit(value: str, unit: str) -> str:
    try:
        number = Decimal(value.replace(",", ""))
    except InvalidOperation:
        return value
    if not number.is_finite():
        return value
    if unit == "cents":
        return str((number / 100).quantize(Decimal("0.01")))
    return str((number / 100).quantize(Decimal("0.0001")))  # percent -> fraction


def convert_series(series: pd.Series, conversion: dict[str, Any]) -> tuple[pd.Series, int]:
    """Apply one field's conversions to non-empty values. Returns (values, failures)."""
    out = series.astype(str).str.strip()
    present = out != ""
    failures = 0

    if "case" in conversion:
        out = out.where(~present, out.str.upper() if conversion["case"] == "upper" else out.str.lower())
    if "map" in conversion:
        mapping = conversion["map"]
        mapped = out.map(lambda v: mapping.get(v, v))
        failures += int((present & ~out.isin(list(mapping)) & ~out.isin(list(mapping.values()))).sum())
        out = mapped
    if "date_format" in conversion:
        fmt = conversion["date_format"]
        converted = out.map(lambda v: _convert_date(v, fmt) if v else v)
        failures += int((present & (converted == out) & (fmt != ISO_DATE)).sum())
        out = converted
    if "unit" in conversion:
        converted = out.map(lambda v: _convert_unit(v, conversion["unit"]) if v else v)
        failures += int((present & (converted == out)).sum())
        out = converted
    return out, failures


def detect_drift(source_columns: list[str], vendor: VendorConfig) -> Drift:
    expected = list(vendor.template.columns.values())
    present = set(source_columns)
    known = set(expected)
    return Drift(
        missing_columns=[c for c in expected if c not in present],
        unexpected_columns=[c for c in source_columns if c not in known],
    )


def map_batch(source: pd.DataFrame, vendor: VendorConfig) -> MappedBatch:
    template = vendor.template
    source = source.reset_index(drop=True)
    drift = detect_drift(list(source.columns), vendor)

    renamed = pd.DataFrame(index=source.index)
    renamed["vendor_id"] = vendor.vendor_id
    for canonical, column in template.columns.items():
        if column in source.columns:
            renamed[canonical] = source[column].astype(str)
    for canonical, value in template.constants.items():
        if canonical not in renamed.columns:
            renamed[canonical] = value

    canonical = renamed.copy()
    failures: dict[str, int] = {}
    for name, conversion in template.conversions.items():
        if name in canonical.columns:
            canonical[name], count = convert_series(canonical[name], conversion)
            if count:
                failures[name] = count
    for name in canonical.columns:
        canonical[name] = canonical[name].astype(str).str.strip()

    return MappedBatch(
        canonical=canonical,
        renamed=renamed,
        source=source,
        drift=drift,
        conversion_failures=failures,
    )
