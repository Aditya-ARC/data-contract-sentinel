-- Queries for the vendor health dashboard (Databricks AI/BI dashboard).
-- Replace `workspace` if you used a different catalog.

-- 1. Headline counters for the latest period
SELECT
  count(*)                                   AS vendors,
  count_if(health = 'green')                 AS green,
  count_if(health = 'amber')                 AS amber,
  count_if(health = 'red')                   AS red,
  sum(rows_quarantined)                      AS rows_quarantined
FROM workspace.gold.vendor_scorecard;

-- 2. Vendors needing attention (table, sorted by impact)
SELECT vendor_id, vendor_name, tier, owner, template_id, last_status, health,
       rows_quarantined, drift_events, pass_rate
FROM workspace.gold.vendor_scorecard
WHERE health <> 'green'
ORDER BY health = 'red' DESC, tier = 'high_volume' DESC, rows_quarantined DESC;

-- 3. Rules failing across vendors (bar chart: vendors_failing by rule_id, colored by signal)
SELECT rule_id, vendors_failing, rows_failing, signal
FROM workspace.gold.rule_failures
ORDER BY vendors_failing DESC;

-- 4. Health by template (stacked bar: vendors by template_id and health)
SELECT template_id, health, count(*) AS vendors
FROM workspace.gold.vendor_scorecard
GROUP BY ALL;

-- 5. Net commission by product line and state (map or bar chart)
SELECT period, product_line, state, net_commission, statement_lines
FROM workspace.gold.commission_monthly;

-- 6. Quarantine detail for one vendor (table with a vendor_id filter)
SELECT vendor_id, row_number, outcome, rule_ids, raw_json
FROM workspace.quarantine.statement_lines
WHERE vendor_id = :vendor_id
ORDER BY row_number;
