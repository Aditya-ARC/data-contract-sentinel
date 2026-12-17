# Databricks notebook source
# MAGIC %md
# MAGIC # 04 Publish gold
# MAGIC Business-facing tables for the dashboard and the Genie space:
# MAGIC * `gold.commission_monthly`: commissions by period, carrier, product line and state.
# MAGIC * `gold.vendor_scorecard`: each vendor's health across periods, using the latest run of each period.
# MAGIC * `gold.rule_failures`: which rules fail most, at how many vendors, in the latest run.

# COMMAND ----------

dbutils.widgets.text("catalog", "workspace", "Catalog")
CATALOG = dbutils.widgets.get("catalog").strip()
import re

if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", CATALOG):
    raise ValueError("catalog must be a plain identifier")

# COMMAND ----------

spark.sql(f"""
CREATE OR REPLACE TABLE {CATALOG}.gold.commission_monthly
COMMENT 'Commission statement lines that passed the contract, by month, carrier, product line and state.'
AS SELECT
  date_format(statement_period_end, 'yyyy-MM') AS period,
  carrier_id,
  product_line,
  state,
  count(*)                                        AS statement_lines,
  count(DISTINCT agent_npn)                       AS agents,
  count(DISTINCT vendor_id)                       AS vendors,
  sum(premium_amount)                             AS premium,
  sum(CASE WHEN commission_type <> 'chargeback' THEN commission_amount ELSE 0 END) AS commission_paid,
  sum(CASE WHEN commission_type = 'chargeback' THEN commission_amount ELSE 0 END)  AS chargebacks,
  sum(commission_amount)                          AS net_commission
FROM {CATALOG}.silver.statement_lines
GROUP BY ALL
""")

# COMMAND ----------

spark.sql(f"""
CREATE OR REPLACE TABLE {CATALOG}.gold.vendor_scorecard
COMMENT 'Health of each vendor across periods (latest run per period): pass rate, quarantined rows, drift events and current status.'
AS WITH ranked AS (
  -- latest run of each vendor and period: a rerun of the same period replaces it, never double counts
  SELECT r.*, g.vendor_name,
         ROW_NUMBER() OVER (PARTITION BY r.vendor_id, r.period ORDER BY r.run_at DESC) AS rn
  FROM {CATALOG}.ops.vendor_runs r
  LEFT JOIN {CATALOG}.config.vendor_registry g USING (vendor_id)
),
runs AS (SELECT * FROM ranked WHERE rn = 1)
SELECT
  vendor_id,
  max_by(vendor_name, run_at)                         AS vendor_name,
  max_by(template_id, run_at)                         AS template_id,
  max_by(tier, run_at)                                AS tier,
  max_by(owner, run_at)                               AS owner,
  count(*)                                            AS runs,
  count_if(status = 'loaded')                         AS clean_runs,
  count_if(status IN ('blocked', 'unreadable', 'unregistered_vendor')) AS blocked_runs,
  sum(rows_total)                                     AS rows_received,
  sum(rows_quarantined)                               AS rows_quarantined,
  count_if(drift_detected)                            AS drift_events,
  round(count_if(status = 'loaded') / count(*), 3)    AS pass_rate,
  max_by(status, run_at)                              AS last_status,
  max(run_at)                                         AS last_run_at,
  CASE
    WHEN max_by(status, run_at) IN ('blocked', 'unreadable', 'unregistered_vendor') THEN 'red'
    WHEN max_by(status, run_at) = 'partially_loaded' THEN 'amber'
    ELSE 'green'
  END                                                 AS health
FROM runs
GROUP BY vendor_id
""")

# COMMAND ----------

spark.sql(f"""
CREATE OR REPLACE TABLE {CATALOG}.gold.rule_failures
COMMENT 'Error rules in the latest run of each period: how many vendors and rows failed, and the cross-vendor signal.'
AS WITH latest AS (
  SELECT period, max(run_id) AS run_id FROM {CATALOG}.ops.rule_violations GROUP BY period
)
SELECT
  v.period,
  v.rule_id,
  count(DISTINCT v.vendor_id)                 AS vendors_failing,
  count(DISTINCT v.template_id)               AS templates,
  sum(v.rows)                                 AS rows_failing,
  coalesce(first(c.signal, true), 'not_validated') AS signal,  -- unregistered or unreadable files are not correlated
  first(v.description)                        AS example_description
FROM {CATALOG}.ops.rule_violations v
JOIN latest USING (period, run_id)
LEFT JOIN {CATALOG}.ops.rule_correlation c ON c.run_id = v.run_id AND c.rule_id = v.rule_id
WHERE v.severity = 'error'
GROUP BY v.period, v.rule_id
""")

for table in ("commission_monthly", "vendor_scorecard", "rule_failures"):
    print(table, spark.table(f"{CATALOG}.gold.{table}").count(), "rows")
