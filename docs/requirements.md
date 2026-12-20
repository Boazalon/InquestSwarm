# Requirements-to-Evidence Checklist

Source: the official Assignment 3 PDF. Exercise 2 is on pp. 5–8, the video checklist is in the PDF,
and the submission rules are on p. 11. The PDF is not stored in this repository.
Exact page references for individual items are still **TBD** and must be checked against the PDF.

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
| R7 | Objective task success checks | Deterministic scorer: cause set, amount tolerance and evidence-ID validity. `no_discrepancy` and `insufficient_evidence` checked separately | open | — |
| R8 | Langfuse tracing | Trace per run with the same `run_id` as the CLI and logs | open | — |
| R9 | Shared model-call allowance including retries | Every attempt reserves budget. Concurrency-safe. Verified in both frameworks | tested (offline, mocked) | `docs/evidence/framework-budget-feasibility.md` |
| R10 | Controlled low-budget test | Run stops with `BudgetExhausted` and a clear report | open | — |
| R11 | Controlled tool-failure test | `INQUEST_FAULT` makes a tool fail. The run degrades gracefully and the failure is logged | open | — |
| R12 | Datadog logs, metrics, dashboard and triggered monitor | Logs and metrics received, a dashboard exists, a monitor is triggered by R10 or R11. No `run_id` metric tags | open | — |
| R13 | Equivalent two-agent workflow in LangGraph and CrewAI, 3 identical inputs | Same model, tools and budget. A discovery-based handoff in both. Comparison table | open (feasibility only) | Budget routing and finding-driven handoff spike: `docs/evidence/framework-budget-feasibility.md` |
| R14 | Video per checklist | Recording covers every checklist item | open | — |
| R15 | Submission package | ZIP per p. 11 contains no secrets | open | — |

## Pre-conditions and risks to verify early

| Item | Owner | Status |
|---|---|---|
| Datadog access through the GitHub Student Developer Pack (eligibility, activation, site/region) | Student | open |
| Langfuse Cloud free account | Student | open |
| OpenRouter model reachability | — | historical live evidence: `docs/evidence/openrouter-smoke-test.md` |

## Interpretations (approved 2026-12-20)

- "Discovery-based delegation" means a runtime registry lookup triggered by an actual investigation finding.
- "Shared allowance including retries" means every HTTP attempt to the model provider counts, including framework-internal calls.
