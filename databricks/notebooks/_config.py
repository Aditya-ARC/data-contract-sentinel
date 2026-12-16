# Databricks notebook source
# MAGIC %md
# MAGIC ## Shared settings
# MAGIC Run by the other notebooks with `%run ./_config`. Reads the widgets, finds the
# MAGIC repository root (this Git folder), and loads the contract, templates and registry.

# COMMAND ----------

import re
from pathlib import Path

dbutils.widgets.text("catalog", "workspace", "Catalog")
dbutils.widgets.text("period", "2026-11", "Statement period (YYYY-MM)")

CATALOG = dbutils.widgets.get("catalog").strip()
PERIOD = dbutils.widgets.get("period").strip()
if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", CATALOG):
    raise ValueError(f"catalog must be a plain identifier, got {CATALOG!r}")
if not re.fullmatch(r"\d{4}-\d{2}", PERIOD):
    raise ValueError(f"period must look like 2026-11, got {PERIOD!r}")

# Notebooks run with their own folder as the working directory: databricks/notebooks/
REPO_ROOT = Path.cwd().parents[1]
VOLUME = f"/Volumes/{CATALOG}/landing/vendor_files"
ARTIFACTS = f"{VOLUME}/_artifacts"
CHECKPOINTS = f"{VOLUME}/_checkpoints"

T = {
    "files": f"{CATALOG}.bronze.vendor_files",
    "raw": f"{CATALOG}.bronze.raw_records",
    "silver": f"{CATALOG}.silver.statement_lines",
    "quarantine": f"{CATALOG}.quarantine.statement_lines",
    "outcomes": f"{CATALOG}.ops.latest_outcomes",
    "runs": f"{CATALOG}.ops.vendor_runs",
    "violations": f"{CATALOG}.ops.rule_violations",
    "correlation": f"{CATALOG}.ops.rule_correlation",
    "registry": f"{CATALOG}.config.vendor_registry",
    "templates": f"{CATALOG}.config.vendor_templates",
    "roster": f"{CATALOG}.config.agent_roster",
}

from contractsentinel.contract import load_contract
from contractsentinel.vendors.registry import load_registry
from contractsentinel.vendors.templates import load_templates

CONTRACT = load_contract(REPO_ROOT / "contracts" / "commission_statement.yaml")
TEMPLATES = load_templates(REPO_ROOT / "vendors" / "templates")
VENDORS = load_registry(REPO_ROOT / "vendors" / "registry.csv", TEMPLATES)
print(f"catalog={CATALOG} period={PERIOD} vendors={len(VENDORS)} templates={len(TEMPLATES)}")
