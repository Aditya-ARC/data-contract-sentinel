# Databricks notebook source
# MAGIC %md
# MAGIC # 00 Setup
# MAGIC Creates the schemas, the landing volume and the config tables. Run once, and again
# MAGIC after changing templates, the registry or vendor overrides in Git.
# MAGIC
# MAGIC The first cell installs this repository as a Python package so Spark workers can
# MAGIC import it. If it fails, replace `../..` with the full path of this Git folder,
# MAGIC for example `/Workspace/Users/you@example.com/data-contract-sentinel`.

# COMMAND ----------

# MAGIC %pip install --quiet ../..

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

# MAGIC %run ./_config

# COMMAND ----------

for schema in ("landing", "bronze", "silver", "quarantine", "ops", "config", "gold"):
    spark.sql(f"CREATE SCHEMA IF NOT EXISTS {CATALOG}.{schema}")
spark.sql(f"CREATE VOLUME IF NOT EXISTS {CATALOG}.landing.vendor_files")
print("schemas and volume ready:", VOLUME)

# COMMAND ----------

# Config tables: the registry and templates as data, so dashboards and Genie can join on them.
import json

import pandas as pd

registry_rows = [
    {
        "vendor_id": v.vendor_id,
        "vendor_name": v.vendor_name,
        "template_id": v.template_id,
        "tier": v.tier,
        "owner": v.owner,
        "max_violation_rate": v.max_violation_rate,
        "typical_rows": v.typical_rows,
        "format": v.template.format,
        "has_overrides": bool(v.overrides),
        "effective_mapping_json": json.dumps(
            {"columns": v.template.columns, "conversions": v.template.conversions, "constants": v.template.constants}
        ),
    }
    for v in VENDORS.values()
]
spark.createDataFrame(pd.DataFrame(registry_rows)).write.mode("overwrite").option(
    "overwriteSchema", "true"
).saveAsTable(T["registry"])

template_rows = [
    {"template_id": t.id, "format": t.format, "description": t.description,
     "definition_json": json.dumps({"reader": t.reader, "columns": t.columns, "conversions": t.conversions})}
    for t in TEMPLATES.values()
]
spark.createDataFrame(pd.DataFrame(template_rows)).write.mode("overwrite").saveAsTable(T["templates"])

roster = pd.read_csv(REPO_ROOT / "contracts" / "reference" / "agent_roster.csv", dtype=str)
spark.createDataFrame(roster).write.mode("overwrite").saveAsTable(T["roster"])
print(f"{len(registry_rows)} vendors, {len(template_rows)} templates, {len(roster)} agents loaded")
