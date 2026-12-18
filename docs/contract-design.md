# Contract design: commission statements from many vendors

This note explains why the commission contract (`contracts/commission_statement.yaml`)
looks the way it does: which fields it keeps, which rules it enforces, and how one
contract serves a thousand vendors that all send different files.

## The problem

A health insurer pays commissions to agents through hundreds of distribution vendors
(field marketing organizations, agencies, call centers). Every month each vendor sends a
commission statement: which agent sold which policy, the premium, the rate and the amount
owed. Each vendor sends it its own way: CSV with US dates, semicolon files with numeric
codes, nested JSON from an API, Excel with a title block above the header.

If one vendor's file is wrong, the wrong agent gets paid, a chargeback is missed, or
state-level reporting is off. If the pipeline stops for everyone because one vendor is
broken, nobody gets paid on time. The design has to catch bad data **per vendor** without
holding up the other 999.

## One canonical contract, many vendor layouts

```
vendor file (any layout) --reader--> raw rows --template mapping--> canonical rows --contract--> load / quarantine / block
```

- **The contract is internal.** It is our definition of what we accept into
  `commissions.statement_lines`. Vendors never see or sign it, so there is nothing to
  negotiate. If a vendor has no formal spec, we learn a baseline from its history, run the
  rules in monitor-only mode first, then enforce what matters.
- **Templates absorb the differences.** Six templates describe the six file layouts
  (`vendors/templates/`): the reader settings, the column names, and conversions such as
  date formats, cents to dollars, percent to fraction, product codes to names. Most vendors
  reuse a template unchanged.
- **Overrides cover the exceptions.** A vendor that deviates from its template gets a small
  file in `vendors/overrides/<vendor_id>.yaml`. That file is the only thing the
  investigation agent is allowed to change for a vendor, and only through a reviewed PR.
- **The registry says who uses what.** `vendors/registry.csv` maps each vendor to a template,
  a tier, an owner and a violation threshold.

The vendor data in this repository is synthetic. Real vendor files are confidential, so the
generator (`contractsentinel generate-vendors`) produces 1,000 vendors across the six layouts,
with known problems injected and a ground-truth file to score against.

## Why these fields

The field list is the minimum needed to pay agents correctly, report on the business, trace
every line back to its source, and protect sensitive data.

| Group | Fields | Why they are required |
|---|---|---|
| Traceability | `vendor_id`, `statement_id`, `statement_period_end`, `carrier_id` | Every loaded line must point back to one vendor, one statement and one period, so a dispute or an audit can be answered from the table alone. |
| Who gets paid | `agent_npn`, `agent_tax_id` | The National Producer Number identifies the agent nationally. The tax ID is optional and marked `sensitive`, so it is masked before any sample reaches the agent or a report. |
| What was sold | `policy_id`, `product_line`, `state`, `effective_date` | Needed for product and state reporting, and for the rules that tie a commission to a real, effective policy. |
| The money | `commission_type`, `premium_amount`, `commission_rate`, `commission_amount`, `statement_total`, `payment_date` | Enough to recompute the commission, reconcile the statement and tell new business, renewals and chargebacks apart. |

Amounts are decimals with a fixed scale, so values are never rounded silently. Rates are
fractions (0.0500), and templates convert vendors that send percentages.

## Why these rules

Rules are grouped by data quality dimension, and each one exists because of what breaks
downstream when it fails.

| Dimension | Rules | What breaks if it fails |
|---|---|---|
| Completeness | not-null on every required field | A line with no agent or no policy cannot be paid or traced. |
| Validity | patterns (NPN, policy ID, statement ID), allowed values (product line, state, commission type), dates, decimal scale, `min`/`max` on premium and rate | Unknown product codes and malformed IDs land in reports as their own category or fail joins. |
| Consistency | `chargeback_sign`, `commission_matches_rate`, `effective_before_period_end`, `paid_after_period_end` | A positive chargeback pays twice. A commission that does not match premium x rate is either a vendor error or an overpayment. |
| Uniqueness | `line_is_unique` (statement, policy, commission type) | Duplicate lines pay the same commission twice. |
| Referential integrity | `agent_is_appointed` (NPN must be on the appointed agent roster) | Paying an agent who is not appointed is a compliance problem, not just a data problem. |
| Reconciliation | `statement_reconciles` (lines add up to the vendor's stated total, within 5 cents) | The statement is incomplete or the vendor's total is wrong; finance cannot close the month. |
| Volume | volume anomaly warning (below half or above twice a vendor's usual rows) | A vendor that suddenly sends half its usual lines has probably sent a partial file. |
| Schema | missing source column (error), unexpected source column (warning) | A renamed column means the mapping is out of date, so the batch is held rather than loaded with a field missing. |

## Per-vendor isolation

- Each vendor file is validated on its own. Clean rows load, bad rows go to quarantine
  with the rules they broke, and a vendor whose violation rate passes its threshold is
  blocked for that period. Other vendors are not affected.
- Thresholds are per vendor: 5% for high-volume vendors, 10% for the long tail.
- A **scorecard** tracks each vendor's health (green, amber, red), pass rate, quarantined
  rows and drift events, which also gives the vendor management team something concrete
  to take to the vendor.

## Cross-vendor correlation

A rule that fails at one vendor is that vendor's problem. A rule that fails at many vendors
across different layouts is almost always **our** problem: a contract that is out of date,
or an upstream change. After each run the pipeline classifies every failing rule:

| Signal | Meaning | Typical action |
|---|---|---|
| `isolated` | one vendor | vendor issue or that vendor's mapping |
| `clustered` | a few vendors | check what they share |
| `template_wide` | most vendors on one layout | fix the template |
| `widespread` | many vendors across layouts | review the contract (one grouped incident, not 50) |

In the sample run, `product_line.allowed_values` fails at 50 vendors across all six layouts
because a new product line (VISION) started appearing. That is one contract decision, and the
agent files it as one grouped incident.

## Changing the contract

The contract is a single versioned YAML file in Git. Changes go through a pull request with
tests, and the version number moves with the change. The agent may propose contract changes,
but only a person merges them.

Drift can come from either side. When a vendor changes its file layout, the drift check
catches it as the file arrives and blocks only that vendor. When we change the contract, a
template or an override, the vendor config check (`contractsentinel check-vendors`, run in CI
on every pull request) catches it before it merges. It needs no data: for each of the 1,000
vendors, with its overrides applied, it checks that

- every mapped field still exists in the contract,
- every required field has a source column or a constant,
- constants and value-map targets are values the contract accepts,

and that no override file belongs to a vendor missing from the registry. A failure lists the
problem and the vendors it affects. For example, removing `DENTAL` from `product_line` flags
the 139 vendors whose coded template maps product code `4` to `DENTAL`, and adding a required
field flags every vendor that has no column for it. Without this check, each of those vendors
would only find out when its next file was blocked.

## Why the agent does not validate

Validation is deterministic code: the same file always gets the same decision, and every
decision can be explained rule by rule. The agent only works after a failure: it reads the
evidence, finds the likely cause, drafts a mapping or contract change, proves the change
fixes the vendor's file, and opens a PR for a person to review.
