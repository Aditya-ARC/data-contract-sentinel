"""The vendor registry: one row per vendor, kept as data rather than code.

Onboarding or fixing a vendor is a row change (template, tier, owner, threshold,
small overrides), not a new file per vendor and not a code deployment.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from contractsentinel.vendors.templates import Template, TemplateError

VENDOR_ID = re.compile(r"^V\d{4}$")
TIERS = ("high_volume", "long_tail")
REGISTRY_COLUMNS = (
    "vendor_id",
    "vendor_name",
    "template_id",
    "tier",
    "owner",
    "max_violation_rate",
    "typical_rows",
    "overrides",
)


@dataclass(frozen=True)
class VendorConfig:
    vendor_id: str
    vendor_name: str
    template: Template  # already merged with this vendor's overrides
    tier: str
    owner: str
    max_violation_rate: float
    typical_rows: int | None
    overrides: dict[str, Any]

    @property
    def template_id(self) -> str:
        return self.template.id


def parse_overrides(text: str, vendor_id: str) -> dict[str, Any]:
    text = (text or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise TemplateError(f"{vendor_id}: overrides is not valid JSON ({exc})") from exc
    if not isinstance(value, dict):
        raise TemplateError(f"{vendor_id}: overrides must be a JSON object")
    return value


def merge_overrides(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = {k: dict(v) if isinstance(v, dict) else v for k, v in base.items()}
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = {**out[key], **value}
        else:
            out[key] = value
    return out


def load_override_file(directory: Path, vendor_id: str) -> dict[str, Any]:
    """Optional per-vendor exceptions in vendors/overrides/<vendor_id>.yaml.

    Most vendors need none. A file exists only for vendors with a quirk, which
    keeps each exception small, reviewable and easy to find in Git history.
    """
    path = directory / f"{vendor_id}.yaml"
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise TemplateError(f"{path}: not valid YAML ({exc})") from exc
    if not isinstance(data, dict):
        raise TemplateError(f"{path}: must contain a mapping")
    return data


def load_registry(
    path: str | Path, templates: dict[str, Template], overrides_dir: str | Path | None = None
) -> dict[str, VendorConfig]:
    path = Path(path)
    overrides_dir = Path(overrides_dir) if overrides_dir is not None else path.parent / "overrides"
    frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = [c for c in REGISTRY_COLUMNS if c not in frame.columns]
    if missing:
        raise TemplateError(f"registry {path} is missing columns {missing}")

    vendors: dict[str, VendorConfig] = {}
    for row in frame.to_dict("records"):
        vid = row["vendor_id"].strip()
        if not VENDOR_ID.match(vid):
            raise TemplateError(f"registry: invalid vendor_id {vid!r}")
        if vid in vendors:
            raise TemplateError(f"registry: duplicate vendor_id {vid}")
        template = templates.get(row["template_id"].strip())
        if template is None:
            raise TemplateError(f"{vid}: unknown template {row['template_id']!r}")
        tier = row["tier"].strip()
        if tier not in TIERS:
            raise TemplateError(f"{vid}: tier must be one of {TIERS}")
        overrides = merge_overrides(parse_overrides(row["overrides"], vid), load_override_file(overrides_dir, vid))
        rate = float(row["max_violation_rate"])
        if not 0.0 <= rate <= 1.0:
            raise TemplateError(f"{vid}: max_violation_rate must be between 0 and 1")
        typical = row["typical_rows"].strip()
        vendors[vid] = VendorConfig(
            vendor_id=vid,
            vendor_name=row["vendor_name"].strip(),
            template=template.with_overrides(overrides),
            tier=tier,
            owner=row["owner"].strip(),
            max_violation_rate=rate,
            typical_rows=int(typical) if typical else None,
            overrides=overrides,
        )
    return vendors
