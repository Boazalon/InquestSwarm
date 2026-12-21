# MCP server and client

Status: written and tested offline at integration level (real stdio subprocess, no model, no network, no API key).
The agent workflow built on it is in `docs/workflow.md`. Live runs have since had a real model choose the tools, with Langfuse and Datadog on (`docs/requirements.md`).

```
python -m inquestswarm.mcp_tools.server --db data/inquest.db      # started by the client, speaks MCP on stdio
```

| Module | Role |
|---|---|
| `mcp_tools/server.py` | FastMCP server (official `mcp` SDK). 9 typed read-only tools, logging, fault hook |
| `mcp_tools/reconcile.py` | Deterministic reconciliation and observation rules; opens the DB read-only |
| `mcp_tools/evidence.py` | `Evidence` / `EvidenceRow` models and the stable evidence ID |
| `mcp_tools/client.py` | `McpToolbox` (starts the server, discovery, calls) and `RoleToolbox` (allowlist) |
| `mcp_tools/access.py` | Role allowlists |
| `policy.py` | The USD 50.00 materiality policy of the fictional company (synthetic business policy) |

## Case IDs

`INV-nnnn` is a predefined case stored in `investigation_cases`. `CUS-YYYYMM-<a>-<b>` (optionally `-verify`) is a
user-defined case: nothing is stored, and the brief is built from `reported_metrics` on each read.

## Tools

All tools (now 9) take only an ID (`case_id` like `INV-1001`, or `order_id`); there is no free-form SQL. All carry
`readOnlyHint`, a typed input schema and a typed output schema, and all return an `Evidence`.

| Tool | Domain | Observation (a fact about records) |
|---|---|---|
| `get_case` | case | `reported_figure`: both reported figures, their metric definitions (including the BI definition), the gap |
| `compute_bridge` | bridge | every differing record, attributed once; `gap_cents` and the unexplained `residual_cents` |
| `sales_record_review` | sales | `sales_refunded` / `sales_excluded` / `sales_counted` / `no_sales_record`: how the sales system treats each differing record; descriptive, never supports a cause by itself |
| `trace_order` | records | `order_record`: every row each system holds for one order; descriptive, attributes no amount |
| `ledger_recognition_shifts` | finance | `recognition_shift`: revenue recognized in a different month than ordered |
| `ledger_refund_treatment` | finance | `refund_not_netted`: a sales refund without a matching contra-revenue entry |
| `ledger_unbooked_orders` | finance | `not_in_ledger`: completed orders with no ledger revenue entry, with `is_test_order` and BI presence |
| `ledger_unlinked_entries` | finance | `unlinked_entry`: ledger entries linked to no order (the S6 journal entry) |
| `bi_duplicate_loads` | bi | `duplicate_rows`: orders loaded more than once by the ETL |

Tools report **observations**, not causes. Turning "recognized a month later" into `timing_cutoff` is the
investigator's inference, and the scorer checks it. Tool names, outputs and code know nothing about scenario IDs,
and the server does not import the ground truth (a test starts the server process and
asserts the generator and scorer modules are not loaded).

### Deterministic reconciliation

Each reported figure is rebuilt from source rows as `{record: counted cents}`; `diff = A − B` per record sums exactly
to the gap, so every amount in an evidence row is a signed contribution to the gap. A record is tested against
generic rules over source rows. `compute_bridge` attributes each record to the first matching rule in the fixed order
`duplicate_rows, not_in_ledger, refund_not_netted, recognition_shift`, so a record is never counted twice; records
matching nothing (and unlinked entries) form the unexplained residual. The individual detectors are independent
hypothesis tests and report every record matching their rule.

## Evidence

```
Evidence: evidence_id (EV-<sha256[:12]> of tool + args + rows), tool, source, tables, args, summary,
          amount_cents, row_count, truncated, gap_cents?, residual_cents?, rows[]
Row:      observation, record_id, order_id?, related_record_ids[], amount_cents?, values{}
```

The same question over the same data always gives the same ID. `record_id` is an order ID, or the record itself for
non-order records (for S6, `LED-…`). `related_record_ids` lists the ledger, refund and BI rows an observation rests on.
Rows are capped at 200 with `truncated` set. See `docs/dataset.md` for what the scorer requires of evidence.

## Client, discovery and allowlists

`McpToolbox.open(db_path, run_id=…)` starts the server as a subprocess, runs `list_tools` and caches the specs.
`toolbox.for_role(role)` returns a `RoleToolbox` that lists, adapts (`openai_tools()`) and calls only allowlisted tools.
A denied call raises `ToolAccessDenied` **before anything is sent**. Failures, timeouts and malformed results raise
`ToolCallFailed`. Discovery, every call (role, tool, args, evidence ID, duration), denials and failures are logged
with the run ID.

| Role | Tools |
|---|---|
| lead_investigator | `get_case`, `compute_bridge` |
| sales_analyst | `get_case`, `trace_order`, `sales_record_review` |
| finance_analyst | `get_case`, `trace_order`, `ledger_recognition_shifts`, `ledger_refund_treatment`, `ledger_unbooked_orders`, `ledger_unlinked_entries` |
| bi_analyst | `get_case`, `trace_order`, `bi_duplicate_loads` |
| evidence_reviewer | `get_case`, `trace_order`, `compute_bridge` |

`sales_record_review` is the sales analyst's own bounded investigation tool (one row per differing record, at most 200,
only a `case_id`). Its observations are facts about the sales side; none appears in the scorer's
`SUPPORTING_OBSERVATIONS`, so the sales analyst can establish what sales does with the records and refer the cause
question to the ledger, but cannot back a cause claim with sales evidence alone (a test checks this).

S1–S3 need only `finance_analyst` and `evidence_reviewer`: the ledger tools find the cause, `get_case` gives the BI
definition that explains S3 (`internal QA test orders`), and the reviewer's `compute_bridge` independently confirms
the totals.

## Controlled tool failure

`INQUEST_FAULT=<tool>[:error]` (passed to the server by `McpToolbox.open(..., fault=…)`) makes that one tool fail on
every call with `controlled fault injected into <tool>`. The server logs `outcome=fault_injected` at ERROR level with
the run ID; the client raises `ToolCallFailed`. Other tools keep working, so a run can degrade instead of dying.
An unknown tool name or mode aborts server startup, so a typo cannot silently void a fault test. This failure is
the intended trigger of the Datadog tool-failure monitor (R12); it is distinct from budget exhaustion (R10).

## Safety properties

- The database is opened with `mode=ro` and `PRAGMA query_only`; a test checks the file hash is unchanged after calls.
- The server subprocess gets an explicit minimal environment (`INQUEST_RUN_ID`, `INQUEST_FAULT`) plus the MCP SDK's
  safe defaults (`HOME`, `LOGNAME`, `PATH`, `SHELL`, `USER`); API keys are not passed on.
- stdout is the protocol channel; server logs go to stderr.

## Verification

| Claim | Level | Result |
|---|---|---|
| Discovery, allowlists, denial before sending, bad arguments, timeout | integration (real stdio) | 27 tests in `tests/test_mcp_integration.py` pass |
| Tool evidence alone lets a test-only solver pass the scorer on all six scenarios; S1–S3 with finance analyst and reviewer only | integration + acceptance (offline) | pass |
| Evidence that only names an order, or shows another kind of fact, is rejected | integration | pass |
| Bridge equals the planted truth for 3 seeds; ordinary months reconcile; single attribution | unit | 8 tests in `tests/test_reconcile.py` pass |
| Fault injection (persistent, targeted, logged, typo-safe) | integration | pass |
| Agents select tools and arguments through MCP | end-to-end, controlled model responses | `docs/workflow.md`; a real model has not been run |
