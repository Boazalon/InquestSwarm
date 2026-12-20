# Requirements-to-Evidence Checklist

Source: the official Assignment 3 PDF (Exercise 2). The PDF is not stored in this repository.

| Part of the PDF | Page |
|---|---|
| M1 | 5 |
| M2–M4 | 6 |
| M5–M6 | 7 |
| Video checklist | 8 |
| Submission | 11 |

The pages above are as given by the student. The mapping of each requirement R1–R13 to its milestone (M1–M6)
is **not yet recorded** and must be filled in from the PDF. Do not guess it. R14 is on p. 8 and R15 on p. 11.

Status values: `open`, `in progress`, `written`, `tested`, `verified`, `demonstrated`.

## Mandatory

| # | Requirement | Acceptance condition | Status | Evidence |
|---|---|---|---|---|
| R1 | At least five meaningful agents | 5 agents, each with distinct instructions, decisions and a distinct tool domain | open | — |
| R2 | Agent-specific decisions and instructions | Per-agent prompt and allowed-tool list. Agent outputs differ by role | open | — |
| R3 | Discovery-based delegation | A handoff target is resolved from the registry **in response to a finding's referral**, visible in the trace | open | — |
| R4 | Two independent concurrent tasks with timing evidence | ≥2 tasks with overlapping start/end intervals. Wall time < sum of durations | open | — |
| R5 | Feedback causes another agent to revise | Reviewer `revise` → same specialist produces v2. A controlled flaw is labelled if used | open | — |
| R6 | Real MCP server and client, discovery and tool selection | `list_tools` result and model-selected tool call recorded in the logs | open | — |
| R7 | Objective task success checks | Deterministic scorer: outcome, causes, explained amount and unexplained residual, valid evidence references, no unsupported claims. Correct abstention accepted. Six scenarios S1–S6 with ground truth kept outside agent reach | tested (offline; scorer and dataset only, no agent run yet) | `docs/dataset.md`, `eval/expected.json`, `tests/test_dataset.py`, `tests/test_scorer.py` |
| R8 | Langfuse tracing | Trace per run with the same `run_id` as the CLI and logs | open | — |
| R9 | Shared model-call allowance including retries | Every attempt reserves budget. Concurrency-safe. Verified in both frameworks | tested (offline, mocked) | `docs/evidence/framework-budget-feasibility.md` |
| R10 | Controlled low-budget test | Run stops with `BudgetExhausted` and a clear report | open | — |
| R11 | Controlled tool-failure test | `INQUEST_FAULT` makes a tool fail. The run degrades gracefully and the failure is logged. This failure is the trigger for the Datadog monitor (R12) | open | — |
| R12 | Datadog logs, metrics, dashboard and triggered monitor | Logs and metrics received, a dashboard exists, and the **tool-failure monitor is triggered by the controlled tool failure (R11)**, not merely by budget exhaustion (R10). The monitor must be shown in the triggered state because of that failure metric. No `run_id` metric tags | open | — |
| R13 | Equivalent two-agent workflow in LangGraph and CrewAI, 3 identical inputs | Same model, tools and budget. A discovery-based handoff in both. Comparison table | open (feasibility only) | Budget routing and finding-driven handoff spike: `docs/evidence/framework-budget-feasibility.md` |
| R14 | Video per checklist (PDF p. 8) | Recording covers every checklist item | open | — |
| R15 | Submission package (PDF p. 11) | ZIP per p. 11 contains no secrets | open | — |

## Pre-conditions and risks to verify early

| Item | Owner | Status |
|---|---|---|
| Datadog access through the GitHub Student Developer Pack (eligibility, activation, site/region) | Student | open |
| Langfuse Cloud free account | Student | open |
| OpenRouter model reachability | — | historical live evidence: `docs/evidence/openrouter-smoke-test.md` |

## Interpretations (approved 2026-12-20)

- "Discovery-based delegation" means a runtime registry lookup triggered by an actual investigation finding.
- "Shared allowance including retries" means every HTTP attempt to the model provider counts, including framework-internal calls.

## Proposed interpretations (pending student approval)

Introduced with the dataset and scorer. They are implemented, so changing one means changing code and tests.

1. **Outcome versus cause.** `architecture.md` §7 lists `no_discrepancy` and `insufficient_evidence` in the cause enum.
   The scorer splits this into an `Outcome` (`explained`, `no_discrepancy`, `insufficient_evidence`) and a `Cause`
   (the five real causes). Same values, but an abstention is a verdict with an empty cause list, not a cause.
2. **"Valid supporting evidence".** A claim is supported when the cited evidence IDs exist in the run's registry and
   together cover every order that makes up the claimed amount. This requires `Evidence.order_ids` (see `docs/dataset.md`).
3. **"Explained amount".** Amounts are exact integer cents with tolerance 0; the gap is `A − B` and causes are signed.
4. **Materiality.** A gap of at most 5,000 cents (USD 50.00) is "no material discrepancy".
5. **S1–S3 as the comparison cases.** They are explained, ledger-visible scenarios, and S3 needs a hand-off to the BI side.
