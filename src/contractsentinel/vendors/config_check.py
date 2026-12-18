"""Check every vendor's mapping against the canonical contract, without any data.

Schema drift can come from either side. When a vendor changes its file layout,
the drift check in mapping.py catches it as the file arrives. When we change
the contract, a template or a vendor override, this check catches it in CI,
before the change merges and before any vendor's next file is blocked by it.

For each registered vendor (template merged with its overrides) it checks that:
  - every mapped, converted or constant field exists in the contract
  - every required contract field has a source column or a constant
  - constants and value-map targets are values the contract accepts
It also flags override files that belong to no registered vendor.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from contractsentinel.contract import Contract
from contractsentinel.vendors.registry import VendorConfig, load_registry
from contractsentinel.vendors.templates import Template, check_against_contract, load_templates

STAMPED = ("vendor_id",)  # filled in by the pipeline, never by the vendor file


@dataclass
class ConfigReport:
    contract: str
    vendors_checked: int
    # problem text -> vendor ids it applies to
    problems: dict[str, list[str]] = field(default_factory=dict)
    orphan_overrides: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems and not self.orphan_overrides

    @property
    def vendors_affected(self) -> int:
        return len({v for ids in self.problems.values() for v in ids})

    def to_markdown(self, sample: int = 10) -> str:
        lines = [f"## Vendor config check: `{self.contract}`", ""]
        if self.ok:
            lines.append(f"All {self.vendors_checked} vendors map cleanly onto the contract.")
            return "\n".join(lines) + "\n"
        lines.append(
            f"{self.vendors_affected} of {self.vendors_checked} vendors would fail on their next file "
            "with this configuration."
        )
        lines.append("")
        if self.problems:
            lines += ["| Problem | Vendors | Examples |", "|---|---:|---|"]
            for text, ids in sorted(self.problems.items(), key=lambda kv: (-len(kv[1]), kv[0])):
                shown = ", ".join(ids[:sample]) + (f" (+{len(ids) - sample} more)" if len(ids) > sample else "")
                lines.append(f"| {text.replace('|', '/')} | {len(ids)} | {shown} |")
            lines.append("")
        if self.orphan_overrides:
            lines.append("Override files for vendors that are not in the registry: " + ", ".join(self.orphan_overrides))
            lines.append("")
        return "\n".join(lines)


def _value_problem(value: object, spec) -> str | None:
    """Why the contract would reject this fixed value, or None if it accepts it."""
    text = str(value)
    if spec.allowed is not None and text not in spec.allowed:
        return f"not one of {list(spec.allowed)}"
    if spec.pattern and not re.fullmatch(spec.pattern, text):
        return f"does not match {spec.pattern}"
    return None


def vendor_problems(template: Template, contract: Contract) -> list[str]:
    """Problems with one vendor's merged mapping. Texts are vendor-neutral so they group well."""
    specs = {spec.name: spec for spec in contract.fields}
    problems = [
        p.split(": ", 1)[1] if p.startswith(f"{template.id}: ") else p
        for p in check_against_contract(template, contract, STAMPED)
    ]
    for name, value in template.constants.items():
        spec = specs.get(name)
        if spec is not None and (why := _value_problem(value, spec)):
            problems.append(f"constant {name} {why}")
    for name, conv in template.conversions.items():
        spec = specs.get(name)
        if spec is None:
            continue
        for source, target in (conv.get("map") or {}).items():
            if (why := _value_problem(target, spec)):
                problems.append(f"{name} map {source!r} -> {target!r} {why}")
    return problems


def check_vendor_configs(
    contract: Contract,
    vendors: dict[str, VendorConfig],
    overrides_dir: str | Path | None = None,
) -> ConfigReport:
    report = ConfigReport(contract=contract.name, vendors_checked=len(vendors))
    grouped: dict[str, list[str]] = defaultdict(list)
    for vid in sorted(vendors):
        vendor = vendors[vid]
        for problem in vendor_problems(vendor.template, contract):
            grouped[f"{vendor.template_id}: {problem}"].append(vid)
    report.problems = dict(grouped)
    if overrides_dir is not None and Path(overrides_dir).is_dir():
        report.orphan_overrides = sorted(
            p.name for p in Path(overrides_dir).glob("*.yaml") if p.stem not in vendors
        )
    return report


def check_repo_configs(
    contract: Contract,
    templates_dir: str | Path = "vendors/templates",
    registry: str | Path = "vendors/registry.csv",
    overrides_dir: str | Path | None = None,
) -> ConfigReport:
    overrides_dir = Path(overrides_dir) if overrides_dir is not None else Path(registry).parent / "overrides"
    vendors = load_registry(registry, load_templates(templates_dir), overrides_dir)
    return check_vendor_configs(contract, vendors, overrides_dir)
