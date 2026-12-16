# Databricks notebook source
# MAGIC %md
# MAGIC # 03 Map, validate and route
# MAGIC Every vendor file is mapped with its template and validated against the one canonical
# MAGIC contract, in parallel (one Spark task per vendor file, same code as the local pipeline).
# MAGIC
# MAGIC * Clean rows are cast to their types and **MERGE**d into `silver.statement_lines`.
# MAGIC * Bad rows (or a whole blocked batch) go to `quarantine.statement_lines` with the failed rules.
# MAGIC * One row per vendor file goes to `ops.vendor_runs`, failed rules to `ops.rule_violations`,
# MAGIC   and the cross-vendor correlation to `ops.rule_correlation`.
# MAGIC * The run is exported to the volume in the layout the investigation agent reads.

# COMMAND ----------

# MAGIC %pip install --quiet ../..

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

# MAGIC %run ./_config

# COMMAND ----------

import json
from datetime import datetime, timezone

import pandas as pd
from pyspark.sql import functions as F

from contractsentinel.vendors.spark_jobs import spark_process, typed_columns

RUN_ID = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

# Latest parse of each file for this period.
raw = spark.table(T["raw"]).where(F.col("period") == PERIOD)
latest = raw.groupBy("source_file").agg(F.max("parsed_at").alias("parsed_at"))
raw = raw.join(latest, ["source_file", "parsed_at"]).drop("parsed_at")

# Materialize once: serverless compute has no DataFrame cache, and every later step reads this.
spark_process(raw, VENDORS, CONTRACT, RUN_ID).write.mode("overwrite").option(
    "overwriteSchema", "true"
).saveAsTable(T["outcomes"])
out = spark.table(T["outcomes"])
rows = out.where("record_type = 'row'")
summary_rows = out.where("record_type = 'summary'").select("vendor_id", "summary_json", "violations_json").collect()
print(f"run {RUN_ID}: {len(summary_rows)} vendor files processed")

# COMMAND ----------

# Silver: clean rows, typed, merged on the business key so reruns never duplicate lines.
typed = (
    rows.where("outcome = 'clean'")
    .selectExpr(*[f"{expr} AS {name}" for name, expr in typed_columns(CONTRACT)], "period", "source_file")
    .withColumn("run_id", F.lit(RUN_ID))
    .withColumn("loaded_at", F.current_timestamp())
)
if not spark.catalog.tableExists(T["silver"]):
    typed.limit(0).write.saveAsTable(T["silver"])
typed.createOrReplaceTempView("clean_lines")
spark.sql(f"""
    MERGE INTO {T['silver']} AS t
    USING clean_lines AS s
    ON t.vendor_id = s.vendor_id AND t.statement_id = s.statement_id
       AND t.policy_id = s.policy_id AND t.commission_type = s.commission_type
    WHEN MATCHED THEN UPDATE SET *
    WHEN NOT MATCHED THEN INSERT *
""")
print("silver rows:", spark.table(T["silver"]).count())

# COMMAND ----------

# Quarantine: replace this period's quarantined rows for the vendors in this run.
bad = (
    rows.where("outcome IN ('quarantined', 'held')")
    .select("vendor_id", "period", "source_file", "row_number", "outcome", "rule_ids", "raw_json")
    .withColumn("run_id", F.lit(RUN_ID))
    .withColumn("quarantined_at", F.current_timestamp())
)
if not spark.catalog.tableExists(T["quarantine"]):
    bad.limit(0).write.saveAsTable(T["quarantine"])
spark.createDataFrame([(r.vendor_id,) for r in summary_rows], "vendor_id string").createOrReplaceTempView("run_vendors")
spark.sql(f"DELETE FROM {T['quarantine']} WHERE period = '{PERIOD}' AND vendor_id IN (SELECT vendor_id FROM run_vendors)")
bad.write.mode("append").saveAsTable(T["quarantine"])
print("quarantined rows this period:", spark.table(T["quarantine"]).where(F.col("period") == PERIOD).count())

# COMMAND ----------

# Ops: one row per vendor file, plus every failed rule.
summaries = [json.loads(r.summary_json) for r in summary_rows]
violation_docs = [json.loads(r.violations_json) for r in summary_rows]

def _rules(doc, severity):
    return ";".join(sorted({v["rule_id"] for v in doc["violations"] if v["severity"] == severity}))


runs = pd.DataFrame([
    {
        "run_id": RUN_ID,
        "period": s["period"],
        "vendor_id": s["vendor"]["vendor_id"],
        "template_id": s["vendor"]["template_id"] or "",
        "tier": s["vendor"]["tier"] or "",
        "owner": s["vendor"]["owner"] or "",
        "source_file": s["source_file"].rsplit("/", 1)[-1],
        "status": s["status"],
        "decision": s["decision"]["action"],
        "rows_total": s["counts"]["rows_total"],
        "rows_loaded": s["counts"]["rows_loaded"],
        "rows_quarantined": s["counts"]["rows_quarantined"],
        "rows_invalid": s["counts"]["rows_invalid"],
        "violation_rate": round(s["counts"]["rows_invalid"] / s["counts"]["rows_total"], 4) if s["counts"]["rows_total"] else 0.0,
        "threshold": s["vendor"]["threshold"],
        "error_rules": _rules(doc, "error"),
        "warning_rules": _rules(doc, "warning"),
        "drift_detected": bool((s["vendor"].get("drift") or {}).get("detected")),
        "needs_agent": s["needs_agent"],
        "run_at": s["run_at"],
    }
    for s, doc in zip(summaries, violation_docs)
])
spark.createDataFrame(runs).write.mode("append").option("mergeSchema", "true").saveAsTable(T["runs"])

violations = pd.DataFrame([
    {
        "run_id": RUN_ID,
        "period": PERIOD,
        "vendor_id": s["vendor"]["vendor_id"],
        "template_id": s["vendor"]["template_id"] or "",
        "rule_id": v["rule_id"],
        "severity": v["severity"],
        "scope": v["scope"],
        "rows": v["count"],
        "description": v["description"],
    }
    for s, doc in zip(summaries, violation_docs)
    for v in doc["violations"]
])
if len(violations):
    spark.createDataFrame(violations).write.mode("append").saveAsTable(T["violations"])

# COMMAND ----------

# Correlation and agent export. Source paths are rewritten to data/landing/<period>/<file>,
# which is where the investigate workflow downloads the files.
from contractsentinel.vendors.spark_jobs import export_artifacts

for s in summaries:
    s["source_file"] = f"data/landing/{PERIOD}/{s['source_file'].rsplit('/', 1)[-1]}"
history = spark.table(T["runs"]).toPandas()
correlation = export_artifacts(summaries, violation_docs, f"{ARTIFACTS}/{RUN_ID}", history)

corr_rows = pd.DataFrame([
    {"run_id": RUN_ID, "period": PERIOD, "rule_id": r["rule_id"], "vendors_failing": r["vendors_failing"],
     "signal": r["signal"], "templates_json": json.dumps(r["templates"]), "vendor_ids": ",".join(r["vendor_ids"])}
    for r in correlation["rules"]
])
if len(corr_rows):
    spark.createDataFrame(corr_rows).write.mode("append").saveAsTable(T["correlation"])

needs_agent = int(runs["needs_agent"].sum())
print(f"vendors needing investigation: {needs_agent}; artifacts: {ARTIFACTS}/{RUN_ID}")
dbutils.jobs.taskValues.set("run_id", RUN_ID)
dbutils.jobs.taskValues.set("needs_agent", needs_agent)
