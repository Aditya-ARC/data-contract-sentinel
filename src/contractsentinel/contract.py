"""Load and validate the data contract that drives the pipeline."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SUPPORTED_TYPES = ("string", "integer", "decimal", "date")
POLICY_MODES = ("quarantine", "block_batch")
DEFAULT_DATE_FORMAT = "%Y-%m-%d"
DEFAULT_DECIMAL_SCALE = 2

# Identifiers from the contract end up in SQL, so they are restricted.
IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")

_FIELD_KEYS = {
    "name",
    "type",
    "nullable",
    "unique",
    "pattern",
    "allowed",
    "format",
    "scale",
    "min",
    "max",
    "sensitive",
    "description",
}


CHECK_TYPES = (
    "unique_together",
    "sign_by_category",
    "product_within_tolerance",
    "date_order",
    "sum_matches",
    "in_reference",
)


class ContractError(ValueError):
    """Raised when a contract file is malformed."""


@dataclass(frozen=True)
class FieldSpec:
    name: str
    type: str = "string"
    nullable: bool = True
    unique: bool = False
    pattern: str | None = None
    allowed: tuple[str, ...] | None = None
    format: str | None = None
    scale: int = DEFAULT_DECIMAL_SCALE
    min: float | None = None
    max: float | None = None
    sensitive: bool = False
    description: str = ""


@dataclass(frozen=True)
class FailurePolicy:
    mode: str = "quarantine"
    max_violation_rate: float = 0.2


@dataclass(frozen=True)
class CheckSpec:
    """A rule that spans more than one field (or one field and a reference list)."""

    name: str
    type: str
    params: dict[str, Any] = field(default_factory=dict)
    description: str = ""

    @property
    def columns(self) -> tuple[str, ...]:
        """Every contract field this check reads, in a stable order."""
        p = self.params
        if self.type == "unique_together":
            return tuple(p["columns"])
        if self.type == "sign_by_category":
            return (p["amount"], p["category"])
        if self.type == "product_within_tolerance":
            return (p["result"], *p["factors"])
        if self.type == "date_order":
            return (p["earlier"], p["later"])
        if self.type == "sum_matches":
            return (*p["group_by"], p["sum_of"], p["equals"])
        return (p["field"],)


@dataclass(frozen=True)
class Contract:
    name: str
    version: str
    owner: str
    description: str
    source_system: str
    null_tokens: tuple[str, ...]
    schema: str
    table: str
    quarantine_table: str
    policy: FailurePolicy
    fields: tuple[FieldSpec, ...]
    checks: tuple[CheckSpec, ...] = ()
    base_dir: Path | None = None

    def field(self, name: str) -> FieldSpec:
        for spec in self.fields:
            if spec.name == name:
                return spec
        raise KeyError(name)

    @property
    def field_names(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.fields)

    @property
    def clean_table(self) -> str:
        return f"{self.schema}.{self.table}"

    @property
    def quarantine_full_name(self) -> str:
        return f"{self.schema}.{self.quarantine_table}"


def _require(mapping: Any, key: str, where: str) -> Any:
    if not isinstance(mapping, dict) or key not in mapping:
        raise ContractError(f"{where}: missing required key '{key}'")
    return mapping[key]


def _identifier(value: Any, where: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.match(value):
        raise ContractError(
            f"{where}: {value!r} is not a valid identifier "
            "(lowercase letters, digits and underscores, not starting with a digit)"
        )
    return value


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(f"{where}: expected a number, got {value!r}")
    return float(value)


def _parse_field(item: Any, index: int) -> FieldSpec:
    where = f"fields[{index}]"
    if not isinstance(item, dict):
        raise ContractError(f"{where}: expected a mapping")
    unknown = set(item) - _FIELD_KEYS
    if unknown:
        raise ContractError(f"{where}: unknown keys {sorted(unknown)}")

    name = _identifier(_require(item, "name", where), f"{where}.name")
    where = f"fields[{name}]"
    ftype = item.get("type", "string")
    if ftype not in SUPPORTED_TYPES:
        raise ContractError(f"{where}: unsupported type {ftype!r}; use one of {SUPPORTED_TYPES}")

    pattern = item.get("pattern")
    if pattern is not None:
        if ftype != "string":
            raise ContractError(f"{where}: 'pattern' only applies to string fields")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ContractError(f"{where}: invalid regex {pattern!r}: {exc}") from exc

    allowed = item.get("allowed")
    if allowed is not None:
        if ftype != "string":
            raise ContractError(f"{where}: 'allowed' only applies to string fields")
        if not isinstance(allowed, list) or not allowed:
            raise ContractError(f"{where}: 'allowed' must be a non-empty list")
        allowed = tuple(str(v) for v in allowed)

    fmt = item.get("format")
    if ftype == "date":
        fmt = fmt or DEFAULT_DATE_FORMAT
    elif fmt is not None:
        raise ContractError(f"{where}: 'format' only applies to date fields")

    scale = item.get("scale")
    if scale is not None and ftype != "decimal":
        raise ContractError(f"{where}: 'scale' only applies to decimal fields")
    scale = DEFAULT_DECIMAL_SCALE if scale is None else int(scale)
    if not 0 <= scale <= 12:
        raise ContractError(f"{where}: 'scale' must be between 0 and 12")

    lo = item.get("min")
    hi = item.get("max")
    if (lo is not None or hi is not None) and ftype not in ("integer", "decimal"):
        raise ContractError(f"{where}: 'min'/'max' only apply to integer and decimal fields")
    lo = None if lo is None else _number(lo, f"{where}.min")
    hi = None if hi is None else _number(hi, f"{where}.max")
    if lo is not None and hi is not None and lo > hi:
        raise ContractError(f"{where}: min is greater than max")

    return FieldSpec(
        name=name,
        type=ftype,
        nullable=bool(item.get("nullable", True)),
        unique=bool(item.get("unique", False)),
        pattern=pattern,
        allowed=allowed,
        format=fmt,
        scale=scale,
        min=lo,
        max=hi,
        sensitive=bool(item.get("sensitive", False)),
        description=str(item.get("description", "")),
    )


def _field_ref(params: dict[str, Any], key: str, where: str, names: set[str]) -> str:
    value = params.get(key)
    if not isinstance(value, str) or value not in names:
        raise ContractError(f"{where}.{key}: {value!r} is not a contract field")
    return value


def _field_list(params: dict[str, Any], key: str, where: str, names: set[str], size: int | None = None) -> list[str]:
    value = params.get(key)
    if not isinstance(value, list) or not value:
        raise ContractError(f"{where}.{key}: must be a non-empty list of field names")
    if size is not None and len(value) != size:
        raise ContractError(f"{where}.{key}: must list exactly {size} fields")
    for item in value:
        if item not in names:
            raise ContractError(f"{where}.{key}: {item!r} is not a contract field")
    return list(value)


def _parse_check(item: Any, index: int, fields: tuple[FieldSpec, ...]) -> CheckSpec:
    where = f"checks[{index}]"
    if not isinstance(item, dict):
        raise ContractError(f"{where}: expected a mapping")
    name = _identifier(_require(item, "name", where), f"{where}.name")
    ctype = _require(item, "type", where)
    where = f"checks[{name}]"
    if ctype not in CHECK_TYPES:
        raise ContractError(f"{where}: unsupported check type {ctype!r}; use one of {CHECK_TYPES}")

    names = {f.name for f in fields}
    by_name = {f.name: f for f in fields}
    params = {k: v for k, v in item.items() if k not in ("name", "type", "description")}

    def numeric(key: str) -> str:
        ref = _field_ref(params, key, where, names)
        if by_name[ref].type not in ("integer", "decimal"):
            raise ContractError(f"{where}.{key}: {ref!r} must be an integer or decimal field")
        return ref

    if ctype == "unique_together":
        cols = _field_list(params, "columns", where, names)
        if len(cols) < 2:
            raise ContractError(f"{where}.columns: list at least two fields")
        params = {"columns": cols}
    elif ctype == "sign_by_category":
        negative = params.get("negative_when")
        if not isinstance(negative, list) or not negative:
            raise ContractError(f"{where}.negative_when: must be a non-empty list of values")
        params = {
            "amount": numeric("amount"),
            "category": _field_ref(params, "category", where, names),
            "negative_when": [str(v) for v in negative],
        }
    elif ctype == "product_within_tolerance":
        factors = _field_list(params, "factors", where, names, size=2)
        for ref in factors:
            if by_name[ref].type not in ("integer", "decimal"):
                raise ContractError(f"{where}.factors: {ref!r} must be an integer or decimal field")
        params = {
            "result": numeric("result"),
            "factors": factors,
            "tolerance": _number(params.get("tolerance", 0.01), f"{where}.tolerance"),
            "compare_absolute": bool(params.get("compare_absolute", False)),
        }
    elif ctype == "date_order":
        refs = [_field_ref(params, k, where, names) for k in ("earlier", "later")]
        for ref in refs:
            if by_name[ref].type != "date":
                raise ContractError(f"{where}: {ref!r} must be a date field")
        params = {"earlier": refs[0], "later": refs[1]}
    elif ctype == "sum_matches":
        params = {
            "group_by": _field_list(params, "group_by", where, names),
            "sum_of": numeric("sum_of"),
            "equals": numeric("equals"),
            "tolerance": _number(params.get("tolerance", 0.01), f"{where}.tolerance"),
        }
    else:  # in_reference
        ref_field = _field_ref(params, "field", where, names)
        path = params.get("reference")
        column = params.get("column", ref_field)
        if not isinstance(path, str) or not path:
            raise ContractError(f"{where}.reference: must be a file path")
        if not isinstance(column, str) or not column:
            raise ContractError(f"{where}.column: must be a column name")
        params = {"field": ref_field, "reference": path, "column": column}

    return CheckSpec(name=name, type=ctype, params=params, description=str(item.get("description", "")))


def parse_contract(raw: Any, base_dir: str | Path | None = None) -> Contract:
    if not isinstance(raw, dict):
        raise ContractError("contract file must contain a YAML mapping")

    meta = _require(raw, "contract", "contract file")
    source = _require(raw, "source", "contract file")
    dest = _require(raw, "destination", "contract file")
    policy_raw = raw.get("failure_policy") or {}
    fields_raw = _require(raw, "fields", "contract file")

    name = _identifier(_require(meta, "name", "contract"), "contract.name")
    version = str(_require(meta, "version", "contract"))

    mode = policy_raw.get("mode", "quarantine")
    if mode not in POLICY_MODES:
        raise ContractError(f"failure_policy.mode: {mode!r} is not one of {POLICY_MODES}")
    rate = _number(policy_raw.get("max_violation_rate", 0.2), "failure_policy.max_violation_rate")
    if not 0.0 <= rate <= 1.0:
        raise ContractError("failure_policy.max_violation_rate must be between 0 and 1")

    if not isinstance(fields_raw, list) or not fields_raw:
        raise ContractError("fields: must be a non-empty list")
    fields = tuple(_parse_field(item, i) for i, item in enumerate(fields_raw))
    names = [f.name for f in fields]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ContractError(f"fields: duplicate field names {dupes}")

    checks_raw = raw.get("checks") or []
    if not isinstance(checks_raw, list):
        raise ContractError("checks: must be a list")
    checks = tuple(_parse_check(item, i, fields) for i, item in enumerate(checks_raw))
    check_names = [c.name for c in checks]
    dupes = sorted({n for n in check_names if check_names.count(n) > 1})
    if dupes:
        raise ContractError(f"checks: duplicate check names {dupes}")

    null_tokens = source.get("null_tokens", [""])
    if not isinstance(null_tokens, list):
        raise ContractError("source.null_tokens must be a list")

    return Contract(
        name=name,
        version=version,
        owner=str(meta.get("owner", "")),
        description=str(meta.get("description", "")),
        source_system=str(source.get("system", "")),
        null_tokens=tuple(str(t) for t in null_tokens),
        schema=_identifier(_require(dest, "schema", "destination"), "destination.schema"),
        table=_identifier(_require(dest, "table", "destination"), "destination.table"),
        quarantine_table=_identifier(
            _require(dest, "quarantine_table", "destination"), "destination.quarantine_table"
        ),
        policy=FailurePolicy(mode=mode, max_violation_rate=rate),
        fields=fields,
        checks=checks,
        base_dir=Path(base_dir) if base_dir is not None else None,
    )


def load_contract(path: str | Path) -> Contract:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ContractError(f"contract file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ContractError(f"contract file is not valid YAML: {exc}") from exc
    return parse_contract(raw, base_dir=path.parent)
