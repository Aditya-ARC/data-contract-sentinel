# Running on Databricks

The same Python code that runs locally also runs on Databricks. Spark adds scale: every
vendor file is processed as its own task with `applyInPandas`, so 1,000 vendors run in
parallel, and the results land in Unity Catalog tables that feed a dashboard and a Genie
space.

Everything here works on **Databricks Free Edition** (serverless compute, one small SQL
warehouse, no credit card).

## Data flow

```mermaid
flowchart LR
    L[(landing volume<br/>1,001 vendor files<br/>CSV, JSON, Excel)] -->|Auto Loader<br/>binaryFile| B1[(bronze.vendor_files)]
    B1 -->|parse with each<br/>vendor's template| B2[(bronze.raw_records)]
    B2 -->|map + validate<br/>one Spark task per vendor file| O[(ops.latest_outcomes)]
    O -->|MERGE clean rows| S[(silver.statement_lines)]
    O -->|failed rows + rules| Q[(quarantine.statement_lines)]
    O --> R[(ops.vendor_runs<br/>ops.rule_violations<br/>ops.rule_correlation)]
    S --> G1[(gold.commission_monthly)]
    R --> G2[(gold.vendor_scorecard)]
    R --> G3[(gold.rule_failures)]
    G1 & G2 & G3 --> D[AI/BI dashboard]
    G1 & G2 & G3 --> GN[Genie space]
    R -->|artifacts in the volume| A[investigation agent<br/>GitHub Actions]
```

| Schema | Tables | Purpose |
|---|---|---|
| `landing` | volume `vendor_files` | where vendor files arrive, plus run artifacts for the agent |
| `bronze` | `vendor_files`, `raw_records` | every file and every source row exactly as received |
| `silver` | `statement_lines` | clean, typed rows that passed the contract, merged on the business key |
| `quarantine` | `statement_lines` | rows that failed, with the rule ids and the raw record |
| `ops` | `vendor_runs`, `rule_violations`, `rule_correlation`, `latest_outcomes` | one row per vendor file per run, every failed rule, the cross-vendor signal |
| `config` | `vendor_registry`, `vendor_templates`, `agent_roster` | the registry and reference data as tables, for dashboards and Genie |
| `gold` | `commission_monthly`, `vendor_scorecard`, `rule_failures` | business-facing tables |

## Setup (about 15 minutes)

1. **Sign up for Free Edition** at databricks.com/learn/free-edition. Free Edition shows no
   "Manage Trial" button; if you see one, you are in a time-limited trial workspace instead.
2. **Add the repo as a Git folder.** Workspace > Home > Create > Git folder, URL
   `https://github.com/Aditya-ARC/data-contract-sentinel.git`. The repo is public, so no Git
   credential is needed. Switch the folder to the branch you want to run.
3. **Run the notebooks** in `databricks/notebooks/`, in order, on Serverless compute:

| Notebook | What it does | Expected output (default data) |
|---|---|---|
| `00_setup` | installs the package, creates schemas, the volume and the config tables | `1000 vendors, 6 templates, 5000 agents loaded` |
| `01_generate_vendor_files` | writes one synthetic file per vendor into the volume, with known problems | `wrote 1001 vendor files ... 92 have injected problems` |
| `02_ingest_bronze` | Auto Loader picks up new files; each file is parsed with its vendor's reader | `raw rows for 2026-11 : 72807` |
| `03_map_validate` | maps, validates and routes every vendor file in parallel; exports agent artifacts | `vendors needing investigation: 86` |
| `04_publish_gold` | builds the gold tables | `commission_monthly 2434`, `vendor_scorecard 1001`, `rule_failures 12` |

Each notebook takes the widgets `catalog` (default `workspace`) and `period` (default `2026-11`).
Notebook 01 is demo-only; in production vendors drop their own files in the volume.

## Dashboard

`databricks/dashboards/vendor_contract_health.lvdash.json` opens as an AI/BI dashboard from
the Git folder. It contains five datasets, the title and six headline tiles. The published
version adds three visuals in the editor:

- **Rules failing across vendors**: bar, `Rule failures` dataset, x `rule_id`, y `vendors_failing`, color `signal`, sorted descending.
- **Vendor health by file layout**: bar, `Vendor scorecard`, x `template_id`, y count of `vendor_id`, color `health`.
- **Vendors needing attention**: table, `Vendor scorecard`, filtered to `red` and `amber`, sorted by `rows_quarantined`.

Publish with the default "share data permission" and no materialization.

## Genie space

Create it from Genie > New > Create manually > Connect sources manually, with the six tables
listed in [`databricks/genie_space.md`](../databricks/genie_space.md), then paste the title,
description and general instructions from that file.

Add the trusted example query from that file under **Examples**. Without it, Genie answered
"which vendors are red" from a partial result in testing; with it, every count matched the
gold tables. Check Genie's numbers against the tables before trusting a new question.

## Scheduling as a job

`databricks.yml` defines the pipeline as a Databricks Asset Bundle job
(`ingest_bronze` > `map_validate` > `publish_gold`):

```bash
databricks bundle deploy
databricks bundle run vendor_pipeline
```

Or create the same three-task job in the Jobs UI, pointing each task at its notebook.

## Sending incidents to the agent

Free Edition restricts outbound internet, so the agent runs in GitHub Actions, not in
Databricks. Notebook 03 exports each run to `/Volumes/<catalog>/landing/vendor_files/_artifacts/<run_id>`
in the same layout the local pipeline writes.

The **Investigate a Databricks run** workflow (`.github/workflows/databricks-investigate.yml`)
downloads that run and the period's vendor files, then runs the same agent. It needs two
repository secrets: `DATABRICKS_HOST` (the workspace URL) and `DATABRICKS_TOKEN` (a personal
access token from Settings > Developer).

Without Databricks, the **Vendor pipeline** workflow runs the whole multi-vendor pipeline on
GitHub Actions and hands incidents to the agent directly.

## Limits worth knowing

- **Daily compute quota.** Free Edition caps daily usage. When it is reached, notebooks and
  SQL queries sit in "Queued" until the quota resets the next day.
- **Serverless has no DataFrame cache.** Notebook 03 writes intermediate results to
  `ops.latest_outcomes` instead of calling `.cache()`.
- **Volumes do not support seek-back writes.** Excel files are built in memory and written
  in one pass.
- Free Edition is for non-commercial use. Its terms allow Databricks to use the data for
  training, which is one more reason the vendor data here is synthetic.
