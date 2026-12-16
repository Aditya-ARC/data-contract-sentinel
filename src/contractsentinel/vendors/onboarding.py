"""Onboarding: draft a registry entry for a vendor we have never seen.

Nobody hand-maps hundreds of vendors. Given a sample file, this module:

  1. picks the template whose layout fits the file best,
  2. matches each canonical field to a source column using two signals:
       - name similarity (fuzzy string match on the header), and
       - value fit (how many sample values pass that field's contract checks,
         trying the date formats and units we know about),
  3. returns a draft registry row plus a confidence score per field.

A person reviews the draft (low-confidence fields first) before it is added to
the registry. The suggestion is deterministic; no AI is needed for it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import pandas as pd

from contractsentinel.contract import Contract, FieldSpec
from contractsentinel.vendors.mapping import convert_series
from contractsentinel.vendors.readers import ReaderError, detect_format, read_bytes
from contractsentinel.vendors.templates import Template

DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y%m%d")
SAMPLE_ROWS = 200
HIGH = 0.8
LOW = 0.5

# Common ways vendors label each field. Used alongside fuzzy matching.
SYNONYMS = {
    "statement_id": ["statement", "stmt", "statement number", "statement no"],
    "statement_period_end": ["period", "period end", "period ending"],
    "carrier_id": ["carrier", "carrier code"],
    "agent_npn": ["npn", "producer", "producer npn", "agent npn", "writing agent"],
    "agent_tax_id": ["ein", "tin", "tax id", "agency ein"],
    "policy_id": ["policy", "policy number", "policy no"],
    "product_line": ["lob", "line of business", "product"],
    "state": ["st", "state code"],
    "effective_date": ["effective", "eff date"],
    "commission_type": ["kind", "type", "txn type", "transaction type"],
    "premium_amount": ["premium", "premium basis"],
    "commission_rate": ["rate", "comm rate"],
    "commission_amount": ["commission", "commission paid", "comm amt"],
    "statement_total": ["total", "stmt total", "statement total"],
    "payment_date": ["paid", "paid on", "payment date", "pay date"],
}


@dataclass
class FieldMatch:
    field: str
    column: str | None
    confidence: float
    name_score: float
    value_score: float
    conversion: dict[str, Any] = field(default_factory=dict)

    @property
    def needs_review(self) -> bool:
        return self.column is None or self.confidence < HIGH


@dataclass
class OnboardingDraft:
    vendor_id: str
    template_id: str
    format: str
    reader: dict[str, Any]
    matches: list[FieldMatch]
    unmatched_columns: list[str]
    conversion_overrides: dict[str, Any] = field(default_factory=dict)

    @property
    def overrides(self) -> dict[str, Any]:
        columns = {m.field: m.column for m in self.matches if m.column}
        out: dict[str, Any] = {"columns": columns}
        if self.conversion_overrides:
            out["conversions"] = self.conversion_overrides
        if self.reader:
            out["reader"] = self.reader
        return out

    def registry_row(self, tier: str = "long_tail", owner: str = "vendor-mgmt", threshold: float = 0.10) -> dict[str, str]:
        return {
            "vendor_id": self.vendor_id,
            "vendor_name": f"Distribution Partner {self.vendor_id[1:]}",
            "template_id": self.template_id,
            "tier": tier,
            "owner": owner,
            "max_violation_rate": f"{threshold:.2f}",
            "typical_rows": "",
            "overrides": json.dumps(self.overrides, separators=(",", ":")),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "vendor_id": self.vendor_id,
            "template_id": self.template_id,
            "format": self.format,
            "fields": [
                {
                    "field": m.field,
                    "column": m.column,
                    "confidence": round(m.confidence, 2),
                    "name_score": round(m.name_score, 2),
                    "value_score": round(m.value_score, 2),
                    "conversion": m.conversion,
                    "needs_review": m.needs_review,
                }
                for m in self.matches
            ],
            "unmatched_columns": self.unmatched_columns,
            "unmapped_fields": [m.field for m in self.matches if m.column is None],
            "review_first": [m.field for m in self.matches if m.needs_review],
            "registry_row": self.registry_row(),
        }


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower().replace("#", " number ")).strip()


def name_score(column: str, field_name: str) -> float:
    col = _normalize(column)
    candidates = [field_name.replace("_", " "), *SYNONYMS.get(field_name, [])]
    best = 0.0
    for cand in candidates:
        cand_n = _normalize(cand)
        if col == cand_n:
            return 1.0
        best = max(best, SequenceMatcher(None, col, cand_n).ratio())
    return best


def _fit(values: pd.Series, spec: FieldSpec, contract: Contract) -> float:
    """Share of non-empty sample values that satisfy the field's own contract checks."""
    s = values.astype(str).str.strip()
    s = s[~s.isin(contract.null_tokens)]
    if s.empty:
        return 0.0
    ok = pd.Series(True, index=s.index)
    if spec.type in ("integer", "decimal"):
        num = pd.to_numeric(s, errors="coerce")
        ok &= num.notna()
        if spec.min is not None:
            ok &= num >= spec.min
        if spec.max is not None:
            ok &= num <= spec.max
    elif spec.type == "date":
        parsed = pd.to_datetime(s, format=spec.format or "%Y-%m-%d", errors="coerce")
        ok &= parsed.notna()
    if spec.pattern:
        ok &= s.str.fullmatch(spec.pattern).fillna(False)
    if spec.allowed:
        ok &= s.isin(spec.allowed)
    return float(ok.mean())


def _known_maps(templates: dict[str, Template], field_name: str) -> list[dict[str, Any]]:
    """Code lists other vendors already use for this field (e.g. 1 -> MA)."""
    seen: list[dict[str, Any]] = []
    for t in templates.values():
        mapping = t.conversions.get(field_name, {}).get("map")
        if mapping and {"map": mapping} not in seen:
            seen.append({"map": mapping})
    return seen


def _best_conversion(
    values: pd.Series, spec: FieldSpec, contract: Contract, templates: dict[str, Template]
) -> tuple[float, dict[str, Any]]:
    """Try the conversions we know (date formats, units, case, code lists) and keep the best fit."""
    options: list[dict[str, Any]] = [{}]
    if spec.type == "date":
        options = [{"date_format": f} if f != "%Y-%m-%d" else {} for f in DATE_FORMATS]
    elif spec.type == "decimal":
        if spec.max is not None and spec.max <= 1:
            options = [{}, {"unit": "percent"}]  # a rate: a fraction, or a percent
        else:
            options = [{}, {"unit": "cents"}]
    elif spec.allowed:
        options = [{}, {"case": "upper"}, {"case": "lower"}, *_known_maps(templates, spec.name)]
    s = values.astype(str).str.strip()
    s = s[~s.isin(contract.null_tokens)]
    if spec.type == "decimal" and spec.scale == 2 and (spec.max is None or spec.max > 1) and not s.empty and s.str.fullmatch(r"-?\d+").all():
        # Whole numbers in a money column: vendors that send integers almost always mean cents.
        options = [{"unit": "cents"}, {}]
    best = (-1.0, {})
    for option in options:
        converted, _ = convert_series(values, option) if option else (values, 0)
        score = _fit(converted, spec, contract)
        if score > best[0] + 1e-9:
            best = (score, option)
    return best


def _template_conflicts(t: Template, matches: list[FieldMatch]) -> tuple[int, dict[str, Any]]:
    """Conversions the vendor needs that differ from the template's. Returns (count, overrides)."""
    needed: dict[str, Any] = {}
    for m in matches:
        if m.column is None:
            continue
        have = {k: v for k, v in t.conversions.get(m.field, {}).items() if k != "case"}
        want = {k: v for k, v in m.conversion.items() if k != "case"}
        if have != want:
            needed[m.field] = m.conversion or None  # None clears the template's conversion
    return len(needed), needed


def draft_mapping(
    path: str | Path, vendor_id: str, contract: Contract, templates: dict[str, Template]
) -> OnboardingDraft:
    path = Path(path)
    fmt = detect_format(path)
    if fmt is None:
        raise ReaderError(f"cannot tell the format of {path.name}")
    data = path.read_bytes()

    # Open the file with every template reader of this format; keep the widest table
    # (a wrong delimiter or header row gives one column or garbage headers).
    readable: list[tuple[Template, pd.DataFrame]] = []
    for t in templates.values():
        if t.format != fmt:
            continue
        try:
            readable.append((t, read_bytes(data, t)))
        except ReaderError:
            continue
    if not readable:
        raise ReaderError(f"no template reader could open {path.name}")
    width = max(len(frame.columns) for _, frame in readable)
    candidates = [(t, frame) for t, frame in readable if len(frame.columns) == width]
    frame = candidates[0][1]

    sample = frame.head(SAMPLE_ROWS)
    stamped = {"vendor_id"}
    fields = [f for f in contract.fields if f.name not in stamped]

    # Score every (field, column) pair, then assign greedily from the strongest pairs.
    scored: list[tuple[float, str, str, float, float, dict[str, Any]]] = []
    for spec in fields:
        for column in sample.columns:
            n_score = name_score(column, spec.name)
            v_score, conversion = _best_conversion(sample[column], spec, contract, templates)
            confidence = 0.4 * n_score + 0.6 * v_score
            scored.append((confidence, spec.name, column, n_score, v_score, conversion))
    scored.sort(key=lambda x: -x[0])

    taken_fields: dict[str, FieldMatch] = {}
    taken_columns: set[str] = set()
    for confidence, fname, column, n_score, v_score, conversion in scored:
        if fname in taken_fields or column in taken_columns or confidence < LOW:
            continue
        taken_fields[fname] = FieldMatch(fname, column, confidence, n_score, v_score, conversion)
        taken_columns.add(column)

    matches = [taken_fields.get(f.name, FieldMatch(f.name, None, 0.0, 0.0, 0.0)) for f in fields]
    unmatched = [c for c in sample.columns if c not in taken_columns]

    # Prefer the template whose conversions already agree with this vendor, then the
    # one whose column names overlap most. The vendor only overrides what differs.
    def rank(t: Template) -> tuple[int, int]:
        conflicts, _ = _template_conflicts(t, matches)
        overlap = len(set(sample.columns) & set(t.columns.values()))
        return (conflicts, -overlap)

    template = min((t for t, _ in candidates), key=rank)
    _, conversions = _template_conflicts(template, matches)
    return OnboardingDraft(vendor_id, template.id, fmt, {}, matches, unmatched, conversions)
