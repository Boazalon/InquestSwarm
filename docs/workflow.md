# Five-agent workflow (LangGraph) and CLI

Status: written and tested **offline with controlled model responses** (real LangGraph, real MCP server over stdio,
real `ModelGateway` and `CallBudget` over a fake HTTP provider). **No real model request has been made**; how a real
model behaves in this workflow is unverified.

```
uv run --env-file .env inquestswarm --case INV-1001 --budget 30   # needs OPENROUTER_API_KEY (in .env, git-ignored)
uv run --env-file .env inquestswarm                               # interactive menu
options: --budget N  --model M  --fault <mcp_tool>  --controlled-flaw  --log-dir D  -v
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
| `workflow/report.py`, `trace.py` | progress lines and the final report; the run trace (one event per notable step) |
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
   to delegate to a resolved candidate (with a question naming the triggering evidence) or to dismiss it with a reason.
3. The delegated task starts after the finding exists (`delegation` event carries `referral` and `trigger_evidence`).
4. The reviewer also raises referrals: when the independent bridge attributes records to an observation that no finding
   claims, a coverage gap becomes a referral from `evidence_reviewer` (origin `coverage`).

An unknown capability is recorded as `unresolved` and stays visible. Referral waves, rounds and total tasks are bounded
(`WorkflowConfig`: 2 waves, 2 revision rounds, 12 tasks).

## Review and revision

The reviewer first runs `check_finding` (evidence exists; evidence rows of the right kind; the claimed amount equals the signed
row sum; the bridge attributes exactly the same records to that kind), then an LLM critique. A deterministic problem is binding;
the LLM can add a `revise`. A `revise` returns to the **same analyst** with the feedback; at most 2 rounds. In the last round a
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

## Failure and budget behaviour

| Event | Behaviour |
|---|---|
| tool failed, denied, bad arguments | reported to the model, recorded as a `Failure`, the task continues |
| malformed or unsupported model answer | one repair call (counted), then the task fails; the run goes on |
| `ModelCallFailed` | the task fails; the Lead and reviewer have deterministic fallbacks |
| `BudgetExhausted` | any node stops, flags the run; status `budget_exhausted`, no conclusion, no further request |
| lead cannot plan | `plan_fallback`: analysts of the two reported sources |

## Structured-output reliability (after the first live run)

The first live run (`docs/evidence/live-run-20261220-171439-f2a7.md`) had 4 of 19 final replies that were not valid JSON, three of them
ending inside a string, which is what a cut-off reply looks like. The cause was **not** established, because `finish_reason` was not logged.
Changes, kept to the minimum that the evidence supports:

1. **Measurement.** Every successful model call logs `finish_reason`, prompt, completion and reasoning tokens; an invalid reply logs
   `output_invalid` with the same fields plus the reply length and its last 160 characters. The next live run settles the cause.
2. **A reply with `finish_reason=length` is retried differently.** The output limit is doubled for the retry (700 to 1,400, never above
   2,048), the broken text is not fed back, and the model is asked for a shorter complete JSON. Other invalid replies are repaired as before at the
   same limit. The bound on repairs (1) and the budget accounting are unchanged, and a run without truncation costs nothing extra.
3. **Not changed:** the model, the prompts, the number of repairs and the base limit. Raising the base limit or asking the provider
   for JSON mode or lower reasoning effort are possible later steps, each needs live evidence that it helps.

## Usage and elapsed time

`ModelGateway.usage` (`llm/usage.py`) aggregates the successful calls: prompt, completion and reasoning tokens, total, replies cut off by the limit and
summed model time, in total and per agent. The report prints them with the wall time of the run (`Elapsed`). The summed model time exceeds wall time when
calls overlap, which is the quantitative side of the concurrency evidence. Failed attempts return no usage and count only against the budget.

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
| Delegation follows a finding; coverage-gap delegation; dismissal; unresolved capability | four tests in `test_workflow_e2e.py` |
| Revision after a wrong amount, after a qualitative objection, bounded, controlled flaw labelled | five tests in `test_workflow_e2e.py` |
| Tool failure and denial degrade the run and are logged with the run ID | `test_a_failing_tool_...`, `test_a_denied_tool_...` |
| Budget exhaustion at any point stops cleanly (11 limits swept) | `test_exhaustion_at_any_point_of_the_run_ends_cleanly` |
| Every model request is counted in the shared budget | `provider.count == budget.used` in every run |
| CLI progress, report, judgment, interactive mode, exit codes | `tests/test_cli.py` |

Manual mutation checks (not kept as tests): skipping the amount check, dispatching only one task, disabling the registry lookup
and dropping the flaw label were each caught. One mutant survived: removing the budget check inside `_dispatch`; it is redundant defence
because `route`, `review` and `report` check the same flag.

## Not verified / open

- Behaviour of a real model (tool choice, JSON discipline, whether the Lead dismisses redundant referrals). The scripted
  Lead delegates every referral, so a scripted run repeats a Finance task that a real Lead would probably dismiss.
- Langfuse tracing, Datadog logs, metrics and monitor (R8, R12), the CrewAI comparison (R13), the video and submission.
- `fx_conversion` is in the closed cause list but no tool can show it; the prompts say so.
- The Lead's `compute_bridge` allowlist entry is unused by this workflow.

## Interpretations to approve

1. "Named interactive CLI": the console script `inquestswarm` (interactive menu without `--case`). It lives in `evaluation/`
   because it is the only component allowed to read the expected answers.
2. A finding may have `cause = null` (an observation or a referral without a cause claim); the reviewer accepts it after the existence check.
3. Reviewer reservation in the last round is recorded but does not block a deterministically clean finding.
4. The Lead selects outcome and findings; amounts are never model arithmetic.
