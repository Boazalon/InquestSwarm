# Synthetic dataset and evaluation foundation

Status: written and tested offline (no model calls, no API keys, no network).

## Organization

Fictional "Fjordline Outdoors", January–November 2025, three systems in one SQLite file
(`data/inquest.db`, git-ignored, regenerated on demand):

| System | Tables | Published metric (`reported_metrics`) |
|---|---|---|
| Sales | `sales_orders`, `sales_refunds` | `net_sales`: completed non-test orders by order date, less refunds by refund date |
| Finance | `ledger_entries` | `recognized_net_revenue`: revenue by ship date, netted refunds, manual journals |
| BI | `etl_loads`, `bi_fact_orders` | `net_revenue`: net order value by order date from the ETL fact table |

`investigation_cases` holds the six case briefs: two metric IDs and a neutral question. The brief
contains no amounts and no hint of the cause.

```
python -m inquestswarm.synthetic.generate --db data/inquest.db --expected eval/expected.json [--seed N] [--force]
```

## Reproducibility and arithmetic

- `random.Random(seed)` (default 2025) drives only the ordinary noise orders (about 25 per month, 8% cancelled,
  10% refunded). Planted records are written out explicitly in `synthetic/scenarios.py`.
- Money is **integer cents** in Python and in SQLite (`typeof(...) = 'integer'` is tested). There is no float.
- Record IDs are stable for a given seed: `ORD-YYYYMM-nnnn`, `RFD-…`, `LED-…`, `FCT-…`, `LOAD-YYYYMM[-RETRY]`.
- Ordinary orders never cross a month boundary, so any gap in a scenario month comes from planted records only.
  Each scenario owns one month (odd months; February and June absorb the timing carry-over).

## Scenarios

Gap convention: `gap = reported(A) − reported(B)`; cause amounts are signed in the same direction.

| ID | Month | A vs B | Planted truth | Expected outcome |
|---|---|---|---|---|
| S1 | 2025-01 | Sales vs Finance | 4 orders taken Jan 28–31, shipped in Feb: `timing_cutoff` +296,650 | explained |
| S2 | 2025-03 | Sales vs Finance | 3 refunds booked as expense, not netted: `refund_netting` −239,800 | explained |
| S3 | 2025-05 | Finance vs BI | BI definition v2 counts 4 internal QA orders: `scope_filter` −117,300 | explained |
| S4 | 2025-07 | Finance vs BI | `timing_cutoff` +232,450 (June orders shipped in July) and `duplicate_load` −172,475 (ETL retry); net gap +59,975 | explained |
| S5 | 2025-09 | Sales vs Finance | none, gap 0 | no_discrepancy |
| S6 | 2025-11 | Finance vs Sales | manual journal JE-1107, no order link: gap +214,075, unexplained | insufficient_evidence |

S1–S3 are the shared Finance Analyst + Evidence Reviewer comparison cases: every cause is visible in the ledger,
and S3 forces a hand-off because its cause is in the BI definition. S4's two causes have opposite signs, so the
net gap is smaller than either cause. This punishes answers that explain the gap by guessing one total.

## Ground truth is separate

- `eval/expected.json` is written by the generator, committed, and read **only by the scorer**. A test fails if it is stale.
- The database has no cause names, scenario IDs or tags (tested by scanning every column name and text value).
- A test fails if any module outside `synthetic/` and `evaluation/` mentions `expected.json` or imports those packages.
  Future agent and MCP code therefore cannot reach the answers by accident.
- The generator's expected gaps are computed analytically from the planted records. Tests recompute every published
  figure with independent SQL and compare, for the default seed and a second seed.

## Scorer (`inquestswarm.evaluation.scorer`)

`score(answer, expected_case, evidence_registry) -> ScoreResult`. Pure and deterministic. An answer passes only when
all five checks pass:

| Check | Meaning |
|---|---|
| `outcome` | verdict is `explained`, `no_discrepancy` or `insufficient_evidence` as expected |
| `causes` | claimed cause set equals the expected set |
| `amounts` | gap, each cause amount and the unexplained residual match (tolerance 0 cents); `sum(causes) + unexplained == gap` |
| `evidence_refs` | every cited evidence ID exists in the run's registry; every claim (or abstention) cites some |
| `no_unsupported_claims` | no invented cause, no cause claimed twice, cited evidence covers every order behind the claimed amount |

Correct abstention passes: the expected residual is part of the ground truth, so the scorer never demands that a
gap be fully explained. Malformed answers (bad JSON, wrong types, `bool` or `float` as cents, unknown cause, extra
fields) return a failed `ScoreResult` instead of raising.

### Contract for the later Evidence model

The scorer takes `evidence_id -> order IDs the evidence rows relate to`. The Evidence record planned in
`architecture.md` §8 must therefore also carry `order_ids`, filled by the tools from the rows they return.
Ledger, refund and BI rows all carry an `order_id`, so every cause except the S6 journal entry maps to orders.

## What was and was not verified

| Claim | Level | Result |
|---|---|---|
| Dataset reproducible, gaps match independent SQL, no leakage | unit + integration, offline | 22 tests pass |
| Scorer catches wrong outcome, cause, amount, sign, double counting, invented causes, bad evidence, malformed output | unit, offline | 43 tests pass |
| Tests detect real faults | manual mutation check (5 injected faults, 5 caught) | not kept as a test |
| Agents solve the scenarios | not run | pending: no agents exist yet |
