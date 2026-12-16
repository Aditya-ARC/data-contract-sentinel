"""Multi-vendor pipeline: one canonical contract, many vendors, isolated outcomes.

For each vendor file in a landing period folder (landing/<period>/<vendor_id>.<ext>):

  read (format reader) -> map (template + overrides) -> validate (canonical contract)
  -> vendor checks (drift, volume) -> decide with the vendor's own threshold
  -> load clean rows / quarantine bad rows -> write that vendor's artifacts

One vendor's bad batch never stops the others. After all vendors run, the
pipeline writes a run log, a vendor scorecard and a cross-vendor correlation
report. The correlation answers the first triage question: is this one vendor's
problem, or did many vendors fail the same rule at once (which points at us)?
"""

from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from contractsentinel.adapters.base import QuarantineRecord, WarehouseAdapter
from contractsentinel.contract import Contract
from contractsentinel.pipeline import BLOCK_BATCH, LOAD_ALL, QUARANTINE_ROWS, Decision, decide
from contractsentinel.transform import to_typed
from contractsentinel.validator import ERROR, WARNING, ValidationResult, Violation, validate
from contractsentinel.vendors.mapping import MappedBatch, map_batch
from contractsentinel.vendors.readers import ReaderError, detect_format, read_bytes
from contractsentinel.vendors.registry import VENDOR_ID, VendorConfig

RUN_DIR = "_run"
VOLUME_LOW = 0.5
VOLUME_HIGH = 2.0
# A rule failing at this many vendors (or this share of vendors run) is "widespread".
WIDESPREAD_MIN_VENDORS = 5
WIDESPREAD_SHARE = 0.03

RUN_LOG_COLUMNS = (
    "run_id",
    "period",
    "vendor_id",
    "template_id",
    "tier",
    "owner",
    "source_file",
    "status",
    "decision",
    "rows_total",
    "rows_loaded",
    "rows_quarantined",
    "rows_invalid",
    "violation_rate",
    "threshold",
    "error_rules",
    "warning_rules",
    "drift_detected",
    "needs_agent",
)


@dataclass
class VendorRunResult:
    vendor_id: str
    batch_id: str
    period: str
    source_file: str
    status: str
    decision: Decision
    validation: ValidationResult | None
    vendor: VendorConfig | None
    mapped: MappedBatch | None
    rows_total: int = 0
    rows_loaded: int = 0
    rows_quarantined: int = 0
    artifacts_dir: Path | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def needs_agent(self) -> bool:
        if self.status in ("unregistered_vendor", "unreadable"):
            return True
        return self.validation is not None and not self.validation.passed

    def error_rules(self) -> list[str]:
        return [] if self.validation is None else sorted({v.rule_id for v in self.validation.error_violations})

    def warning_rules(self) -> list[str]:
        return [] if self.validation is None else sorted({v.rule_id for v in self.validation.warning_violations})


def _status(action: str) -> str:
    return {LOAD_ALL: "loaded", QUARANTINE_ROWS: "partially_loaded"}.get(action, "blocked")


def _vendor_checks(validation: ValidationResult, mapped: MappedBatch, vendor: VendorConfig, contract: Contract) -> None:
    """Add vendor-level findings that the canonical contract cannot see on its own."""
    prefix = f"{contract.name}.vendor"
    if mapped.drift.missing_columns:
        validation.violations.append(
            Violation(
                rule_id=f"{prefix}.missing_source_column",
                column=None,
                rule="missing_source_column",
                description=(
                    f"Template {vendor.template_id} expects source column(s) "
                    f"{mapped.drift.missing_columns} that this file does not have"
                ),
                severity=ERROR,
                scope="batch",
                count=len(mapped.source),
            )
        )
    if mapped.drift.unexpected_columns:
        validation.violations.append(
            Violation(
                rule_id=f"{prefix}.unexpected_source_column",
                column=None,
                rule="unexpected_source_column",
                description=f"File has column(s) the template does not know: {mapped.drift.unexpected_columns}",
                severity=WARNING,
                scope="batch",
                count=len(mapped.source),
            )
        )
    if vendor.typical_rows:
        ratio = len(mapped.source) / vendor.typical_rows
        if ratio < VOLUME_LOW or ratio > VOLUME_HIGH:
            validation.violations.append(
                Violation(
                    rule_id=f"{prefix}.volume_anomaly",
                    column=None,
                    rule="volume_anomaly",
                    description=(
                        f"{len(mapped.source)} rows received, typical is about {vendor.typical_rows} "
                        f"({ratio:.0%} of normal)"
                    ),
                    severity=WARNING,
                    scope="batch",
                    count=len(mapped.source),
                )
            )


def _quarantine(mapped: MappedBatch, validation: ValidationResult, blocked: bool) -> list[QuarantineRecord]:
    indices = list(mapped.source.index) if blocked else validation.invalid_index()
    records = []
    for idx in indices:
        rules = list(validation.row_failures.get(idx, [])) or ["batch.blocked"]
        raw = {str(k): str(v) for k, v in mapped.source.loc[idx].to_dict().items()}
        raw["vendor_id"] = mapped.canonical.at[idx, "vendor_id"]
        records.append(QuarantineRecord(row_number=int(idx) + 2, rules=rules, raw_record=raw))
    return records


def run_vendor_file(
    path: str | Path,
    vendor: VendorConfig,
    contract: Contract,
    period: str,
    artifacts_root: str | Path,
    adapter: WarehouseAdapter | None = None,
    run_id: str = "",
) -> VendorRunResult:
    path = Path(path)
    batch_id = f"{vendor.vendor_id}_{period}"
    data = path.read_bytes()
    try:
        source = read_bytes(data, vendor.template)
    except ReaderError as exc:
        result = VendorRunResult(
            vendor.vendor_id, batch_id, period, str(path), "unreadable",
            Decision(BLOCK_BATCH, f"File could not be read as {vendor.template.format}: {exc}"),
            None, vendor, None, notes=[str(exc)],
        )
        _write_vendor_artifacts(result, contract, Path(artifacts_root), data, run_id)
        return result

    mapped = map_batch(source, vendor)
    validation = validate(mapped.canonical, contract, batch_id, raw_df=mapped.renamed)
    _vendor_checks(validation, mapped, vendor, contract)
    decision = decide(validation, contract, vendor.max_violation_rate)

    blocked = decision.action == BLOCK_BATCH
    invalid = set(validation.invalid_index())
    valid_rows = mapped.canonical.iloc[0:0] if blocked else mapped.canonical[~mapped.canonical.index.isin(invalid)]
    quarantine = _quarantine(mapped, validation, blocked) if not validation.passed else []

    if adapter is not None:
        adapter.ensure_tables(contract)
        typed = to_typed(valid_rows, contract) if len(valid_rows) else pd.DataFrame(columns=list(contract.field_names))
        adapter.replace_batch_clean(contract, batch_id, typed)
        adapter.replace_batch_quarantine(contract, batch_id, quarantine)

    result = VendorRunResult(
        vendor_id=vendor.vendor_id,
        batch_id=batch_id,
        period=period,
        source_file=str(path),
        status=_status(decision.action),
        decision=decision,
        validation=validation,
        vendor=vendor,
        mapped=mapped,
        rows_total=len(source),
        rows_loaded=len(valid_rows),
        rows_quarantined=len(quarantine),
    )
    _write_vendor_artifacts(result, contract, Path(artifacts_root), data, run_id)
    return result


def _unregistered(path: Path, vendor_id: str, period: str, artifacts_root: Path, contract: Contract, run_id: str) -> VendorRunResult:
    data = path.read_bytes()
    try:
        fmt = detect_format(path)
        if fmt == "csv":
            columns = list(pd.read_csv(path, dtype=str, nrows=5, keep_default_na=False).columns)
        else:
            columns = []
    except Exception:  # noqa: BLE001 - only used to describe the file
        columns = []
    result = VendorRunResult(
        vendor_id, f"{vendor_id}_{period}", period, str(path), "unregistered_vendor",
        Decision(BLOCK_BATCH, "Vendor is not in the registry. Nothing was loaded; onboarding is needed."),
        None, None, None, notes=[f"source columns: {columns}"],
    )
    _write_vendor_artifacts(result, contract, artifacts_root, data, run_id)
    return result


def build_summary(result: VendorRunResult, contract: Contract, sha256: str, run_id: str) -> dict[str, Any]:
    """The summary.json document for one vendor batch (also stored by the Databricks job)."""
    v = result.validation
    vendor = result.vendor
    return {
        "batch_id": result.batch_id,
        "run_id": run_id,
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "period": result.period,
        "source_file": result.source_file,
        "source_sha256": sha256,
        "contract": {"name": contract.name, "version": contract.version},
        "warehouse": None,
        "dry_run": False,
        "status": result.status,
        "decision": {"action": result.decision.action, "reason": result.decision.reason},
        "needs_agent": result.needs_agent,
        "counts": {
            "rows_total": result.rows_total,
            "rows_loaded": result.rows_loaded,
            "rows_quarantined": result.rows_quarantined,
            "rows_invalid": 0 if v is None else v.invalid_row_count,
        },
        "destination": {"clean_table": contract.clean_table, "quarantine_table": contract.quarantine_full_name},
        "vendor": {
            "vendor_id": result.vendor_id,
            "registered": vendor is not None,
            "template_id": None if vendor is None else vendor.template_id,
            "tier": None if vendor is None else vendor.tier,
            "owner": None if vendor is None else vendor.owner,
            "threshold": None if vendor is None else vendor.max_violation_rate,
            "typical_rows": None if vendor is None else vendor.typical_rows,
            "drift": None if result.mapped is None else result.mapped.drift.to_dict(),
            "conversion_failures": None if result.mapped is None else result.mapped.conversion_failures,
            "notes": result.notes,
        },
    }


def build_violations(result: VendorRunResult, contract: Contract) -> dict[str, Any]:
    """The violations.json document for one vendor batch."""
    if result.validation is not None:
        return result.validation.to_dict()
    return {
        "batch_id": result.batch_id,
        "contract": {"name": contract.name, "version": contract.version},
        "total_rows": 0,
        "invalid_rows": 0,
        "passed": False,
        "violations": [
            {
                "rule_id": f"{contract.name}.vendor.{result.status}",
                "column": None,
                "rule": result.status,
                "description": result.decision.reason,
                "severity": ERROR,
                "scope": "batch",
                "count": 0,
                "samples": [],
            }
        ],
    }


def write_batch_artifacts(root: Path, summary: dict[str, Any], violations: dict[str, Any]) -> Path:
    out = Path(root) / summary["batch_id"]
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (out / "violations.json").write_text(json.dumps(violations, indent=2), encoding="utf-8")
    return out


def _write_vendor_artifacts(
    result: VendorRunResult, contract: Contract, root: Path, data: bytes, run_id: str
) -> None:
    summary = build_summary(result, contract, hashlib.sha256(data).hexdigest(), run_id)
    result.artifacts_dir = write_batch_artifacts(root, summary, build_violations(result, contract))


# ---- whole run ------------------------------------------------------------------------


def discover_files(landing: str | Path, period: str) -> list[Path]:
    folder = Path(landing) / period
    if not folder.is_dir():
        raise FileNotFoundError(f"landing folder not found: {folder}")
    return sorted(p for p in folder.iterdir() if p.is_file() and not p.name.startswith(("_", ".")))


def run_vendors(
    landing: str | Path,
    period: str,
    vendors: dict[str, VendorConfig],
    contract: Contract,
    artifacts_root: str | Path,
    adapter: WarehouseAdapter | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[list[VendorRunResult], dict[str, Any]]:
    root = Path(artifacts_root)
    root.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    files = discover_files(landing, period)
    results: list[VendorRunResult] = []
    for i, path in enumerate(files, 1):
        vendor_id = path.stem
        if not VENDOR_ID.match(vendor_id):
            continue
        vendor = vendors.get(vendor_id)
        if vendor is None:
            results.append(_unregistered(path, vendor_id, period, root, contract, run_id))
        else:
            results.append(run_vendor_file(path, vendor, contract, period, root, adapter, run_id))
        if progress:
            progress(i, len(files))

    correlation = correlate(results)
    _write_run_outputs(root, run_id, period, results, correlation)
    (root / RUN_DIR / "summary.md").write_text(render_run_summary(results, correlation), encoding="utf-8")
    return results, correlation


@dataclass(frozen=True)
class CorrelationRecord:
    vendor_id: str
    template_id: str | None
    validated: bool
    status: str
    error_rules: tuple[str, ...]


def correlate(results: list[VendorRunResult]) -> dict[str, Any]:
    return correlate_records(
        [
            CorrelationRecord(
                r.vendor_id,
                r.vendor.template_id if r.vendor else None,
                r.validation is not None,
                r.status,
                tuple(r.error_rules()),
            )
            for r in results
        ]
    )


def correlate_records(records: list[CorrelationRecord]) -> dict[str, Any]:
    """Count how many vendors failed each rule. Isolated failures point at a vendor;
    widespread ones (many vendors, several templates) point at our own code or contract."""
    ran = [r for r in records if r.validated]
    threshold = max(WIDESPREAD_MIN_VENDORS, round(len(ran) * WIDESPREAD_SHARE))
    vendors_by_rule: dict[str, list[CorrelationRecord]] = defaultdict(list)
    for r in ran:
        for rule in r.error_rules:
            vendors_by_rule[rule].append(r)
    per_template_total = Counter(r.template_id for r in ran if r.template_id)

    rules = []
    for rule_id, failing in sorted(vendors_by_rule.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        templates = Counter(r.template_id for r in failing if r.template_id)
        n = len(failing)
        if n >= threshold and len(templates) >= 2:
            signal = "widespread"
        elif n >= 2 and len(templates) == 1 and n >= 0.5 * per_template_total[next(iter(templates))]:
            signal = "template_wide"
        elif n == 1:
            signal = "isolated"
        else:
            signal = "clustered"
        rules.append(
            {
                "rule_id": rule_id,
                "vendors_failing": n,
                "signal": signal,
                "templates": dict(templates),
                "vendor_ids": sorted(r.vendor_id for r in failing)[:25],
            }
        )
    return {
        "vendors_run": len(ran),
        "widespread_threshold": threshold,
        "unregistered_vendors": sorted(r.vendor_id for r in records if r.status == "unregistered_vendor"),
        "rules": rules,
    }


def run_log_rows(run_id: str, results: list[VendorRunResult]) -> list[dict[str, Any]]:
    rows = []
    for r in results:
        v = r.validation
        rows.append(
            {
                "run_id": run_id,
                "period": r.period,
                "vendor_id": r.vendor_id,
                "template_id": r.vendor.template_id if r.vendor else "",
                "tier": r.vendor.tier if r.vendor else "",
                "owner": r.vendor.owner if r.vendor else "",
                "source_file": Path(r.source_file).name,
                "status": r.status,
                "decision": r.decision.action,
                "rows_total": r.rows_total,
                "rows_loaded": r.rows_loaded,
                "rows_quarantined": r.rows_quarantined,
                "rows_invalid": 0 if v is None else v.invalid_row_count,
                "violation_rate": 0.0 if v is None else round(v.invalid_rate, 4),
                "threshold": r.vendor.max_violation_rate if r.vendor else "",
                "error_rules": ";".join(r.error_rules()),
                "warning_rules": ";".join(r.warning_rules()),
                "drift_detected": bool(r.mapped and r.mapped.drift.detected),
                "needs_agent": r.needs_agent,
            }
        )
    return rows


def scorecard(run_log: pd.DataFrame) -> pd.DataFrame:
    """Per-vendor health across every run in the log."""
    if run_log.empty:
        return pd.DataFrame()
    log = run_log.copy()
    log["clean"] = log["status"].eq("loaded")
    log["blocked"] = log["status"].isin(["blocked", "unreadable", "unregistered_vendor"])
    log["drift_detected"] = log["drift_detected"].astype(str).str.lower().eq("true")
    grouped = log.groupby("vendor_id")
    card = pd.DataFrame(
        {
            "template_id": grouped["template_id"].last(),
            "tier": grouped["tier"].last(),
            "owner": grouped["owner"].last(),
            "runs": grouped.size(),
            "clean_runs": grouped["clean"].sum(),
            "blocked_runs": grouped["blocked"].sum(),
            "rows_received": grouped["rows_total"].sum(),
            "rows_quarantined": grouped["rows_quarantined"].sum(),
            "drift_events": grouped["drift_detected"].sum(),
            "last_status": grouped["status"].last(),
        }
    )
    card["pass_rate"] = (card["clean_runs"] / card["runs"]).round(3)
    card["health"] = "green"
    card.loc[card["last_status"] == "partially_loaded", "health"] = "amber"
    card.loc[card["blocked_runs"] > 0, "health"] = "red"
    return card.reset_index().sort_values(["health", "rows_quarantined"], ascending=[False, False])


def _write_run_outputs(
    root: Path, run_id: str, period: str, results: list[VendorRunResult], correlation: dict[str, Any]
) -> None:
    out = root / RUN_DIR
    out.mkdir(parents=True, exist_ok=True)
    rows = run_log_rows(run_id, results)
    log_path = out / "run_log.csv"
    with log_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=RUN_LOG_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    history = out / "run_history.csv"
    new_history = not history.exists()
    with history.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=RUN_LOG_COLUMNS)
        if new_history:
            writer.writeheader()
        writer.writerows(rows)

    card = scorecard(pd.read_csv(history, dtype={"vendor_id": str, "template_id": str}, keep_default_na=False))
    card.to_csv(out / "vendor_scorecard.csv", index=False)
    (out / "correlation.json").write_text(json.dumps({"run_id": run_id, "period": period, **correlation}, indent=2), encoding="utf-8")


def render_run_summary(results: list[VendorRunResult], correlation: dict[str, Any]) -> str:
    """Markdown overview of a multi-vendor run (used for the Actions job summary)."""
    status = Counter(r.status for r in results)
    rows = sum(r.rows_total for r in results)
    loaded = sum(r.rows_loaded for r in results)
    quarantined = sum(r.rows_quarantined for r in results)
    lines = [
        "## Multi-vendor run",
        "",
        f"- Vendors: {len(results)} ({', '.join(f'{k}: {v}' for k, v in sorted(status.items()))})",
        f"- Rows: {rows} received, {loaded} loaded, {quarantined} quarantined",
        f"- Incidents for the agent: {sum(r.needs_agent for r in results)}",
        "",
        "### Rules failing across vendors",
        "",
        "| Rule | Vendors | Signal | Templates |",
        "|---|---|---|---|",
    ]
    for rule in correlation["rules"][:15]:
        templates = ", ".join(f"{k} ({v})" for k, v in rule["templates"].items())
        lines.append(f"| `{rule['rule_id']}` | {rule['vendors_failing']} | {rule['signal']} | {templates} |")
    if correlation["unregistered_vendors"]:
        lines += ["", f"Unregistered vendors needing onboarding: {', '.join(correlation['unregistered_vendors'])}"]
    return "\n".join(lines) + "\n"


def recheck(repo_root: str | Path, contract_path: str | Path, vendor_files: dict[str, str]) -> dict[str, list[str]]:
    """Re-run mapping and validation for some vendors with the repository's current
    templates, registry, overrides and contract. Returns vendor_id -> error rule ids.
    Used to prove that a proposed fix actually makes the failing vendors pass."""
    from contractsentinel.contract import load_contract
    from contractsentinel.vendors.registry import load_registry
    from contractsentinel.vendors.templates import load_templates

    root = Path(repo_root)
    contract = load_contract(contract_path)
    vendors = load_registry(root / "vendors" / "registry.csv", load_templates(root / "vendors" / "templates"))
    out: dict[str, list[str]] = {}
    for vid, source in vendor_files.items():
        vendor = vendors.get(vid)
        if vendor is None:
            out[vid] = [f"{contract.name}.vendor.unregistered_vendor"]
            continue
        try:
            source_frame = read_bytes(Path(source).read_bytes(), vendor.template)
        except ReaderError:
            out[vid] = [f"{contract.name}.vendor.unreadable"]
            continue
        mapped = map_batch(source_frame, vendor)
        validation = validate(mapped.canonical, contract, f"{vid}_recheck", raw_df=mapped.renamed)
        _vendor_checks(validation, mapped, vendor, contract)
        out[vid] = sorted({v.rule_id for v in validation.error_violations})
    return out
