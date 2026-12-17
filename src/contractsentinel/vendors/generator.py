"""Synthetic vendor generator.

Real vendor commission files are confidential and contain personal data, so the
project uses generated vendors instead. The generator creates:

  * an appointed-agent roster (contracts/reference/agent_roster.csv),
  * a vendor registry with N vendors spread across the templates,
  * one statement file per vendor for a period, written in that vendor's layout,
  * a ground-truth file describing every problem that was injected on purpose,
    so the pipeline and the agent can be scored against known answers.

Everything is deterministic for a given seed.
"""

from __future__ import annotations

import csv
import io
import json
import random
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable

from contractsentinel.vendors.templates import Template

TEMPLATE_WEIGHTS = {
    "csv_standard": 0.30,
    "csv_legacy_us": 0.20,
    "csv_coded": 0.15,
    "json_nested_api": 0.15,
    "json_cents": 0.10,
    "excel_offset": 0.10,
}
PRODUCTS = (("MA", 0.55), ("PDP", 0.20), ("MEDSUPP", 0.15), ("DENTAL", 0.10))
TYPES = (("renewal", 0.55), ("new", 0.40), ("chargeback", 0.05))
STATES = (
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH "
    "NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY"
).split()
OWNERS = ("comp-ops-east", "comp-ops-central", "comp-ops-west", "vendor-mgmt")
CANONICAL_ORDER = (
    "statement_id",
    "statement_period_end",
    "carrier_id",
    "agent_npn",
    "agent_tax_id",
    "policy_id",
    "product_line",
    "state",
    "effective_date",
    "commission_type",
    "premium_amount",
    "commission_rate",
    "commission_amount",
    "statement_total",
    "payment_date",
)
EXTENSIONS = {"csv": ".csv", "json": ".json", "excel": ".xlsx"}

# Expected root cause for each injected scenario (used by tests and evals).
SCENARIOS = {
    "source_defect": "source_defect",
    "column_renamed": "vendor_schema_drift",
    "date_format_changed": "vendor_mapping_out_of_date",
    "extra_column": None,  # warning only, no incident
    "volume_drop": None,  # warning only, no incident
    "new_product_line": "contract_out_of_date",
    "unregistered_vendor": "new_vendor",
}


@dataclass
class Vendor:
    vendor_id: str
    template_id: str
    tier: str
    typical_rows: int
    carriers: list[str]
    states: list[str]
    agents: list[str]
    tax_id: str
    owner: str
    threshold: float


def _weighted(rng: random.Random, items) -> str:
    values, weights = zip(*items)
    return rng.choices(values, weights=weights, k=1)[0]


def _money(value: float) -> str:
    return f"{value:.2f}"


def write_roster(path: str | Path, size: int = 5000, seed: int = 11) -> list[str]:
    rng = random.Random(seed)
    npns: set[str] = set()
    while len(npns) < size:
        npns.add(str(rng.randint(1_000_000, 99_999_999)))
    ordered = sorted(npns)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["agent_npn", "status"])
        for npn in ordered:
            writer.writerow([npn, "appointed"])
    return ordered


def build_vendors(count: int, roster: list[str], seed: int) -> list[Vendor]:
    rng = random.Random(seed)
    template_ids = list(TEMPLATE_WEIGHTS)
    weights = list(TEMPLATE_WEIGHTS.values())
    high_volume = max(1, round(count * 0.05))
    vendors = []
    for i in range(count):
        vid = f"V{i + 1:04d}"
        tier = "high_volume" if i < high_volume else "long_tail"
        typical = rng.randint(300, 600) if tier == "high_volume" else rng.randint(15, 90)
        vendors.append(
            Vendor(
                vendor_id=vid,
                template_id=rng.choices(template_ids, weights=weights, k=1)[0],
                tier=tier,
                typical_rows=typical,
                carriers=sorted(rng.sample([f"CAR{n:02d}" for n in range(1, 13)], k=rng.randint(1, 2))),
                states=rng.sample(STATES, k=rng.randint(2, 4)),
                agents=rng.sample(roster, k=rng.randint(10, 60)),
                tax_id=f"{rng.randint(10, 99)}-{rng.randint(1_000_000, 9_999_999)}",
                owner=rng.choice(OWNERS),
                threshold=0.05 if tier == "high_volume" else 0.10,
            )
        )
    return vendors


def write_registry(path: str | Path, vendors: list[Vendor]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["vendor_id", "vendor_name", "template_id", "tier", "owner", "max_violation_rate", "typical_rows", "overrides"]
        )
        for v in vendors:
            overrides: dict[str, Any] = {}
            if v.template_id == "csv_coded":
                # This layout has no carrier column; each vendor declares its carrier.
                overrides = {"constants": {"carrier_id": v.carriers[0]}}
            writer.writerow(
                [
                    v.vendor_id,
                    f"Distribution Partner {v.vendor_id[1:]}",
                    v.template_id,
                    v.tier,
                    v.owner,
                    f"{v.threshold:.2f}",
                    v.typical_rows,
                    json.dumps(overrides, separators=(",", ":")) if overrides else "",
                ]
            )


def canonical_rows(vendor: Vendor, period_end: date, rows: int, rng: random.Random) -> list[dict[str, str]]:
    """Clean canonical rows for one vendor statement file."""
    carriers = vendor.carriers if vendor.template_id != "csv_coded" else vendor.carriers[:1]
    statements = 1 if rows < 40 else rng.randint(2, 3)
    out: list[dict[str, str]] = []
    used_policies: set[str] = set()
    per_statement = [rows // statements + (1 if k < rows % statements else 0) for k in range(statements)]
    for s_index, count in enumerate(per_statement):
        statement_id = f"S{vendor.vendor_id[1:]}-{period_end:%y%m}-{s_index + 1:02d}"
        lines = []
        for _ in range(count):
            policy = f"P{rng.randint(0, 99_999_999):08d}"
            while policy in used_policies:
                policy = f"P{rng.randint(0, 99_999_999):08d}"
            used_policies.add(policy)
            ctype = _weighted(rng, TYPES)
            premium = round(rng.uniform(40, 2500), 2)
            rate = round(rng.uniform(0.02, 0.06) if ctype == "renewal" else rng.uniform(0.05, 0.12), 4)
            commission = round(premium * rate, 2)
            if ctype == "chargeback":
                commission = -commission
            effective = period_end - timedelta(days=rng.randint(15, 600))
            paid = "" if rng.random() < 0.1 else (period_end + timedelta(days=rng.randint(10, 20))).isoformat()
            lines.append(
                {
                    "statement_id": statement_id,
                    "statement_period_end": period_end.isoformat(),
                    "carrier_id": rng.choice(carriers),
                    "agent_npn": rng.choice(vendor.agents),
                    "agent_tax_id": vendor.tax_id if rng.random() < 0.6 else "",
                    "policy_id": policy,
                    "product_line": _weighted(rng, PRODUCTS),
                    "state": rng.choice(vendor.states),
                    "effective_date": effective.isoformat(),
                    "commission_type": ctype,
                    "premium_amount": _money(premium),
                    "commission_rate": f"{rate:.4f}",
                    "commission_amount": _money(commission),
                    "payment_date": paid,
                }
            )
        total = round(sum(float(line["commission_amount"]) for line in lines), 2)
        for line in lines:
            line["statement_total"] = _money(total)
        out.extend(lines)
    return out


# ---- rendering a canonical row in a vendor's own layout -----------------------------


def _date_out(value: str, fmt: str) -> str:
    return date.fromisoformat(value).strftime(fmt) if value else ""


def render_record(row: dict[str, str], template: Template, date_override: str | None = None) -> dict[str, Any]:
    """Inverse of mapping: write one canonical row the way this vendor would send it."""
    tid = template.id
    values: dict[str, Any] = dict(row)
    conv = template.conversions
    for name in ("statement_period_end", "effective_date", "payment_date"):
        fmt = date_override or conv.get(name, {}).get("date_format")
        if fmt:
            values[name] = _date_out(row[name], fmt)
    if conv.get("commission_rate", {}).get("unit") == "percent":
        values["commission_rate"] = f"{float(row['commission_rate']) * 100:.2f}"
    for name in ("premium_amount", "commission_amount", "statement_total"):
        if conv.get(name, {}).get("unit") == "cents":
            values[name] = int(round(float(row[name]) * 100))
    if "map" in conv.get("product_line", {}):
        reverse = {v: k for k, v in conv["product_line"]["map"].items()}
        values["product_line"] = reverse.get(row["product_line"], row["product_line"])
    if "map" in conv.get("commission_type", {}):
        reverse = {v: k for k, v in conv["commission_type"]["map"].items()}
        values["commission_type"] = reverse.get(row["commission_type"], row["commission_type"])
    elif conv.get("commission_type", {}).get("case") == "lower":
        values["commission_type"] = row["commission_type"].title() if tid != "json_nested_api" else row["commission_type"].upper()
    if conv.get("state", {}).get("case") == "upper" and tid == "csv_coded":
        values["state"] = row["state"].lower()

    if tid in ("json_nested_api", "json_cents"):
        for name in ("premium_amount", "commission_rate", "commission_amount", "statement_total"):
            if isinstance(values[name], str):
                try:
                    values[name] = float(values[name])
                except ValueError:
                    pass  # an injected bad value stays a string

    record: dict[str, Any] = {}
    for canonical, column in template.columns.items():
        record[column] = values.get(canonical, "")
    return record


def _nest(flat: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in flat.items():
        node = out
        parts = key.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return out


def write_vendor_file(
    path: Path, records: list[dict[str, Any]], template: Template, vendor_name: str
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = list(records[0]) if records else list(template.columns.values())
    if template.format == "csv":
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns, delimiter=template.reader.get("delimiter", ","))
        writer.writeheader()
        writer.writerows(records)
        path.write_text(buffer.getvalue(), encoding="utf-8")
    elif template.format == "json":
        if template.reader.get("records_path"):
            payload: Any = {"vendor": vendor_name, template.reader["records_path"]: [_nest(r) for r in records]}
        else:
            payload = records
        path.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    else:
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.title = template.reader.get("sheet", "Statement")
        sheet.append(["Commission Statement"])
        sheet.append([vendor_name])
        sheet.append(columns)
        for record in records:
            sheet.append([record.get(c, "") for c in columns])
        # Build the workbook in memory and write it in one pass: cloud volumes
        # (Databricks Unity Catalog) do not allow the seek-back writes zip files use.
        data = io.BytesIO()
        book.save(data)
        path.write_bytes(data.getvalue())
    return path


# ---- scenarios ------------------------------------------------------------------------


def _inject_source_defect(rows: list[dict[str, str]], rng: random.Random) -> str:
    kind = rng.choice(["unknown_agent", "bad_state", "math_mismatch", "missing_policy"])
    for row in rng.sample(rows, k=min(len(rows), rng.randint(2, 4))):
        if kind == "unknown_agent":
            row["agent_npn"] = str(rng.randint(100_000_000, 999_999_999))  # valid shape, not appointed
        elif kind == "bad_state":
            row["state"] = "XX"
        elif kind == "math_mismatch":
            row["commission_amount"] = _money(float(row["commission_amount"]) + 25)
        else:
            row["policy_id"] = ""
    return kind


# A product line the contract does not accept yet, injected to simulate a business change.
# The first one not already in the contract is used, so the scenario keeps working after
# the contract accepts an earlier one.
NEW_PRODUCT_CANDIDATES = ("VISION", "HEARING", "LIFE", "CRITICAL_ILLNESS")


def new_product_for(allowed: Iterable[str] | None) -> str:
    """The first candidate product line that `allowed` (the contract's list) does not contain."""
    taken = set(allowed or ())
    for name in NEW_PRODUCT_CANDIDATES:
        if name not in taken:
            return name
    raise ValueError("every candidate new product line is already allowed by the contract")


def generate(
    templates: dict[str, Template],
    out_dir: str | Path,
    registry_path: str | Path,
    roster_path: str | Path,
    vendors: int = 1000,
    period: str = "2026-11",
    seed: int = 7,
    scenarios: bool = True,
    new_product: str = "VISION",
) -> dict[str, Any]:
    """Write roster, registry and one landing file per vendor. Returns the ground truth."""
    year, month = (int(x) for x in period.split("-"))
    first_next = date(year + (month == 12), month % 12 + 1, 1)
    period_end = first_next - timedelta(days=1)

    roster = write_roster(roster_path)
    vendor_list = build_vendors(vendors, roster, seed)
    write_registry(registry_path, vendor_list)

    rng = random.Random(seed * 31 + year * 12 + month)
    landing = Path(out_dir) / period
    truth: dict[str, Any] = {"period": period, "vendors": vendors, "seed": seed, "injected": {}}

    picks: dict[str, set[str]] = {k: set() for k in SCENARIOS}
    if scenarios:
        by_template: dict[str, list[Vendor]] = {}
        for v in vendor_list:
            by_template.setdefault(v.template_id, []).append(v)
        long_tail = [v for v in vendor_list if v.tier == "long_tail"]
        chosen: set[str] = set()

        def pick(pool: list[Vendor], k: int) -> set[str]:
            free = [v.vendor_id for v in pool if v.vendor_id not in chosen]
            got = set(rng.sample(free, k=min(k, len(free))))
            chosen.update(got)
            return got

        picks["column_renamed"] = pick(by_template.get("csv_legacy_us", []), 3)
        picks["date_format_changed"] = pick(by_template.get("excel_offset", []), 2)
        picks["volume_drop"] = pick([v for v in vendor_list if v.tier == "high_volume"], 1)
        picks["extra_column"] = pick(long_tail, 5)
        picks["new_product_line"] = pick(long_tail, max(8, round(vendors * 0.05)))
        picks["source_defect"] = pick(long_tail, max(5, round(vendors * 0.03)))

    for v in vendor_list:
        template = templates[v.template_id].with_overrides(
            {"constants": {"carrier_id": v.carriers[0]}} if v.template_id == "csv_coded" else None
        )
        rows_wanted = max(5, round(v.typical_rows * rng.uniform(0.85, 1.15)))
        events = []
        if v.vendor_id in picks["volume_drop"]:
            rows_wanted = max(5, round(v.typical_rows * 0.05))
            events.append({"scenario": "volume_drop"})
        rows = canonical_rows(v, period_end, rows_wanted, rng)

        if v.vendor_id in picks["source_defect"]:
            kind = _inject_source_defect(rows, rng)
            events.append({"scenario": "source_defect", "detail": kind})
        if v.vendor_id in picks["new_product_line"]:
            for row in rng.sample(rows, k=min(len(rows), rng.randint(1, 3))):
                row["product_line"] = new_product  # coded vendors send the new value as text too
            events.append({"scenario": "new_product_line", "detail": new_product})

        date_override = None
        if v.vendor_id in picks["date_format_changed"]:
            date_override = "%m/%d/%Y"
            events.append({"scenario": "date_format_changed", "detail": "DD/MM/YYYY -> MM/DD/YYYY"})

        records = [render_record(r, template, date_override) for r in rows]
        if v.vendor_id in picks["column_renamed"]:
            for record in records:
                record["Producer NPN"] = record.pop("Agent NPN")
            events.append({"scenario": "column_renamed", "detail": "Agent NPN -> Producer NPN"})
        if v.vendor_id in picks["extra_column"]:
            extra = "notes" if template.format != "json" else "batchNote"
            for record in records:
                record[extra] = ""
            events.append({"scenario": "extra_column", "detail": extra})

        write_vendor_file(
            landing / f"{v.vendor_id}{EXTENSIONS[template.format]}",
            records,
            template,
            f"Distribution Partner {v.vendor_id[1:]}",
        )
        if events:
            for event in events:
                event["expected_root_cause"] = SCENARIOS[event["scenario"]]
            truth["injected"][v.vendor_id] = events

    if scenarios:
        # A vendor that sends a file before it has been onboarded.
        new_id = f"V{vendors + 1:04d}"
        newcomer = Vendor(new_id, "csv_standard", "long_tail", 40, ["CAR03"], ["TX", "OK"], roster[:30],
                          "55-1234567", "vendor-mgmt", 0.10)
        rows = canonical_rows(newcomer, period_end, 40, rng)
        records = []
        for r in rows:
            records.append({
                "Statement": r["statement_id"], "Period": r["statement_period_end"], "Carrier": r["carrier_id"],
                "Producer": r["agent_npn"], "EIN": r["agent_tax_id"], "Policy": r["policy_id"],
                "LOB": r["product_line"], "State Code": r["state"], "Effective": r["effective_date"],
                "Kind": r["commission_type"], "Premium": r["premium_amount"], "Rate": r["commission_rate"],
                "Commission": r["commission_amount"], "Total": r["statement_total"], "Paid": r["payment_date"],
            })
        write_vendor_file(landing / f"{new_id}.csv", records, templates["csv_standard"], "New Partner")
        truth["injected"][new_id] = [{"scenario": "unregistered_vendor", "expected_root_cause": "new_vendor"}]

    (Path(out_dir) / f"_truth_{period}.json").write_text(json.dumps(truth, indent=2), encoding="utf-8")
    return truth
