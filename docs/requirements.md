# Requirements-to-Evidence Checklist

Source: the official Assignment 3 PDF (Exercise 2). The PDF is not stored in this repository.

| Part of the PDF | Page |
|---|---|
| M1 | 5 |
| M2–M4 | 6 |
| M5–M6 | 7 |
| Video checklist | 8 |
| Submission | 11 |

Exercise 2 (pp. 5–8), the general instructions (p. 1) and Submission (p. 11) were reviewed sentence by sentence against the
PDF on 2026-12-21; see "Sentence-level review" below.

Status values: `open`, `in progress`, `written`, `tested`, `verified`, `demonstrated`.

## Mandatory

| # | Milestone (PDF page) | Requirement | Acceptance condition | Status | Evidence |
|---|---|---|---|---|---|
| R1 | M1 (p. 5) | At least five meaningful agents | 5 agents, each with distinct instructions, decisions and a distinct tool domain | tested (offline); **verified live, across runs**: Lead, Sales, Finance and Reviewer (runs 1 to 6), **BI analyst in `run-20261221-144807-b79d`**. **All five in one run: `run-20261221-184501-be21`** | `docs/workflow.md`, `tests/test_workflow_e2e.py`; `docs/evidence/live-run-20261221-105142-8f62.md`; `docs/evidence/live-run-20261221-144807-b79d.md` |
| R2 | M1 (p. 5) | Agent-specific decisions and instructions | Per-agent prompt and allowed-tool list. Agent outputs differ by role | tested (offline); **verified live** for all five agents, each with its own tools, together in `run-20261221-184501-be21` | `docs/workflow.md`, `test_five_agents_each_act_with_their_own_tools_and_prompt`; `docs/evidence/live-run-20261221-105142-8f62.md`; `docs/evidence/live-run-20261221-144807-b79d.md` |
| R3 | M2 (p. 6) | Discovery-based delegation | A handoff target is resolved from the registry **in response to a finding's referral**, visible in the trace | tested (offline); **verified live**: a Sales finding's referral was resolved to Finance (run 1), and a reviewer coverage gap was resolved to Finance from the registry (run 6, `resolved_from_registry=True`) | `test_a_finding_s_referral_is_resolved_from_the_registry_and_delegates_a_new_agent`, coverage-gap test; `docs/evidence/live-run-20261220-171439-f2a7.md`; `docs/evidence/live-run-20261221-105142-8f62.md` |
| R4 | M2 (p. 6) | Two independent concurrent tasks with timing evidence | ≥2 tasks with overlapping start/end intervals. Wall time < sum of durations | tested (offline); **verified live** (run 6: 7.5 s wall against 13.8 s summed; `run-20261221-144807-b79d`: finance and BI overlap, 6.63 s against 11.86 s) | `test_independent_investigations_run_concurrently_with_timing_evidence`; `docs/evidence/live-run-20261221-105142-8f62.md`; `docs/evidence/live-run-20261221-144807-b79d.md` |
| R5 | M2 (p. 6) | Feedback causes another agent to revise | Reviewer `revise` → same specialist produces v2. A controlled flaw is labelled if used | tested (offline); **mechanism verified live** (run 5: reviewer `revise`, the same specialist filed v2). **A live revision that corrected a labelled, injected flaw** was observed in both frameworks (comparison S1). A live revision that improved a naturally wrong result has not been observed; one made a correct result worse (comparison S3, CrewAI). **The controlled flaw has not been run live in the full swarm** (`--controlled-flaw`, tested offline): a recording-day task | revision tests incl. controlled flaw in `tests/test_workflow_e2e.py`; `docs/evidence/live-run-20261220-190321-80ad.md` |
| R6 | M3 (p. 6) | Real MCP server and client, discovery and tool selection | `list_tools` result and model-selected tool call recorded in the logs | tested (integration + end-to-end, offline); **verified live**: real stdio server and client, `list_tools` discovery and tools chosen by a real model | `docs/mcp.md`, `tests/test_mcp_integration.py`; model-selected calls (`tool_selected` events, client logs): `test_agents_select_mcp_tools_and_arguments_themselves`; `docs/evidence/live-run-20261221-105142-8f62.md` |
| R7 | M1 (p. 5) | Objective task success checks | Deterministic scorer: outcome, causes, explained amount and unexplained residual, valid evidence references, no unsupported claims. Correct abstention accepted. Six scenarios S1–S6 with ground truth kept outside agent reach | scorer and six scenarios tested (offline); **verified live**: S1, S4 (all five checks) and S2, S3 (comparison, one CrewAI S3 failure judged as failed). S5 and S6 not run live | `docs/dataset.md`, `eval/expected.json`, `tests/test_dataset.py`, `tests/test_scorer.py`, `tests/test_mcp_integration.py` (scorer accepts answers built from real tool evidence); `docs/workflow.md`, `tests/test_cli.py`; `docs/evidence/live-run-20261221-105142-8f62.md`; `docs/evidence/live-run-20261221-144807-b79d.md` |
| R8 | M4 (p. 6) | Langfuse tracing | Trace per run with the same `run_id` as the CLI and logs | tested offline (real Langfuse SDK and OpenTelemetry pipeline, in-memory exporter, controlled model responses; run, agent, model, handoff and MCP-tool observations, timing, tokens, outcomes, errors, secret redaction) and **verified live: the trace of a real run appeared in Langfuse Cloud** (confirmed by the student in the UI on 2026-12-20; the run itself failed, which does not affect delivery). Also seen in the UI on 2026-12-21 (student): the main five-agent, fault, low-budget and six comparison traces | `docs/observability.md`, `tests/test_tracing.py`; `docs/evidence/live-run-20261220-182422-638c.md` (trace `2182c4f00435fc2ceb1081f6ccc5f83d`) |
| R9 | M4 (p. 6) | Shared model-call allowance including retries | Every attempt reserves budget. Concurrency-safe. Verified in both frameworks | tested (offline, mocked, both frameworks); **verified live**: failed attempts counted (run 4), a shared limit of 2 refused both later agents (`run-20261221-144925-9f87`), 48 calls counted across both frameworks. A counted retry in CrewAI is tested offline only | `docs/evidence/framework-budget-feasibility.md`; `docs/workflow.md`; `docs/evidence/live-run-20261220-182422-638c.md`; `docs/evidence/live-run-20261221-144925-9f87.md` |
| R10 | M4 (p. 6) | Controlled low-budget test | Run stops with `BudgetExhausted` and a clear report | tested (offline); **verified live** (`run-20261221-144925-9f87`: budget 2, `budget_exhausted`, 2 calls, 2 denied, no conclusion, task NOT JUDGED) | `test_exhaustion_at_any_point_of_the_run_ends_cleanly`, `test_a_cut_off_run_is_reported_as_not_judged`; `docs/evidence/live-run-20261221-144925-9f87.md` |
| R11 | M4 (p. 6) | Controlled tool-failure test | `INQUEST_FAULT` makes a tool fail. The run degrades gracefully and the failure is logged. This failure is the trigger for the Datadog monitor (R12) | tested (offline); **verified live** (run 6: injected fault logged with the run ID, run `degraded`, task passed) | `docs/mcp.md`, `test_injected_fault_fails_only_the_targeted_tool_and_is_logged`; `test_a_failing_tool_degrades_the_run_and_is_logged_with_the_run_id`, `test_a_controlled_tool_failure_is_visible_and_judged_as_failed`; `docs/evidence/live-run-20261221-105142-8f62.md` |
| R12 | M5 (p. 7) | Datadog logs, metrics, dashboard and triggered monitor | Logs and metrics received, a dashboard exists, and the **tool-failure monitor is triggered by the controlled tool failure (R11)**, not merely by budget exhaustion (R10). The monitor must be shown in the triggered state because of that failure metric. No `run_id` metric tags | tested (offline); **verified live**: logs and metrics accepted (runs 5 and 6), dashboard imported (run 5), and the **monitor alerted on exactly one tool error** from the injected fault (run 6, 2026-12-21 10:53:27, observed by the student), and returned to OK at 10:58:27. In Log Explorer (2026-12-21, student): 398 logs of the service, exactly one with `status:error`, its `run_id` field equal to run 6. Filtering by `@run_id` has not been demonstrated yet. No `run_id` metric tags (enforced by tests). Actual dashboard and monitor exported from Datadog and compared (2026-12-21) | `docs/datadog.md`, `tests/test_datadog.py`, `monitoring/datadog/` (cloud exports in `exports/`); `docs/evidence/live-run-20261220-190321-80ad.md`; `docs/evidence/live-run-20261221-105142-8f62.md` |
| R13 | M6 (p. 7) | Equivalent two-agent workflow in LangGraph and CrewAI, 3 identical inputs | Same model, tools and budget. A discovery-based handoff in both. Comparison table | tested (offline, scripted model, both frameworks), including a Langfuse trace per run (the assignment, p. 7, asks for tracing in both); **verified live** (`cmp-20261221-131646-aa03`): LangGraph 3/3, CrewAI 2/3, comparison table saved. In all six runs the handoff referral was added only after the validator demanded it (§8.3). All six traces seen in the Langfuse UI (student, 2026-12-21) | `docs/framework-comparison.md`, `tests/test_comparison_tracing.py`, `tests/test_comparison_workflows.py`, `tests/test_comparison_case_run.py`, `tests/test_compare_runner.py`; `docs/evidence/framework-budget-feasibility.md` |
| R16 | M1 (p. 5) | The CLI accepts new user input | A user-chosen month and source pair is investigated; unsupported input is refused before model calls; success criteria are explicit and the user's judgment is recorded before success is reported | tested (offline); one live custom run (`run-20261221-183247-3c1f`): reconciled correctly, judged **failed** by the user because the requested verification was skipped; after the fix, `run-20261221-184501-be21` performed the verification and was judged **passed** | `tests/test_custom_investigation.py`, `docs/workflow.md` "User-defined investigations" |
| R17 | M1 (p. 5) | Project name in the CLI banner and help | Every run and `--help` show "InquestSwarm" | tested (offline) | `test_the_project_name_is_in_the_banner_and_the_help` |
| R14 | Video (p. 8) | Video per checklist | Recording covers every checklist item | open; `video-checklist.md` compared with p. 8 on 2026-12-21, cloud evidence captured, no video recorded yet | `docs/video-checklist.md` |
| R15 | Submission (p. 11) | Submission package | ZIP per p. 11 contains no secrets | open | — |

## Verified and remaining (2026-12-21)

"Verified" means observed in a real run. "Student" marks what was seen in a UI or CLI output that is not stored here.

| Verified live | Run |
|---|---|
| R3 delegation from the registry, R4 concurrency, R6 real MCP tool selection | 1, 6 |
| R5 revision: mechanism in the full swarm (run 5); a revision that corrected a labelled, injected flaw, in both comparison workflows | 5, comparison S1 |
| R13 two-agent workflow, three cases in both frameworks (LangGraph 3/3, CrewAI 2/3); all six traces in Langfuse (student) | comparison |
| R8 Langfuse traces in the UI (student): main five-agent, fault, low-budget and the six comparison runs | 4, 6, `be21`, `9f87`, comparison |
| R11 controlled tool failure | 6 |
| R12 Datadog logs, metrics, dashboard, monitor in ALERT and back to OK, the failure log with its `run_id` (student) | 5, 6 |
| R12 actual dashboard and monitor definitions exported and integrated (`monitoring/datadog/exports/`) | — |
| R7 scorer on live results for S1 to S3 (five passed, one failed and was judged failed) | 1, 6, comparison |
| R9 shared budget in both frameworks (48 calls counted). A retry that counts was seen live only in LangGraph; in CrewAI it is tested offline | 4, comparison |
| R1, R2 all five agents in one run; R16 custom input, user judgment and binding source verification | `run-20261221-184501-be21` |
| R4, R7 on S4: two causes reconciled, concurrency, all task checks | `run-20261221-144807-b79d` |
| R10 controlled low-budget stop | `run-20261221-144925-9f87` |
| **Partly only:** R7 (S5 and S6 not run live) | |

Screenshots and cloud exports (Datadog, Langfuse) are kept by the student in a local folder `InquestSwarm-video/`, outside
the repository. They are not part of the repository or of its evidence files.

Verified functionality is not the same as a recorded demonstration. What still has to be done:

| Remaining task | For | Needs |
|---|---|---|
| Recording day: a full-swarm run with `--controlled-flaw`, showing the feedback and the revision | R5, R14 | student; model calls, approved allowance |
| Recording day: filter Datadog logs by `@run_id` on screen and open the same run in Langfuse | R12, R14 | student, no model calls while the logs are retained |
| Recording day: film the CLI being launched with a task entered (p. 8). Recommended: the `--controlled-flaw` run above | R14 | student; same run, no extra allowance |
| Record, upload, check the Drive link signed out | R14 | student |
| `assignment3.pdf`, submission ZIP and secret check | R15 | no model calls |

## Sentence-level review (2026-12-21)

Sentences not already covered by a row above, or covered only by a student action.

| Page | Instruction | State |
|---|---|---|
| 1 | Private repository, invite `dk8827` | `dk8827` has write access. The repository is **public**, approved by the instructor (reported by the student) |
| 1, 11 | Logging library with timestamps, levels, run context, exception details; no secrets | done (tested) |
| 1 | The task choice is non-trivial; explain in the video why it is useful and challenging | video |
| 1, 11 | Video in your own voice, 5–8 minutes; explain the process, one design decision, what happened in experiments; show logs and how they help diagnose | video |
| 1 | Check the OpenRouter balance before and after experiments | student |
| 5 | At least five agents coordinated to complete the task | **verified live** in `run-20261221-184501-be21` (`docs/evidence/live-run-20261221-184501-be21.md`). The earlier attempt `run-20261221-183247-3c1f` skipped the requested Sales check, which is now enforced by code |
| 5 | Keep the success check with the code or test data | `evaluation/scorer.py`, `evaluation/user_judgment.py`, `eval/expected.json` |
| 6 | Print final result, check verdict, model calls, elapsed time, tokens, completed/failed/unfinished and why | done (tested) |
| 6 | Per-call output limits and tool/model timeouts | done (1,400 tokens, 30 s) |
| 8 | Keep both implementations in the repository; launch commands in the program help or the submission PDF | `inquestswarm --help` lists both entry points |
| 11 | Fresh-copy installation; dependency file, lockfile, tests, example settings with empty keys | verified 2026-12-21 |
| 11 | **Exported** dashboard and monitor definitions | done: `monitoring/datadog/exports/`, exported by the student 2026-12-21; differences in `datadog.md` |
| 11 | `assignment3.pdf`: exercise number, folder name, clickable repository and Drive links, final heading "What was not done:" | open (student) |
| 11 | Drive videos set to "Anyone with the link" / Viewer, checked signed out | open (student) |
| 11 | `assignment3.zip` with the PDF and three project folders at the top level; no secrets, `.env`, `.git`, virtual environments, caches, recordings | open (student) |

## Pre-conditions and risks to verify early

| Item | Owner | Status |
|---|---|---|
| Datadog access through the GitHub Student Developer Pack (eligibility, activation, site/region) | Student | done: access works in US5 (`DD_SITE=us5.datadoghq.com`), data delivered in runs 5 and 6 |
| Langfuse Cloud free account and keys (needed to see a trace in the UI) | Student | done: trace delivered 2026-12-20 (`docs/evidence/live-run-20261220-182422-638c.md`) |
| OpenRouter model reachability | — | historical live evidence: `docs/evidence/openrouter-smoke-test.md` |
| First live investigation run (task passed, status degraded, 19 calls, 31,716 tokens, 69.1 s) | Student ran it | historical live evidence: `docs/evidence/live-run-20261220-171439-f2a7.md` |
| Second live run (budget of 30 calls exhausted, no conclusion; the guard worked as designed, but it was not the controlled low-budget test of R10) | Student ran it | historical live evidence: `docs/evidence/live-run-20261220-172613-9e4f.md` |
| Third live run (budget of 30 calls exhausted, no conclusion; truncation gone, the calls went to repeated referrals, invented evidence IDs in reviewer feedback and revision cycles on findings without a cause) | Student ran it | historical live evidence: `docs/evidence/live-run-20261220-174922-f5e3.md` |
| Fourth live run (first with Langfuse on: 21 calls, task FAILED; the report said `explained` with 296,650 cents unexplained; trace delivered to Langfuse Cloud) | Student ran it | historical live evidence: `docs/evidence/live-run-20261220-182422-638c.md` |
| Fifth live run (first with Datadog and `gpt-oss-120b`, healthy, 28 calls; the reviewer rejected a correct `timing_cutoff` finding twice because its prompt held no evidence rows; Datadog accepted 11 series and 127 log records, dashboard imported) | Student ran it | historical live evidence: `docs/evidence/live-run-20261220-190321-80ad.md` |
| Sixth live run (controlled tool failure: 20 calls, task PASSED, status degraded; 11 series and 92 log records accepted, monitor in ALERT) | Student ran it | historical live evidence: `docs/evidence/live-run-20261221-105142-8f62.md` |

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

Introduced with the workflow (**approved by the student on 2026-12-21**, see `docs/workflow.md`, "Interpretations"):

6. **CLI name and place.** the console script `inquestswarm` (also `python -m inquestswarm.evaluation`); it lives in `evaluation/` because only that package may read the expected answers.
7. **Findings without a cause**, **last-round reviewer reservation** and **Lead selects, code computes amounts** (see `docs/workflow.md`).
8. **Role capabilities and dismissal** (introduced after the second live run, see `docs/workflow.md`): a specialist may claim only causes that one of its own tools can show, and the Lead may dismiss a referral only on the strength of a finding the reviewer has accepted. Both are enforced by code, not only by prompts.
9. **Langfuse payload and switch** (introduced with the tracing, **approved by the student on 2026-12-20**, see `docs/observability.md`): tracing is on whenever both Langfuse keys are set; full prompts and replies of the synthetic investigation are sent with secrets redacted and strings cut at 6,000 characters; `OTEL_SDK_DISABLED=true` is cleared in the process because it would silence Langfuse.
10. **Datadog switch, transport and tags** (introduced with the monitoring, **approved by the student on 2026-12-20**, see `docs/datadog.md`, "Interpretations"): on whenever `DD_API_KEY` and `DD_SITE` are set; direct HTTP API with batch delivery at the end of a run, no Datadog Agent; the task verdict is a metric tag and a dead process counts as `crashed`.
