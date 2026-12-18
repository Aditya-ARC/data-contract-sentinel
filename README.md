# data-contract-sentinel

A contract-first data pipeline guard for data that arrives from many vendors in many formats.
A written data contract defines what correct data looks like. Deterministic validation
enforces it before anything reaches the warehouse, one vendor at a time. When a rule fails,
bad rows are quarantined, the vendor is scored, and an AI agent investigates, writes an
incident report, and opens a GitHub pull request with a tested fix.

**The contract enforces. The agent investigates and proposes. A human decides.**

![Vendor contract health dashboard on Databricks: 1,000 vendors processed, 30 blocked, 56 partially loaded, 12 rules failing, one rule failing at 50 vendors](docs/images/01-dashboard-overview.png)

## The problem

A health insurer pays agent commissions through hundreds of distribution vendors. Every month
each vendor sends a commission statement, and each one sends it differently: CSV with US
dates, semicolon files with numeric product codes, nested JSON from an API, Excel with a
title block above the header.

One bad file can pay the wrong agent, miss a chargeback or skew state reporting. Stopping the
whole pipeline because one vendor is broken delays everyone else. So the pipeline has to:

1. turn every vendor's layout into **one canonical shape**,
2. check it against **one contract**,
3. **isolate** each vendor, so one bad file never blocks the other 999,
4. tell a **vendor problem** apart from **our problem** (a rule failing at 50 vendors at once is a contract change, not 50 bad vendors),
5. get each incident to the right person with the evidence and, where possible, a fix.

## Results on 1,000 vendors

One synthetic month: 1,000 registered vendors across 6 file layouts, plus one vendor nobody
registered. 92 vendors have problems injected on purpose, with a ground-truth file to score
against.

| | |
|---|---|
| Files processed | 1,001 (CSV, nested JSON, Excel) |
| Rows received | 72,767 from registered vendors |
| Vendors fully loaded | 915 |
| Vendors partially loaded | 56 (bad rows quarantined, good rows loaded) |
| Vendors blocked | 29 (too many bad rows, or a renamed column) |
| Unregistered vendor | 1, with an onboarding mapping drafted automatically |
| Rows loaded / quarantined | 71,632 / 1,135 |
| False positives against the ground truth | 0 |
| Runtime | about a minute on a laptop; one parallel Spark job on Databricks |

The same code produces the same numbers locally and on Databricks.

![Vendor health by file layout, and the vendors needing attention sorted by quarantined rows](docs/images/02-dashboard-vendors.png)

The correlation step found that `product_line.allowed_values` fails at **50 vendors across
all 6 layouts**. That is not 50 vendor problems: a new product line (VISION) started
appearing, so the contract needs a decision. The agent files it as **one** grouped incident
instead of 50, investigates the 24 most important single-vendor incidents (blocked vendors
first), and drafts the onboarding mapping for the unregistered vendor.

Business users can ask questions in plain English through a Databricks Genie space built on
the gold tables. Every number below was checked against the tables:

![Genie answering "Which vendors are red, and who owns them?": 30 vendors, all long-tail, with the breakdown by owner](docs/images/03-genie-question.png)

### One vendor, before and after

Vendor V0788 uses the hardest layout: semicolons, numeric product codes, lowercase states,
`20261130`-style dates and one-letter transaction codes. This is its file exactly as received,
read straight from the landing volume:

![V0788's raw file: product codes 1 to 4, lowercase states, dates like 20261130, transaction codes R and N](docs/images/04-before-raw-file.png)

The same eight policies after mapping and validation, in silver: product names, upper-case
states, real dates, readable transaction types and typed decimals:

![The same eight V0788 policies in silver.statement_lines: MA, MEDSUPP, PDP, DENTAL; KS and NY; 2025-04-27; renewal and new](docs/images/05-after-silver-rows.png)

Three of V0788's lines were not loaded. Each pays an agent who is not on the appointed roster,
including a $157.33 chargeback. They sit in quarantine with the rule they broke and the raw
record, waiting for review, while the vendor's other lines loaded normally:

![Three quarantined V0788 rows, each failing agent_is_appointed, with the NPN, policy and amount from the raw record](docs/images/06-quarantine-row.png)

## How it works

```mermaid
flowchart LR
    F[Vendor files<br/>CSV, JSON, Excel] --> R[Reader per template]
    R --> M[Map to canonical shape<br/>rename + convert<br/>detect drift]
    M --> V{Validate against<br/>one contract}
    V -->|clean rows| S[(silver)]
    V -->|bad rows + rules| Q[(quarantine)]
    V -->|over threshold or drift| B[block this vendor only]
    V --> C[Scorecard + cross-vendor correlation]
    C -->|incidents| A[Investigation agent]
    A --> PR[PR: mapping or contract fix,<br/>proven on the vendor's file]
    A --> I[Issue: source defect,<br/>vendor follow-up]
    PR --> H[Human review]
```

- **One canonical contract** (`contracts/commission_statement.yaml`): 16 fields and 7
  cross-field checks, grouped by data quality dimension: completeness, validity,
  consistency, uniqueness, referential integrity (agent must be appointed), reconciliation
  (lines must add up to the statement total) and volume. Why each field and rule exists:
  [docs/contract-design.md](docs/contract-design.md).
- **Six templates** (`vendors/templates/`) describe the file layouts: reader settings, column
  names, and conversions (date formats, cents to dollars, percent to fraction, product codes).
- **A registry** (`vendors/registry.csv`) maps each vendor to a template, tier, owner and
  threshold (5% for high-volume vendors, 10% for the long tail). A vendor that deviates from
  its template gets a small override file in `vendors/overrides/`.
- **Per-vendor isolation**: each file is validated, routed and scored on its own.
- **Cross-vendor correlation** labels every failing rule `isolated`, `clustered`,
  `template_wide` or `widespread`.
- **Drift caught from both sides**: when a vendor changes its layout, the file-arrival drift
  check flags it and blocks only that vendor. When we change the contract, a template or an
  override, `contractsentinel check-vendors` runs in CI and fails the pull request if any of the
  1,000 vendors could no longer supply a required field or would send a value the contract
  rejects, listing the vendors affected.
- **Deterministic onboarding**: for an unknown vendor, the pipeline matches its columns to the
  contract by name similarity and by how well the values fit, guesses conversions, picks the
  closest template and drafts the registry row for review.

## Quickstart

```bash
pip install -e ".[dev]"
pytest                                          # 356 tests

# Multi-vendor: generate a month of vendor files, then run the pipeline
contractsentinel generate-vendors --vendors 1000 --landing data/landing
contractsentinel run-vendors --landing data/landing --artifacts runs/vendors   # exit 1 = incidents
contractsentinel investigate --runs runs/vendors --dry-run --no-llm            # what the agent would file

# Check every vendor's mapping against the contract, no data needed (runs in CI)
contractsentinel check-vendors

# Draft a mapping for a new vendor from a sample file
contractsentinel onboard data/landing/2026-11/V1001.csv --vendor-id V1001
```

Each vendor run writes `runs/vendors/<vendor>_<period>/summary.json` and `violations.json`, plus
`runs/vendors/_run/` with the run log, run history, vendor scorecard, correlation and a
Markdown summary.

## On Databricks

The same Python functions run on Databricks: Auto Loader ingests the files into bronze, each
vendor file is mapped and validated as its own Spark task (`applyInPandas`), clean rows are
merged into silver, and gold tables feed an AI/BI dashboard and a Genie space. Everything runs
on the free Databricks Free Edition. Setup, tables and limits:
[docs/databricks.md](docs/databricks.md).

```
landing volume -> bronze.vendor_files -> bronze.raw_records -> silver.statement_lines
                                                            -> quarantine.statement_lines
                                                            -> ops.vendor_runs / rule_violations / rule_correlation
                                                            -> gold.commission_monthly / vendor_scorecard / rule_failures
```

The pipeline runs as one Databricks job, ingest then validate then publish, in about 7.5
minutes for 1,000 vendors on serverless compute. Rerunning it is safe: silver is merged on the
business key and the scorecard counts each vendor's latest run per period.

![The vendor-contract-pipeline job run: ingest_bronze, map_validate and publish_gold all succeeded, 7m 31s](docs/images/08-job-run.png)

Unity Catalog records the lineage of every table automatically, from the landing volume to gold:

![Lineage, part 1: the landing volume feeds bronze.vendor_files, which feeds bronze.raw_records](docs/images/07a-lineage-bronze.png)

![Lineage, part 2: ops.latest_outcomes feeds silver.statement_lines, which feeds gold.commission_monthly and its consumers](docs/images/07b-lineage-silver-gold.png)

## Investigation agent

When a run has incidents, `contractsentinel investigate` hands each one to the agent. It reads
the evidence with read-only tools (run artifacts, the vendor's config, its history, a masked
preview of its file, how many other vendors fail the same rule, the code and git history),
classifies the root cause and files the result:

- **Pull request**, when it proposes an exact fix, the fix passes validation, the full test
  suite passes on a throwaway branch, and, for vendor incidents, re-running the vendor's own
  file through the pipeline shows the errors are gone.
- **Issue**, in every other case: source defects to raise with the vendor, no fix, failing
  tests, or no model configured.

Root causes: `source_defect`, `code_regression`, `contract_out_of_date`, `schema_drift`,
`vendor_schema_drift`, `vendor_mapping_out_of_date`, `new_vendor`. For a vendor, the agent may
only edit that vendor's override file; it never edits templates or the registry, and it never
merges. Sensitive columns are masked before any sample reaches the model.

**Live runs.** On the 1,000-vendor month, with a cap of three vendor investigations per run,
the agent opened six pull requests, each proven before it was opened by re-running the
affected vendors' own files with the fix:

| PR | Incident | Root cause | Fix |
|---|---|---|---|
| [#5](https://github.com/Aditya-ARC/data-contract-sentinel/pull/5), [#6](https://github.com/Aditya-ARC/data-contract-sentinel/pull/6), [#7](https://github.com/Aditya-ARC/data-contract-sentinel/pull/7) | three vendors renamed `Agent NPN` to `Producer NPN` | `vendor_schema_drift` | a two-line override per vendor |
| [#9](https://github.com/Aditya-ARC/data-contract-sentinel/pull/9), [#10](https://github.com/Aditya-ARC/data-contract-sentinel/pull/10) | two Excel vendors switched to month-first dates | `vendor_mapping_out_of_date` | a date-format override per vendor |
| [#8](https://github.com/Aditya-ARC/data-contract-sentinel/pull/8) | `VISION` product line rejected at 50 vendors | `contract_out_of_date` | one line in the contract, verified on 10 vendors |

Vendors that sent bad values ([#2](https://github.com/Aditya-ARC/data-contract-sentinel/issues/2),
[#3](https://github.com/Aditya-ARC/data-contract-sentinel/issues/3)) got issues to raise with the
vendor, and the unregistered vendor got an issue with a drafted onboarding mapping
([#4](https://github.com/Aditya-ARC/data-contract-sentinel/issues/4)). Open incidents are not
filed twice, and each investigation cost about a cent or less.

![Pull request #5: the agent's incident report for V0078, blocked by column drift (Agent NPN renamed to Producer NPN)](docs/images/09a-agent-pr.png)

![The agent's analysis: root cause vendor_schema_drift with evidence, the proposed override, and the fix status showing the vendor's file now passes](docs/images/09b-agent-analysis.png)

The agent talks to a provider-neutral interface (`contractsentinel/llm/`). OpenAI is the
default; set `OPENAI_API_KEY` and optionally `OPENAI_MODEL` (default `gpt-6-luna`). Without a
key, the agent still files a deterministic report.

## GitHub Actions

| Workflow | When | What it does |
|---|---|---|
| `ci.yml` | push to `main`, pull requests | tests on Python 3.11 and 3.13, and the vendor config check against the contract |
| `vendor-pipeline.yml` | manual | generates vendor files, runs the multi-vendor pipeline, hands incidents to the agent |
| `databricks-investigate.yml` | manual | downloads a Databricks run's artifacts and runs the same agent |
| `pipeline.yml` | manual, or CSVs pushed to `landing/` | the single-contract orders pipeline and its agent job |
| `eval.yml` | manual | scores the agent on scenarios with known answers |

One-time repository setup: Settings > Actions > General > Workflow permissions, enable
**Allow GitHub Actions to create and approve pull requests**, and add the secret
`OPENAI_API_KEY`. The Databricks workflow also needs `DATABRICKS_HOST` and `DATABRICKS_TOKEN`.
Fix commits from the agent are attributed through `COMMIT_AUTHOR_NAME` and
`COMMIT_AUTHOR_EMAIL` in the workflows.

## Model evaluation

`contractsentinel eval` runs the agent on scenarios whose true answer is known and scores it
with code, not with another model: right root cause, right suspect commit, and for fixes,
whether the tests pass and the broken data passes the contract afterwards.

On the four single-contract scenarios, `gpt-6-luna` passed 30 of 32 trials in the latest run
(about $0.004 per incident) with the right root cause in all 32; `gpt-6.1-sol` passed about
the same share at roughly 14 times the cost. The evals exposed a real gap (fixes that repaired
the batch but broke a test pinning the old value), and adding a code-search tool fixed it.
Five vendor scenarios (source defect, renamed column, changed date format, new product line,
mapping regression) run on an 80-vendor world. Method and limits: [docs/eval.md](docs/eval.md).

```bash
contractsentinel eval --models gpt-6-luna --trials 3
```

## The original single-contract pipeline

The project started with one contract for one feed (`contracts/orders.yaml`), and that path
is unchanged:

```bash
contractsentinel run samples/orders_2026-10-01.csv    # clean: exit code 0
contractsentinel run samples/orders_2026-10-02.csv    # 7 bad rows of 40: exit code 1
contractsentinel summarize
```

![From a bad file to a reviewed fix: contract check, quarantine or block, agent, pull request, human decision](docs/flow.png)

Contract keys per field: `type` (`string`, `integer`, `decimal`, `date`), `nullable`,
`unique`, `pattern`, `allowed`, `format`, `scale`, `min`, `max`, `sensitive`. Contract-level
`checks` add the cross-field rules used by the commission contract (`unique_together`,
`sign_by_category`, `product_within_tolerance`, `date_order`, `sum_matches`, `in_reference`).

Failure policy: `quarantine` loads valid rows and quarantines invalid ones, blocking the batch
when the share of invalid rows passes `max_violation_rate`; `block_batch` blocks on any
violation. A missing required column or an empty file always blocks. Batches are idempotent.

Exit codes: `0` passed, `1` contract violated (the agent's trigger), `2` the tool failed.
Warehouses: DuckDB (default) and Snowflake (`--warehouse snowflake`, settings in
`.env.example`), behind a small adapter interface.

## Layout

```
contracts/
  commission_statement.yaml    canonical contract for vendor commission statements
  reference/agent_roster.csv   appointed agents (referential integrity)
  orders.yaml                  the original single-feed contract
vendors/
  templates/                   six file layouts and their conversions
  registry.csv                 1,000 vendors: template, tier, owner, threshold
  overrides/                   per-vendor exceptions (the only vendor files the agent may edit)
databricks/
  notebooks/                   00_setup ... 04_publish_gold
  dashboards/                  AI/BI dashboard definition
  genie_space.md               Genie title, tables, instructions, trusted SQL
databricks.yml                 the pipeline as a Databricks job
src/contractsentinel/
  contract.py, validator.py    contract loading, field rules and cross-field checks
  vendors/                     readers, templates, registry, mapping, config_check,
                               generator, pipeline, onboarding, spark_jobs
  agent/                       tools, loop, schema, fixes, report, GitHub client, orchestration
  llm/                         provider-neutral interface and OpenAI client
  evals.py                     scenarios with known answers and deterministic scoring
  pipeline.py, adapters/       single-contract pipeline, DuckDB and Snowflake
docs/                          contract design, Databricks guide, workflow, eval results
tests/
```

## Known limits

- The vendor data is synthetic, generated to look like real commission statements. Real vendor files are confidential.
- The Databricks dashboard file holds the datasets and headline tiles; the three charts were added and published in the dashboard editor.
- Genie answers depend on its instructions and trusted queries. Check new questions against the gold tables before relying on them.
- Uniqueness is checked within a vendor file, not against rows already in the warehouse.
- The Snowflake adapter is tested against a fake connection, not a live account.
- Columns marked `sensitive` are masked before the agent sees them. Other columns are not, so every sensitive field must be marked.
