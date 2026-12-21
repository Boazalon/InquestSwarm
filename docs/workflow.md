# Five-agent workflow (LangGraph) and CLI

Status: written and tested **offline with controlled model responses** (real LangGraph, real MCP server over stdio,
real `ModelGateway` and `CallBudget` over a fake HTTP provider). Real-model runs made since then, including failed ones,
are recorded in `docs/evidence/`.

```
uv run --env-file .env inquestswarm --case INV-1001 --budget 30   # needs OPENROUTER_API_KEY (in .env, git-ignored)
uv run --env-file .env inquestswarm                               # interactive menu
options: --budget N  --model M  --fault <mcp_tool>  --controlled-flaw  --no-langfuse  --log-dir D  -v
```
`inquestswarm` is the console script of `[project.scripts]` (`inquestswarm.evaluation.cli:main`); `python -m inquestswarm.evaluation` is equivalent.
Use `uv sync --group comparison` (not a bare `uv sync`, which removes the optional CrewAI group) to re-sync the environment.

## Graph

```
START -> plan --Send per task--> specialist (parallel) -> route_referrals --Send--> specialist ... 
                                                              |
                                                            review --revision Send--> specialist -> route_referrals -> review ...
                                                              |-- unresolved gap --> route_gaps --Send--> specialist ...
                                                            report -> END
```

| Module | Role |
|---|---|
| `workflow/graph.py` | nodes, edges, `InvestigationWorkflow`, `InvestigationResult`, concurrency summary |
| `workflow/runtime.py` | one agent task: model-selected tool loop, JSON repair, tool-failure feedback, bounds |
| `workflow/state.py` | the shared state (blackboard), reducers, all schemas agents must answer with |
| `workflow/registry.py` | capability cards and runtime lookup |
| `workflow/prompts.py` | distinct instructions and output contracts per agent |
| `workflow/review.py`, `answer.py` | deterministic evidence checks; answer assembly and verification (pure) |
| `workflow/report.py`, `trace.py` | progress lines and the final report; the run trace (one event per notable step, also forwarded to Langfuse) |
| `workflow/node_tracing.py` | wraps each graph node in an agent observation of the Langfuse trace (`docs/observability.md`) |
| `evaluation/cli.py`, `judge.py` | interactive CLI and the task-success judgment (the only code that reads ground truth) |

## The five agents

| Agent | Decisions | Tools (MCP allowlist) | Output |
|---|---|---|---|
| Lead Investigator | which two or more independent investigations to start; for each referral delegate or dismiss (with reason); outcome and findings of the report | `get_case` (plan phase; `compute_bridge` is allowlisted but unused) | plan, routing decisions, report |
| Sales Analyst | scope: how sales treats the differing records; whether to trace orders; which capability to refer to | `get_case`, `trace_order`, `sales_record_review` | findings, usually with a referral |
| Finance Analyst | timing and value: which ledger detectors to run, how to read their observations | `get_case`, `trace_order`, four `ledger_*` | cause findings with evidence |
| BI Analyst | metric definition and ETL duplicates | `get_case`, `trace_order`, `bi_duplicate_loads` | cause findings |
| Evidence Reviewer | accept or revise each finding; spot checks | `compute_bridge` (called by code), `get_case`, `trace_order` | verdicts with required evidence |

Every agent has its own system prompt (a test asserts the prompts differ and that every request offers only the role's allowlist).
Agents choose tools and arguments; code never picks a detector for them. The reviewer's bridge call is made by code, because
deterministic reconciliation must not depend on a model remembering to run it.

## State (blackboard)

`InvestigationState` (`state.py`): `tasks`, `pending` (next wave), `evidence{id: StoredEvidence(evidence, agent, task, ts)}`,
`findings{"<id>@v<n>": Finding}`, `referrals{id: ReferralRecord}`, `reviews[]`, `timings[]`, `failures[]`, `revision_round`,
`referral_waves`, `budget_exhausted`, `status`, `answer`. Parallel branches write only through reducers (list add, dict
merge, boolean or). A revision keeps `finding_id` and raises `version`; the v1 to v2 difference is the evidence of revision.
Prompts carry a summary and at most 8 sample rows per evidence, never full tables.

## Discovery-based delegation

1. A specialist's finding may carry `referral{capability, reason, evidence_id}`.
2. `route_referrals` looks the capability up in the registry (`referral_lookup` event with the candidates), then asks the Lead
   to delegate to a resolved candidate (with a question naming the triggering evidence) or to dismiss it. A dismissal must name
   (`covered_by`) a finding the reviewer has **accepted** whose cause answers the same capability; otherwise the system overrules it
   (`dismissal_overruled` event) and delegates to the first resolved candidate. A finding is a claim until it is reviewed.
3. The delegated task starts after the finding exists (`delegation` event carries `referral` and `trigger_evidence`).
4. The reviewer also raises referrals: when the independent bridge attributes records to an observation that no finding
   claims, a coverage gap becomes a referral from `evidence_reviewer` (origin `coverage`).

An unknown capability is recorded as `unresolved` and stays visible. Referral waves, rounds and total tasks are bounded
(`WorkflowConfig`: 2 waves, 2 revision rounds, 12 tasks).

## Review and revision

The reviewer first runs `check_finding` (evidence exists; evidence rows of the right kind; the claimed amount equals the signed
row sum; the bridge attributes exactly the same records to that kind), then an LLM critique. A deterministic problem is binding;
the LLM can add a `revise`. A `revise` returns to the **same analyst** with the feedback; at most 2 rounds. In a revision the analyst
may correct the finding with new evidence, turn it into `cause = null` plus a referral, or **withdraw** it (`withdrawn`: a new version that
claims nothing, event `finding_withdrawn`, never reviewed again; the bridge gap it leaves re-opens through the normal coverage referral).
If the rejection rested on a deterministic check, repeating the finding unchanged (same cause, amount, evidence) is refused at validation; the revision prompt says so only in that case, and after a qualitative objection it offers to keep the finding. In the last round a
finding with no deterministic problem is accepted with the reviewer's reservation recorded; a finding that still fails is
`unresolved` and left out of the answer (reported as a limitation, status `degraded`).

`INQUEST_CONTROLLED_FLAW=1` (or `--controlled-flaw`) makes the workflow raise the first eligible v1 finding's amount by 1,000
cents before review. It is labelled `controlled_flaw=true` in the finding, the `controlled_flaw` and `revision_requested` events,
the logs and the report. Without the flag nothing is flawed.

## Final answer and verification

The Lead chooses the outcome and which **accepted** findings to include. Amounts and evidence IDs are copied from those
findings by code, and `unexplained = gap - sum(causes)` is computed by code (`answer.py`). `verify_answer` then checks consistency with
the case brief, the materiality policy and the independent bridge residual. An inconsistent report goes back to the Lead once,
with the problems. If the Lead cannot produce a valid report, a rule-derived outcome is used and labelled `report_fallback`.
Verification problems that remain are listed in the report and the status is `degraded`; they are never hidden.

**`explained` is never reported over an unexplained gap** (found by the fourth live run, which issued `explained` with the whole
296,650 cents unexplained after two rejections). After the Lead's last attempt `settle_outcome` replaces `explained` by
`insufficient_evidence` (or `no_discrepancy` for an immaterial gap with no cause) when the assembled answer has no cause or a non-zero
`unexplained`. The correction is an `outcome_corrected` event, a limitation, a banner at the top of the narrative (the Lead's own text
is kept below it) and makes the status `degraded`. Only `explained` is guarded; `no_discrepancy` over a material gap is still caught
by `verify_answer` and listed, not corrected. Offline evidence: `test_an_unexplained_discrepancy_is_never_reported_as_explained`,
`test_a_lead_that_keeps_saying_explained_cannot_make_an_unexplained_gap_explained` (fails without the fix, as run 4 did).

## What the reviewer reads (after the fifth live run)

The reviewer judges whether a claim goes beyond its evidence, so it must be able to read that evidence. Until run 5 its prompt held
the finding's text, `{evidence_id: tool}` and the bridge summary, no rows; it sent a correct `timing_cutoff` finding back twice
because it "lacked date evidence" that sits in the rows' `values` (`docs/evidence/live-run-20261220-190321-80ad.md`).

`CITED_EVIDENCE_JSON` (`runtime.cited_evidence`) now gives it, for the findings under review only, the evidence they cite, rendered as the
specialists see it (`render_evidence`: summary, totals, sample rows with their `values`). Bounds: at most 8 rows per evidence
(`sample_rows`), 6 evidence objects and 12,000 characters per critique; rows that can show the claimed cause come first, so a long bridge
does not push them out; `omitted_rows` says what is not shown and `CITED_EVIDENCE_NOT_SHOWN_JSON` names evidence that did not fit.
Nothing uncited is shown and an ID that does not exist is ignored.

Independence is unchanged: the reviewer still has no investigative tools beyond `get_case` and `trace_order`, the deterministic checks
(existence, kind of evidence, amount, agreement with the bridge) remain binding and run first, and its prompt tells it that a claim the
shown rows do not support is still a `revise`. The change adds information, not a shortcut: nothing is accepted automatically.
Offline evidence: `test_a_correct_timing_finding_is_accepted_because_the_reviewer_can_read_the_cited_dates` (fails without the change with
the run-5 feedback), `test_the_reviewer_still_sends_back_what_the_cited_rows_do_not_support`,
`test_the_reviewer_prompt_holds_only_cited_evidence_and_no_ground_truth`, and six unit tests of `cited_evidence`. The scripted reviewer
there is a double that revises unless the rows are in its prompt; whether a real model accepts after reading them is **not verified**.

## Failure and budget behaviour

| Event | Behaviour |
|---|---|
| tool failed, denied, bad arguments | reported to the model, recorded as a `Failure`, the task continues |
| malformed or unsupported model answer | one repair call (counted), then the task fails; the run goes on |
| `ModelCallFailed` | the task fails; the Lead and reviewer have deterministic fallbacks |
| `BudgetExhausted` | any node stops, flags the run; status `budget_exhausted`, no conclusion, no further request |
| lead cannot plan | `plan_fallback`: analysts of the two reported sources |

## Structured-output reliability (after the live runs)

**Run 1** (`docs/evidence/live-run-20261220-171439-f2a7.md`): 4 of 19 final replies were not valid JSON, `finish_reason` was not logged, the cause stayed
open. Change: every call logs `finish_reason` and the prompt/completion/reasoning split; an invalid reply logs the same plus its length and last 160 characters;
a reply cut off by the limit is retried once with a doubled limit (capped at 2,048) and without replaying the broken text.

**Run 2** (`docs/evidence/live-run-20261220-172613-9e4f.md`) settled the cause of the truncation: in all four cut-off replies 493 to 697 of the 700 completion tokens
were hidden reasoning. It also showed three failures that no output limit fixes. Changes, each answering one observed failure:

| Observed in run 2 | Change |
|---|---|
| Reasoning used up the 700-token limit | initial allowance **1,400** tokens (`WorkflowConfig.max_tokens`); retry after `length` doubles it, capped at 2,048; every attempt is still counted in the budget (run budget unchanged) |
| Long, chatty replies | every system prompt carries one `CONCISE` instruction (at most 4 findings, strings at most 30 words, no commentary, think briefly) |
| Sales asserted `scope_filter`, which no Sales tool can show, and repeated it after feedback | a role may claim only causes whose rows one of its tools can produce (`observable_causes`, derived from `TOOL_OBSERVATIONS`, which a test checks against the real tools). The prompt lists only those causes; the validator rejects any other with three ways out: abstain (`cause` null), refer, withdraw |
| A revision defended the same claim | a revision may withdraw (`withdrawn`); after a binding (deterministic) rejection an unchanged repeat is refused |
| The Lead dismissed a referral because of an unreviewed finding | dismissal needs an accepted finding of the same capability (`dismissal_problem`); otherwise it is overruled and delegated |
| `Input should be a valid string` failed a task | schema feedback names the field (positions count from 1), what was sent (`got null`), and the evidence IDs the agent has seen; unknown evidence IDs are reported per field (`evidence_ids` or `referral.evidence_id`) |

Not changed: the model, the architecture, the run budget (the CLI default stays 60, the live runs used 30), `max_repairs` (1). Not shown by any run yet:
that these changes make a *real* model succeed; they are verified offline against controlled responses that reproduce each failure.

## Coordination rules (after the third live run)

**Run 3** (`docs/evidence/live-run-20261220-174922-f5e3.md`) ended with `budget_exhausted` at 30 calls although the bridge residual was 0. No tool, model or
schema failed in the way of runs 1 and 2; the calls went to coordination loops. Each change answers one observed behaviour, and none touches the architecture,
the model or the run budget:

| Observed in run 3 | Rule now |
|---|---|
| `sales_refunds` on `EV-617e653c862a` raised three times (`R-T1.1v2`, `v3`, `R-T5.1v2`), first one already delegated | `duplicate_referrals` (`review.py`): a pending referral with the same capability **and** trigger evidence as any earlier one (any status) is marked `skipped` ("duplicate of ...") with a `referral_duplicate` event. No registry lookup, no routing call, no task. A new capability or new evidence is still delegated |
| The reviewer asked for `EV-REFUND-001`, `EV-EXCLUDED-001`, `EV-LEDGER-001`, which exist nowhere | the critique validator rejects any verdict whose `reason` or `required_evidence` names an `EV-...` ID that is not in the run (`invented_evidence_refs`). The reply goes back once (counted, like any repair) with the IDs that exist; if it still invents, the critique fails and **only the deterministic checks decide**, so an invented ID never becomes feedback. The critique prompt lists `KNOWN_EVIDENCE_JSON` and asks for missing evidence to be described in words |
| Findings with `cause = null` (T1.1, T5.1) went through up to three revisions on the critique's opinion alone | an observation without a cause claim and without a deterministic problem is **accepted**; the critique's objection is kept as `FindingVerdict.reservation`, shown in the `finding_accepted` event and listed as a limitation in the report. It never creates a revision task. A deterministic problem (for example unknown evidence) still does. This is what "Interpretations", item 2, always said; the code now matches it |
| T4.1, a clean `timing_cutoff` finding, was sent back for a non-existent ID | covered by the second rule; a cause claim keeps full feedback-driven revision (an objection to a cause claim still produces a revision, see `test_a_cause_claim_with_the_same_objection_is_still_revised`) |

Discovery-based delegation is unchanged: the registry lookup, the coverage gap and the Lead's choice still produce a handoff whenever a new capability or new evidence is
involved. Not changed and still open from run 3: a specialist that reports a negative tool result (0 rows) as a cause claim without an amount fails its task after one repair.

## Usage and elapsed time

`ModelGateway.usage` (`llm/usage.py`) aggregates the successful calls: prompt, completion and reasoning tokens, total, replies cut off by the limit and
summed model time, in total and per agent. The report prints them with the wall time of the run (`Elapsed`). The summed model time exceeds wall time when
calls overlap, which is the quantitative side of the concurrency evidence. Failed attempts return no usage and count only against the budget.

## User-defined investigations

`--month YYYY-MM --sources A B` (or `new` in the menu) investigates a month and two sources the user picks. The same
workflow, tools, prompts and budget are used; only the case brief differs.

| Aspect | Behaviour |
|---|---|
| Input check | month with all three figures published, two different sources; checked before any model call |
| Task judgment | criteria printed before and after the run; the user answers y or n; no ground truth is read or invented |
| Record | `logs/<run_id>.judgment.json` and a `user_judgment` log event, written before the verdict is printed |
| No answer | a run cut off by the budget or without an answer is not offered for judgment |
| `--verify-orders` | a binding requirement, see below |

### The requested source verification is binding

The first live run with `--verify-orders` (`docs/evidence/live-run-20261221-183247-3c1f.md`) showed that a request in the
case brief is not enough: the Lead left the Sales Analyst out and the run reported `completed`. The requirement is now
enforced by code (`workflow/source_check.py`):

| Step | Rule |
|---|---|
| Plan | if the Lead does not delegate to the Sales Analyst, the task is added by rule (`required_delegation` event) |
| Answer | refused (one counted repair) until it cites order records the analyst fetched itself |
| Tool choice | the analyst's: `sales_record_review`, or `trace_order` per order |
| Review | the finding goes through the normal deterministic checks and critique |
| Completion | performed only if accepted findings cover every differing order in the bridge |
| If not performed | status `failed`, `TASK SUCCESS: FAILED` without asking the user; after budget exhaustion, `NOT PERFORMED` and not judged |

The report has its own "Source verification" section. Investigations without the flag are unchanged. Offline tests use a
scripted Lead that leaves the Sales Analyst out, as the real one did. **The enforced flow has not been run live.**

## Ground truth

The workflow, the agents and the MCP tools never read `eval/expected.json`. The CLI lives in `evaluation/` and calls `judge()` after the workflow has
returned. The existing leakage test still forbids every other module from naming that package. A test also records every
file open during a run (audit hook) and asserts that `expected.json` is not among them, and that no request sent to the
model contains `expected`, `scenario` or the scenario ID.

## Verification (offline, controlled model responses)

| Claim | Evidence |
|---|---|
| All six scenarios end with an answer the scorer accepts | `test_every_scenario_is_investigated_and_passes_the_scorer` |
| Five agents with distinct prompts and allowlists | `test_five_agents_each_act_with_their_own_tools_and_prompt` |
| Models select tools and arguments | `test_agents_select_mcp_tools_and_arguments_themselves` |
| Concurrent tasks with start/end times, wall time below the sum | `test_independent_investigations_run_concurrently_with_timing_evidence` |
| Delegation follows a finding; coverage-gap delegation; unresolved capability | three tests in `test_workflow_e2e.py` |
| An unverified dismissal is overruled; a dismissal citing an accepted finding of the same capability is honoured | three tests in `test_workflow_e2e.py` (`route_once`) and `test_a_dismissal_needs_an_accepted_finding_...` |
| A claim no tool of the role can support is rejected before review; a stubborn one never reaches the findings | two tests in `test_workflow_e2e.py`, `test_a_cause_outside_the_roles_capabilities_...` |
| A revision can withdraw; a binding repeat is blocked; a qualitative objection may be answered unchanged | `test_a_revision_can_withdraw_...`, `test_a_revision_that_defends_...`, validator unit tests |
| Output allowance 1,400 for every request; retry capped at 2,048 | `test_the_default_output_allowance_...`, `test_the_default_retry_...` |
| Schema errors name the field, the value sent and the valid evidence IDs | three tests in `test_workflow_runtime.py` |
| `TOOL_OBSERVATIONS` matches what every tool returns in all six scenarios | `test_declared_tool_observations_cover_what_every_tool_returns` |
| Revision after a wrong amount, after a qualitative objection, bounded, controlled flaw labelled | five tests in `test_workflow_e2e.py` |
| A repeated referral (same capability and evidence) is not delegated again; a new capability or evidence is | `test_a_referral_on_the_same_evidence_...`, `test_new_capability_or_new_evidence_...`, four unit tests in `test_workflow_rules.py` |
| Invented evidence IDs in reviewer feedback are rejected and never reach an analyst | `test_a_reviewer_that_invents_evidence_ids_...`, `test_a_reviewer_that_keeps_inventing_ids_...`, three unit tests |
| An observation without a cause is accepted with its reservation kept as a limitation; a cause claim is still revised | `test_a_finding_without_a_cause_is_accepted_...`, `test_a_cause_claim_with_the_same_objection_is_still_revised` |
| The run-3 pattern (scripted) ends with an answer inside 30 calls (the old code exhausted the budget on it) | `test_the_pattern_of_the_third_live_run_now_ends_with_an_answer_inside_the_same_budget_of_30` |
| Tool failure and denial degrade the run and are logged with the run ID | `test_a_failing_tool_...`, `test_a_denied_tool_...` |
| Budget exhaustion at any point stops cleanly (11 limits swept) | `test_exhaustion_at_any_point_of_the_run_ends_cleanly` |
| Every model request is counted in the shared budget | `provider.count == budget.used` in every run |
| CLI progress, report, judgment, interactive mode, exit codes | `tests/test_cli.py` |

Manual mutation checks (not kept as tests): skipping the amount check, dispatching only one task, disabling the registry lookup
and dropping the flaw label were each caught. One mutant survived: removing the budget check inside `_dispatch`; it is redundant defence
because `route`, `review` and `report` check the same flag.

## Not verified / open

- Behaviour of a real model beyond the two live runs (tool choice, JSON discipline). The scripted Lead delegates every referral;
  with the dismissal rule a real Lead can only dismiss one after the covering finding has been accepted, so in wave 1 it will delegate.
- Whether the reliability and coordination changes above reduce degraded and budget-exhausted live runs. Run 3 preceded the coordination rules; runs 4 to 6 (21, 28 and 20 of 30 calls) did not loop, and run 6, the first after the outcome and reviewer fixes, passed. A few runs are not a rate.
- The video and submission. The CrewAI comparison (R13) ran live, see `docs/framework-comparison.md`; what has been verified live
  is listed in `docs/requirements.md`.
- `fx_conversion` is in the closed cause list but no tool can show it; the prompts say so.
- The Lead's `compute_bridge` allowlist entry is unused by this workflow.

## Interpretations (approved by the student on 2026-12-21)

1. "Named interactive CLI": the console script `inquestswarm` (interactive menu without `--case`). It lives in `evaluation/`
   because it is the only component allowed to read the expected answers.
2. A finding may have `cause = null` (an observation or a referral without a cause claim); the reviewer accepts it after the existence check.
3. Reviewer reservation in the last round is recorded but does not block a deterministically clean finding.
4. The Lead selects outcome and findings; amounts are never model arithmetic.
