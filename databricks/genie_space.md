# Genie space: Vendor contract health

Lets business users ask plain-English questions about vendor data quality and commissions.
Create it in Databricks under **Genie** > **New**, then paste the sections below.

## Title

Vendor contract health

## Description

Commission statements received from every vendor, validated against one canonical data
contract. Ask which vendors are failing, why, and what was loaded.

## Tables

| Table | What it holds |
|---|---|
| `workspace.gold.vendor_scorecard` | One row per vendor: health (green, amber, red), pass rate, rows quarantined, drift events, owner |
| `workspace.gold.rule_failures` | Each failing contract rule in the latest run: how many vendors and rows, and the cross-vendor signal |
| `workspace.gold.commission_monthly` | Loaded commissions by month, carrier, product line and state |
| `workspace.ops.vendor_runs` | One row per vendor file per run: status, row counts, error rules, drift flag |
| `workspace.quarantine.statement_lines` | Rows that failed the contract, with the rule ids and the raw source record |
| `workspace.config.vendor_registry` | Vendor master: name, template (file layout), tier, owner, threshold |

## General instructions

- A vendor's health is `red` when its latest file was blocked or unreadable, `amber` when some rows were quarantined, and `green` when everything loaded.
- `signal` in `rule_failures` means: `isolated` (one vendor), `clustered` (a few vendors on one template), `template_wide` (most vendors on one template), `widespread` (many vendors across templates, usually a contract or upstream change rather than a vendor problem), `not_validated` (the file could not be validated at all, for example an unregistered vendor).
- `tier = 'high_volume'` vendors matter most; mention them first when ranking problems.
- Commission amounts are in US dollars. Chargebacks are negative amounts.
- `rule_ids` in quarantine is a semicolon-separated list of contract rule ids.
- Periods are strings like `2026-11`.

## Sample questions

- Which high-volume vendors are red right now, and who owns them?
- Which rule is failing at the most vendors, and is it widespread?
- How many rows were quarantined for each template?
- Show net commission by product line for 2026-11.
- Which vendors had a schema drift event?
- What are the most common reasons rows were quarantined for vendor V0042?

## Example SQL (add under Instructions > SQL queries)

```sql
-- Vendors needing attention, most important first
SELECT vendor_id, vendor_name, tier, owner, last_status, health, rows_quarantined
FROM workspace.gold.vendor_scorecard
WHERE health <> 'green'
ORDER BY health = 'red' DESC, tier = 'high_volume' DESC, rows_quarantined DESC
```

```sql
-- Quarantined rows by rule
SELECT rule_id, count(*) AS rows_quarantined
FROM workspace.quarantine.statement_lines
LATERAL VIEW explode(split(rule_ids, ';')) r AS rule_id
GROUP BY rule_id
ORDER BY rows_quarantined DESC
```
