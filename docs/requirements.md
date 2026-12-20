# Requirements-to-Evidence Checklist

Source: the official Assignment 3 PDF (Exercise 2). The PDF is not stored in this repository.

| Part of the PDF | Page |
|---|---|
| M1 | 5 |
| M2–M4 | 6 |
| M5–M6 | 7 |
| Video checklist | 8 |
| Submission | 11 |

The pages and the requirement-to-milestone mapping below are as given by the student (2026-12-20).

Status values: `open`, `in progress`, `written`, `tested`, `verified`, `demonstrated`.

## Mandatory

| # | Milestone (PDF page) | Requirement | Acceptance condition | Status | Evidence |
|---|---|---|---|---|---|
| R1 | M1 (p. 5) | At least five meaningful agents | 5 agents, each with distinct instructions, decisions and a distinct tool domain | tested (offline, controlled model responses; no real model run) | `docs/workflow.md`, `tests/test_workflow_e2e.py` |
| R2 | M1 (p. 5) | Agent-specific decisions and instructions | Per-agent prompt and allowed-tool list. Agent outputs differ by role | tested (offline, controlled model responses; no real model run) | `docs/workflow.md`, `test_five_agents_each_act_with_their_own_tools_and_prompt` |
| R3 | M2 (p. 6) | Discovery-based delegation | A handoff target is resolved from the registry **in response to a finding's referral**, visible in the trace | tested (offline, controlled model responses; no real model run) | `test_a_finding_s_referral_is_resolved_from_the_registry_and_delegates_a_new_agent`, coverage-gap test |
| R4 | M2 (p. 6) | Two independent concurrent tasks with timing evidence | ≥2 tasks with overlapping start/end intervals. Wall time < sum of durations | tested (offline, controlled model responses; no real model run) | `test_independent_investigations_run_concurrently_with_timing_evidence` |
| R5 | M2 (p. 6) | Feedback causes another agent to revise | Reviewer `revise` → same specialist produces v2. A controlled flaw is labelled if used | tested (offline, controlled model responses; no real model run) | revision tests incl. controlled flaw in `tests/test_workflow_e2e.py` |
| R6 | M3 (p. 6) | Real MCP server and client, discovery and tool selection | `list_tools` result and model-selected tool call recorded in the logs | tested (integration + end-to-end, offline: real stdio server and client; tool choice by controlled model responses). Real-model tool selection pending | `docs/mcp.md`, `tests/test_mcp_integration.py`; model-selected calls (`tool_selected` events, client logs): `test_agents_select_mcp_tools_and_arguments_themselves` |
| R7 | M1 (p. 5) | Objective task success checks | Deterministic scorer: outcome, causes, explained amount and unexplained residual, valid evidence references, no unsupported claims. Correct abstention accepted. Six scenarios S1–S6 with ground truth kept outside agent reach | tested (offline; scorer, dataset, and the full workflow judged by the CLI on all six scenarios with controlled model responses; no real model run) | `docs/dataset.md`, `eval/expected.json`, `tests/test_dataset.py`, `tests/test_scorer.py`, `tests/test_mcp_integration.py` (scorer accepts answers built from real tool evidence); `docs/workflow.md`, `tests/test_cli.py` |
| R8 | M4 (p. 6) | Langfuse tracing | Trace per run with the same `run_id` as the CLI and logs | tested offline (real Langfuse SDK and OpenTelemetry pipeline, in-memory exporter, controlled model responses; run, agent, model, handoff and MCP-tool observations, timing, tokens, outcomes, errors, secret redaction) and **verified live: the trace of a real run appeared in Langfuse Cloud** (confirmed by the student in the UI on 2026-12-20; the run itself failed, which does not affect delivery) | `docs/observability.md`, `tests/test_tracing.py`; `docs/evidence/live-run-20261220-182422-638c.md` (trace `2182c4f00435fc2ceb1081f6ccc5f83d`) |
| R9 | M4 (p. 6) | Shared model-call allowance including retries | Every attempt reserves budget. Concurrency-safe. Verified in both frameworks | tested (offline, mocked: both frameworks at feasibility level; the full workflow routes every request through the one gateway, `provider.count == budget.used` in every end-to-end run) | `docs/evidence/framework-budget-feasibility.md`; `docs/workflow.md` |
| R10 | M4 (p. 6) | Controlled low-budget test | Run stops with `BudgetExhausted` and a clear report | tested (offline: exhaustion swept over 11 limits, clean stop, no request beyond the limit, CLI reports NOT JUDGED); live run pending | —; `test_exhaustion_at_any_point_of_the_run_ends_cleanly`, `test_a_cut_off_run_is_reported_as_not_judged` |
| R11 | M4 (p. 6) | Controlled tool-failure test | `INQUEST_FAULT` makes a tool fail. The run degrades gracefully and the failure is logged. This failure is the trigger for the Datadog monitor (R12) | tested (offline: the run degrades, the failure is recorded and logged with the run ID, the answer is flagged inconsistent with the bridge); the Datadog trigger is pending | `docs/mcp.md`, `test_injected_fault_fails_only_the_targeted_tool_and_is_logged`; `test_a_failing_tool_degrades_the_run_and_is_logged_with_the_run_id`, `test_a_controlled_tool_failure_is_visible_and_judged_as_failed` |
| R12 | M5 (p. 7) | Datadog logs, metrics, dashboard and triggered monitor | Logs and metrics received, a dashboard exists, and the **tool-failure monitor is triggered by the controlled tool failure (R11)**, not merely by budget exhaustion (R10). The monitor must be shown in the triggered state because of that failure metric. No `run_id` metric tags | written and tested offline (structured logs with timestamp, severity, service and run ID; run count by final status, run duration, tool-error count with no double counting; dashboard with 5 panels and a metric monitor as exportable JSON; no run-ID tags, enforced by tests; real HTTP transport tested against a local server). **Delivered live (student's report, run 5): 11 metric series and 127 log records accepted, dashboard import succeeded. Monitor not yet created or triggered**: needs one live run with `--fault` | `docs/datadog.md`, `tests/test_datadog.py`, `monitoring/datadog/`; `docs/evidence/live-run-20261220-190321-80ad.md` |
| R13 | M6 (p. 7) | Equivalent two-agent workflow in LangGraph and CrewAI, 3 identical inputs | Same model, tools and budget. A discovery-based handoff in both. Comparison table | open (feasibility only) | Budget routing and finding-driven handoff spike: `docs/evidence/framework-budget-feasibility.md` |
| R14 | Video (p. 8) | Video per checklist | Recording covers every checklist item | open | — |
| R15 | Submission (p. 11) | Submission package | ZIP per p. 11 contains no secrets | open | — |

## Pre-conditions and risks to verify early

| Item | Owner | Status |
|---|---|---|
| Datadog access through the GitHub Student Developer Pack (eligibility, activation, site/region) | Student | open; the program page says student accounts are created in US5 (`DD_SITE=us5.datadoghq.com`), see `docs/datadog.md` |
| Langfuse Cloud free account and keys (needed to see a trace in the UI) | Student | done: trace delivered 2026-12-20 (`docs/evidence/live-run-20261220-182422-638c.md`) |
| OpenRouter model reachability | — | historical live evidence: `docs/evidence/openrouter-smoke-test.md` |
| First live investigation run (task passed, status degraded, 19 calls, 31,716 tokens, 69.1 s) | Student ran it | historical live evidence: `docs/evidence/live-run-20261220-171439-f2a7.md` |
| Second live run (budget of 30 calls exhausted, no conclusion; the guard worked as designed, but it was not the controlled low-budget test of R10) | Student ran it | historical live evidence: `docs/evidence/live-run-20261220-172613-9e4f.md` |
| Third live run (budget of 30 calls exhausted, no conclusion; truncation gone, the calls went to repeated referrals, invented evidence IDs in reviewer feedback and revision cycles on findings without a cause) | Student ran it | historical live evidence: `docs/evidence/live-run-20261220-174922-f5e3.md` |
| Fourth live run (first with Langfuse on: 21 calls, task FAILED; the report said `explained` with 296,650 cents unexplained; trace delivered to Langfuse Cloud) | Student ran it | historical live evidence: `docs/evidence/live-run-20261220-182422-638c.md` |
| Fifth live run (first with Datadog and `gpt-oss-120b`, healthy, 28 calls; the reviewer rejected a correct `timing_cutoff` finding twice because its prompt held no evidence rows; Datadog accepted 11 series and 127 log records, dashboard imported) | Student ran it | historical live evidence: `docs/evidence/live-run-20261220-190321-80ad.md` |

## Interpretations (approved 2026-12-20)

- "Discovery-based delegation" means a runtime registry lookup triggered by an actual investigation finding.
- "Shared allowance including retries" means every HTTP attempt to the model provider counts, including framework-internal calls.

## Interpretations

Approved by the student on 2026-12-20:

1. **Outcome versus cause.** `architecture.md` §7 lists `no_discrepancy` and `insufficient_evidence` in the cause enum.
   The scorer splits this into an `Outcome` (`explained`, `no_discrepancy`, `insufficient_evidence`) and a `Cause`
   (the five real causes). An abstention is a verdict with an empty cause list, not a cause.
2. **Exact arithmetic.** Amounts are integer cents with tolerance 0; the gap is `A − B` and causes are signed.
3. **Materiality.** A gap of at most 5,000 cents (USD 50.00) is "no material discrepancy". This is a **synthetic
   business policy** of the fictional company, defined once in `src/inquestswarm/policy.py`. It is not a statistical
   or accounting standard.
4. **S1–S3 as the comparison cases.** They are explained, ledger-visible scenarios; S3 needs the BI definition.

Introduced with the MCP server (the student asked that evidence support the actual claim):

5. **"Valid supporting evidence".** A claim is supported only when the cited evidence has rows of an observation
   that can show that cause (for example `recognition_shift` for `timing_cutoff`), covers every order behind the
   claimed amount, and its signed row amounts add up to the claimed amount. Evidence that merely shows an order
   exists supports nothing. The claimed gap must be established by a cited `get_case` or `compute_bridge`, and a
   claimed residual by a cited bridge. This replaces the earlier proposal that evidence carry only `order_ids`.

Introduced with the workflow (not yet approved by the student, see `docs/workflow.md`, "Interpretations to approve"):

6. **CLI name and place.** the console script `inquestswarm` (also `python -m inquestswarm.evaluation`); it lives in `evaluation/` because only that package may read the expected answers.
7. **Findings without a cause**, **last-round reviewer reservation** and **Lead selects, code computes amounts** (see `docs/workflow.md`).
8. **Role capabilities and dismissal** (introduced after the second live run, see `docs/workflow.md`): a specialist may claim only causes that one of its own tools can show, and the Lead may dismiss a referral only on the strength of a finding the reviewer has accepted. Both are enforced by code, not only by prompts.
9. **Langfuse payload and switch** (introduced with the tracing, **approved by the student on 2026-12-20**, see `docs/observability.md`): tracing is on whenever both Langfuse keys are set; full prompts and replies of the synthetic investigation are sent with secrets redacted and strings cut at 6,000 characters; `OTEL_SDK_DISABLED=true` is cleared in the process because it would silence Langfuse.
10. **Datadog switch, transport and tags** (introduced with the monitoring, **approved by the student on 2026-12-20**, see `docs/datadog.md`, "Interpretations"): on whenever `DD_API_KEY` and `DD_SITE` are set; direct HTTP API with batch delivery at the end of a run, no Datadog Agent; the task verdict is a metric tag and a dead process counts as `crashed`.
