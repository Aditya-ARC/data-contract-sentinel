"""Vendor templates: the handful of file layouts that most vendors share.

A template says how to read a file (format and reader options), which source
column feeds each canonical field, and how to convert values (date formats,
cents or percent units, code lists, letter case). Hundreds of vendors point to
the same template, so a layout is described once, not once per vendor.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from contractsentinel.contract import IDENTIFIER, Contract

FORMATS = ("csv", "json", "excel")
CONVERSION_KEYS = {"date_format", "unit", "map", "case"}
UNITS = ("cents", "percent")
CASES = ("upper", "lower")


class TemplateError(ValueError):
    """A template or vendor override is malformed."""


@dataclass(frozen=True)
class Template:
    id: str
    description: str
    format: str
    reader: dict[str, Any] = field(default_factory=dict)
    # canonical field -> source column name in the vendor file
    columns: dict[str, str] = field(default_factory=dict)
    # canonical field -> conversion settings
    conversions: dict[str, dict[str, Any]] = field(default_factory=dict)
    # canonical field -> fixed value for vendors that do not send it in the file
    constants: dict[str, str] = field(default_factory=dict)

    def with_overrides(self, overrides: dict[str, Any] | None) -> "Template":
        """Return a copy with a vendor's overrides merged in (columns, conversions, constants)."""
        if not overrides:
            return self
        unknown = set(overrides) - {"columns", "conversions", "constants", "reader"}
        if unknown:
            raise TemplateError(f"unknown override keys {sorted(unknown)}")
        columns = {**self.columns, **(overrides.get("columns") or {})}
        conversions = copy.deepcopy(self.conversions)
        for name, conv in (overrides.get("conversions") or {}).items():
            if conv is None:
                conversions.pop(name, None)  # null removes the template's conversion
            else:
                conversions[name] = {**conversions.get(name, {}), **conv}
        constants = {**self.constants, **(overrides.get("constants") or {})}
        reader = {**self.reader, **(overrides.get("reader") or {})}
        merged = Template(self.id, self.description, self.format, reader, columns, conversions, constants)
        _check_template(merged)
        return merged


def _check_template(t: Template) -> None:
    where = f"template {t.id}"
    if t.format not in FORMATS:
        raise TemplateError(f"{where}: format must be one of {FORMATS}")
    for name in list(t.columns) + list(t.conversions) + list(t.constants):
        if not IDENTIFIER.match(name):
            raise TemplateError(f"{where}: {name!r} is not a valid canonical field name")
    for name, conv in t.conversions.items():
        unknown = set(conv) - CONVERSION_KEYS
        if unknown:
            raise TemplateError(f"{where}: conversion for {name} has unknown keys {sorted(unknown)}")
        if "unit" in conv and conv["unit"] not in UNITS:
            raise TemplateError(f"{where}: {name}.unit must be one of {UNITS}")
        if "case" in conv and conv["case"] not in CASES:
            raise TemplateError(f"{where}: {name}.case must be one of {CASES}")
        if "map" in conv and not isinstance(conv["map"], dict):
            raise TemplateError(f"{where}: {name}.map must be a mapping")


def parse_template(raw: Any, source: str = "template") -> Template:
    if not isinstance(raw, dict) or "template" not in raw:
        raise TemplateError(f"{source}: expected a 'template' mapping")
    body = raw["template"]
    for key in ("id", "format"):
        if key not in body:
            raise TemplateError(f"{source}: missing '{key}'")
    conversions = {
        k: {ck: (dict((str(a), str(b)) for a, b in cv.items()) if ck == "map" else cv) for ck, cv in v.items()}
        for k, v in (body.get("conversions") or {}).items()
    }
    t = Template(
        id=str(body["id"]),
        description=str(body.get("description", "")),
        format=str(body["format"]),
        reader=dict(body.get("reader") or {}),
        columns={str(k): str(v) for k, v in (body.get("columns") or {}).items()},
        conversions=conversions,
        constants={str(k): str(v) for k, v in (body.get("constants") or {}).items()},
    )
    _check_template(t)
    return t


def load_templates(directory: str | Path) -> dict[str, Template]:
    directory = Path(directory)
    templates: dict[str, Template] = {}
    for path in sorted(directory.glob("*.yaml")):
        t = parse_template(yaml.safe_load(path.read_text(encoding="utf-8")), str(path))
        if t.id in templates:
            raise TemplateError(f"duplicate template id {t.id!r} in {path}")
        templates[t.id] = t
    if not templates:
        raise TemplateError(f"no templates found in {directory}")
    return templates


def check_against_contract(t: Template, contract: Contract, stamped: tuple[str, ...] = ("vendor_id",)) -> list[str]:
    """Problems that would make every vendor on this template fail. Empty means compatible."""
    problems = []
    fields = set(contract.field_names)
    for name in list(t.columns) + list(t.conversions) + list(t.constants):
        if name not in fields:
            problems.append(f"{t.id}: {name!r} is not a field in contract {contract.name}")
    covered = set(t.columns) | set(t.constants) | set(stamped)
    for spec in contract.fields:
        if spec.name not in covered and not spec.nullable:
            problems.append(f"{t.id}: required field {spec.name!r} has no source column or constant")
    return problems
