"""PySpark layer for running the multi-vendor pipeline on Databricks.

The rules stay in one place: every Spark step calls the same Python functions the
local pipeline uses (readers, mapping, validation, failure policy). Spark adds
scale: each vendor file is processed in parallel with ``applyInPandas``, one
group per vendor file, so 1,000 vendors run as 1,000 independent tasks.

Data flow (tables are created by the notebooks in databricks/):

  landing volume --Auto Loader (binaryFile)--> bronze.vendor_files
  bronze.vendor_files --parse per file--> bronze.raw_records (one row per source row)
  bronze.raw_records --map + validate per vendor file--> outcomes
  outcomes --> silver.statement_lines (MERGE), quarantine.statement_lines, ops.vendor_runs
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pandas as pd

from contractsentinel.contract import Contract
from contractsentinel.pipeline import BLOCK_BATCH, Decision, decide
from contractsentinel.validator import validate
from contractsentinel.vendors.mapping import map_batch
from contractsentinel.vendors.pipeline import (
    CorrelationRecord,
    VendorRunResult,
    _status,
    _vendor_checks,
    build_summary,
    build_violations,
    correlate_records,
    write_batch_artifacts,
)
from contractsentinel.vendors.readers import ReaderError, detect_format, read_bytes
from contractsentinel.vendors.registry import VendorConfig
from contractsentinel.vendors.templates import Template

RAW_SCHEMA = (
    "vendor_id string, period string, source_file string, source_sha256 string, "
    "row_number int, record_json string, parse_error string"
)


def outcome_schema(contract: Contract) -> str:
    """Spark DDL for the per-vendor processing output: one row per source row plus
    one summary row per vendor file (record_type = 'summary')."""
    fields = ", ".join(f"{name} string" for name in contract.field_names if name != "vendor_id")
    return (
        "record_type string, vendor_id string, period string, source_file string, row_number int, "
        f"outcome string, rule_ids string, {fields}, raw_json string, summary_json string, violations_json string"
    )


def _generic_template(path: str) -> Template:
    """Reader used for files from unregistered vendors, just to keep their rows in bronze."""
    fmt = detect_format(path) or "csv"
    return Template(id="_unregistered", description="", format=fmt, reader={})


# ---- step 1: parse files into raw rows ------------------------------------------------


def parse_files(pdf: pd.DataFrame, vendors: dict[str, VendorConfig]) -> pd.DataFrame:
    """Input columns: vendor_id, period, path, content (bytes). One output row per source row."""
    out: list[dict[str, Any]] = []
    for row in pdf.itertuples(index=False):
        data = bytes(row.content)
        vendor = vendors.get(row.vendor_id)
        template = vendor.template if vendor else _generic_template(row.path)
        base = {
            "vendor_id": row.vendor_id,
            "period": row.period,
            "source_file": row.path,
            "source_sha256": hashlib.sha256(data).hexdigest(),
        }
        try:
            frame = read_bytes(data, template)
        except ReaderError as exc:
            out.append({**base, "row_number": 0, "record_json": None, "parse_error": str(exc)})
            continue
        for i, record in enumerate(frame.to_dict("records")):
            out.append({**base, "row_number": i + 2, "record_json": json.dumps(record), "parse_error": None})
    return pd.DataFrame(out, columns=[c.split()[0] for c in RAW_SCHEMA.split(", ")])


# ---- step 2: map and validate one vendor file ------------------------------------------


def _empty_outcome(contract: Contract) -> dict[str, Any]:
    return {name: None for name in contract.field_names if name != "vendor_id"}


def process_vendor_file(
    pdf: pd.DataFrame, vendors: dict[str, VendorConfig], contract: Contract, run_id: str
) -> pd.DataFrame:
    """Input: all raw rows of one vendor file. Output: outcome rows plus one summary row."""
    pdf = pdf.sort_values("row_number")
    first = pdf.iloc[0]
    vendor_id, period, source_file, sha = first.vendor_id, first.period, first.source_file, first.source_sha256
    vendor = vendors.get(vendor_id)
    batch_id = f"{vendor_id}_{period}"
    rows: list[dict[str, Any]] = []

    parse_errors = pdf["parse_error"].dropna()
    if vendor is None or len(parse_errors):
        status = "unregistered_vendor" if vendor is None else "unreadable"
        reason = (
            "Vendor is not in the registry. Nothing was loaded; onboarding is needed."
            if vendor is None
            else f"File could not be read as {vendor.template.format}: {parse_errors.iloc[0]}"
        )
        result = VendorRunResult(vendor_id, batch_id, period, source_file, status,
                                 Decision(BLOCK_BATCH, reason), None, vendor, None,
                                 rows_total=int(pdf["record_json"].notna().sum()))
        for rec in pdf.itertuples(index=False):
            if rec.record_json is None:
                continue
            rows.append({"record_type": "row", "vendor_id": vendor_id, "period": period, "source_file": source_file,
                         "row_number": int(rec.row_number), "outcome": "held", "rule_ids": status,
                         **_empty_outcome(contract), "raw_json": rec.record_json,
                         "summary_json": None, "violations_json": None})
    else:
        source = pd.DataFrame([json.loads(r) for r in pdf["record_json"]]).fillna("").astype(str)
        mapped = map_batch(source, vendor)
        validation = validate(mapped.canonical, contract, batch_id, raw_df=mapped.renamed)
        _vendor_checks(validation, mapped, vendor, contract)
        decision = decide(validation, contract, vendor.max_violation_rate)
        blocked = decision.action == BLOCK_BATCH
        invalid = set(validation.invalid_index())
        quarantined = len(source) if blocked else (len(invalid) if not validation.passed else 0)
        result = VendorRunResult(
            vendor_id, batch_id, period, source_file, _status(decision.action), decision, validation,
            vendor, mapped, rows_total=len(source), rows_loaded=0 if blocked else len(source) - len(invalid),
            rows_quarantined=quarantined,
        )
        raw_records = list(pdf["record_json"])
        for idx in range(len(source)):
            bad = blocked or idx in invalid
            values = {name: mapped.canonical.at[idx, name] if name in mapped.canonical.columns else None
                      for name in contract.field_names if name != "vendor_id"}
            rows.append({
                "record_type": "row", "vendor_id": vendor_id, "period": period, "source_file": source_file,
                "row_number": idx + 2, "outcome": "quarantined" if bad else "clean",
                "rule_ids": ";".join(validation.row_failures.get(idx, [])) or ("batch.blocked" if bad else ""),
                **values, "raw_json": raw_records[idx], "summary_json": None, "violations_json": None,
            })

    summary = build_summary(result, contract, sha, run_id)
    rows.append({
        "record_type": "summary", "vendor_id": vendor_id, "period": period, "source_file": source_file,
        "row_number": 0, "outcome": summary["status"], "rule_ids": ";".join(result.error_rules()),
        **_empty_outcome(contract), "raw_json": None, "summary_json": json.dumps(summary),
        "violations_json": json.dumps(build_violations(result, contract)),
    })
    columns = [c.split()[0] for c in outcome_schema(contract).split(", ")]
    return pd.DataFrame(rows, columns=columns)


# ---- step 3: run-level outputs from the summary rows ---------------------------------------


def correlation_from_summaries(summaries: list[dict[str, Any]], violations: list[dict[str, Any]]) -> dict[str, Any]:
    records = []
    for summary, doc in zip(summaries, violations):
        errors = tuple(sorted({v["rule_id"] for v in doc.get("violations", []) if v.get("severity") == "error"}))
        vendor = summary.get("vendor") or {}
        validated = summary["status"] not in ("unregistered_vendor", "unreadable")
        records.append(CorrelationRecord(summary["batch_id"].split("_")[0], vendor.get("template_id"),
                                         validated, summary["status"], errors if validated else ()))
    return correlate_records(records)


def export_artifacts(
    summaries: list[dict[str, Any]], violations: list[dict[str, Any]], root: str | Path, run_log: pd.DataFrame
) -> dict[str, Any]:
    """Write the same artifact layout the local pipeline writes, so the investigation agent
    can be pointed at a Databricks run without any changes."""
    root = Path(root)
    for summary, doc in zip(summaries, violations):
        write_batch_artifacts(root, summary, doc)
    correlation = correlation_from_summaries(summaries, violations)
    run_dir = root / "_run"
    run_dir.mkdir(parents=True, exist_ok=True)
    period = summaries[0]["period"] if summaries else ""
    run_id = summaries[0].get("run_id", "") if summaries else ""
    (run_dir / "correlation.json").write_text(
        json.dumps({"run_id": run_id, "period": period, **correlation}, indent=2), encoding="utf-8"
    )
    run_log.to_csv(run_dir / "run_history.csv", index=False)
    return correlation


# ---- Spark glue (needs pyspark; used by the Databricks notebooks and local tests) ----------


def spark_parse(files_df, vendors: dict[str, VendorConfig]):
    """files_df columns: vendor_id, period, path, content. Returns bronze raw rows."""
    return files_df.groupBy("path").applyInPandas(lambda pdf: parse_files(pdf, vendors), RAW_SCHEMA)


def spark_process(raw_df, vendors: dict[str, VendorConfig], contract: Contract, run_id: str):
    """raw_df: bronze raw rows. Returns outcome rows and summary rows (record_type)."""
    return raw_df.groupBy("vendor_id", "source_file").applyInPandas(
        lambda pdf: process_vendor_file(pdf, vendors, contract, run_id), outcome_schema(contract)
    )


def typed_columns(contract: Contract) -> list[tuple[str, str]]:
    """(column, Spark SQL expression) pairs that cast clean rows to destination types."""
    out = [("vendor_id", "vendor_id")]
    for spec in contract.fields:
        if spec.name == "vendor_id":
            continue
        name = spec.name
        if spec.type == "decimal":
            out.append((name, f"CAST(NULLIF({name}, '') AS DECIMAL(18,{spec.scale}))"))
        elif spec.type == "integer":
            out.append((name, f"CAST(NULLIF({name}, '') AS BIGINT)"))
        elif spec.type == "date":
            out.append((name, f"TO_DATE(NULLIF({name}, ''), 'yyyy-MM-dd')"))
        else:
            out.append((name, f"NULLIF({name}, '')"))
    return out
