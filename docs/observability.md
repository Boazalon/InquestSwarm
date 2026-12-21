# Langfuse tracing (R8)

Status: **tested offline** (the real Langfuse SDK 5.3.0 and OpenTelemetry pipeline, an in-memory span exporter in place of the network,
controlled model responses) and **delivered once to Langfuse Cloud**: the trace of run `run-20261220-182422-638c` (trace ID
`2182c4f00435fc2ceb1081f6ccc5f83d`) appeared in the UI; the student confirmed it, the investigation itself had failed
(`docs/evidence/live-run-20261220-182422-638c.md`). Datadog (R12) is a separate document: `docs/datadog.md`.

## Setup (student)

1. Create a free Langfuse Cloud project; copy its public and secret key and the region's host.
2. In the git-ignored `.env`: `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` (for example `https://cloud.langfuse.com`
   or `https://us.cloud.langfuse.com`). `.env.example` lists the names with empty values.
3. `uv run --env-file .env inquestswarm --case INV-1001 --budget 30`. The CLI prints `Langfuse: Langfuse (<host>)` before the run and
   `Langfuse trace: <trace id>` after it. Without both keys it prints `Langfuse: off (...)` and the run is unchanged. `--no-langfuse`
   turns it off although the keys are set.

## One run ID

| Where | How the run ID appears |
|---|---|
| CLI output, logs, MCP server log | `run-YYYYMMDD-HHMMSS-xxxx` (unchanged) |
| Langfuse session | `session.id` = run ID on **every** observation (find the run with the *Sessions* filter) |
| Langfuse trace | name `inquestswarm <run ID>`; trace metadata `run_id`; tags `inquestswarm`, `case:<id>` |
| Langfuse trace ID | `Langfuse.create_trace_id(seed=run_id)`: deterministic, so the run ID alone yields the trace ID; printed by the CLI and logged as `langfuse_trace_id=` |

## What a trace contains

```
investigation INV-1001                 span   input: case, model, budget, max_tokens, flaw, injected fault
                                              output: status, outcome, unexplained, calls, tokens (prompt/completion/reasoning/total),
                                                      model seconds, elapsed, per-agent calls and tokens; level WARNING/ERROR by status
  lead_investigator:plan               agent  one per graph node execution: <agent>:<task id>, route, review-N, report
  sales_analyst:T1  /  finance_analyst:T2   (run concurrently: their intervals overlap in the trace)
    sales_analyst:investigate          generation  one per model ATTEMPT (retries included): model, max_tokens, temperature, messages,
                                                   reply or tool calls, input/output/total tokens, finish reason, reasoning tokens, duration
    get_case, sales_record_review ...  tool   one per MCP call: role, arguments, evidence ID, rows, amount, summary, duration;
                                              level ERROR for a failure (reason), WARNING for a denied call
    delegation, referral_raised, ...   event  handoffs (metadata kind=handoff): the referral, its capability, the registry candidates, the
                                              trigger evidence, `resolved_from_registry`; plus findings, reviews, revisions, warnings
```

| Required | Where it is |
|---|---|
| Run | root span `investigation <case>` |
| Agents | `agent` observations, one per task and per Lead/Reviewer step |
| Models | `generation` observations; the count equals the gateway's budget counter (a test asserts it) |
| Handoffs | `event` observations named `delegation`, `referral_raised`, `referral_lookup`, `referral_duplicate`, `referral_dismissed`, `dismissal_overruled`, `revision_requested`, `coverage_gap`, `finding_withdrawn` |
| MCP tools | `tool` observations (client side; the server process writes its own log with the same run ID) |
| Timing | span start and end, `duration_ms` on model calls; overlapping agent tasks show the concurrency |
| Token usage | per generation (`usage_details`) and totals on the root |
| Outcomes | root `status` and `outcome`; agent output (`done`/`failed`, findings, verdicts); level and status message |
| Errors | `level=ERROR` with a status message on failed model attempts (provider status, retryable) and failed tools; `WARNING` on denied tools, failed tasks, degraded or budget-exhausted runs |

An observation that is already a span (task start/end, tool selected/result, run start/end) is **not** also sent as an event.
A budget-denied attempt is not a generation (no request was made); it appears as the `budget_exhausted` event.

## Secret protection

Everything leaves through `observability/redact.py`, at three layers (see its docstring): exact values of environment variables whose
name says key, secret, token, password or credential (and both Langfuse keys); well-known credential shapes (`sk-or-v1-...`,
`sk-lf-...`, `pk-lf-...`, `Bearer ...`, `Basic ...`); values under keys such as `authorization` or `api_key`. Names, metadata, inputs,
outputs, status messages and the trace-level attributes (session, trace name, tags, metadata) are all cleaned, and the same redactor is
installed as the SDK's `mask` as a second line. Strings are cut at 6,000 characters, lists at 60 items.

Verified (offline): canary keys planted in the environment, in a model reply that later becomes part of the reviewer's prompt, in a tool
error text, in an authorization header and in the Langfuse keys themselves do not appear anywhere in the exported attributes; disabling
the redactor makes four tests fail. The first version of the tracer leaked a canary through the trace-level metadata, which the SDK's
`mask` does not cover; the secret test found it and the attributes are now cleaned explicitly.

**What is sent:** full prompts and replies of the investigation (the data is synthetic), with secrets removed. The keys, the `.env`
file and HTTP headers are never part of any payload.

## Behaviour on failure

`Tracer` is a null object, so a run without Langfuse is byte-for-byte the previous behaviour. Every Langfuse call is guarded: an error is
logged once per place (`langfuse tracing failed in ...`) and the investigation continues with the same result (test:
`test_a_broken_tracing_backend_never_changes_the_run`). A client that cannot start degrades to "off" with the reason in the CLI.
`OTEL_SDK_DISABLED=true` (formerly in `.env.example`) would silence Langfuse without a word, so it is cleared in this process; CrewAI's own
telemetry keeps its separate switches.

## Cost of tracing

No model call. A scripted 13-call run produced 47 observations (13 generations, 8 tools, 8 agents, 17 events, 1 root) and about 100 KB of
attributes; a real 30-call run should be of the order of 50 to 120 observations. Check the current free-tier limit of the Langfuse plan.

## Verification

| Claim | Evidence (offline) |
|---|---|
| One trace; the run ID is the session, in the name and the metadata of every observation; the trace ID derives from it | `test_a_run_is_one_trace_that_carries_the_run_id` |
| Run, agent, generation, tool nesting; tasks own their model calls | `test_the_observations_nest_...` |
| Every model attempt and every MCP call is an observation; none is invented | `test_every_model_attempt_and_every_mcp_call_is_an_observation` |
| Handoffs carry the referral, the registry candidates and the trigger | `test_handoffs_are_events_...` |
| Concurrent tasks overlap | `test_concurrent_agent_tasks_overlap_in_time_in_the_trace` |
| Model parameters, usage, finish reason, timing; run-level outcome and tokens | `test_model_calls_carry_...`, `test_the_run_observation_reports_...` |
| Errors: failed tool, denied tool, failed model attempts with status, budget exhaustion | four tests in the *errors* section |
| Coordination rules appear in the trace | `test_the_coordination_rules_leave_their_marks_in_the_trace` |
| No secret leaves; redaction is what prevents it | `test_no_secret_reaches_the_trace_...`, `test_secrets_in_arguments_...`, two redactor tests, mutation check |
| A broken backend changes nothing | `test_a_broken_tracing_backend_never_changes_the_run` |
| CLI: same run ID in the output, the log and the trace; `--no-langfuse` | two tests at the end of `tests/test_tracing.py` |

## Cloud traces of 2026-12-21

The student saw the traces in Langfuse Cloud and exported them; the exports and screenshots are kept outside the repository.
The exports were then compared with the saved results:

| Export | Finding |
|---|---|
| 11 root observations | main five-agent run, the earlier custom run `3c1f`, fault, low-budget, run `b79d` and all six comparison runs. Status, calls and tokens agree with the saved results (comparison `summary.md`, run summaries) |
| Main run `ed55a0d3...` | 95 observations: 26 model generations (the run's 26 calls), 14 tool calls, 12 agent spans |
| Fault run `36528180...` | 20 generations; one `ERROR` observation, `ledger_recognition_shifts` with the injected fault; the run is marked `degraded` |
| Comparison S1, both frameworks | `revision_requested` present; both the flawed amount 297,650 and the corrected 296,650 appear |

A pattern scan of the exports found no API key or bearer token. The screenshots show the timeline, the nesting and the
overlapping agents of the main run.

## Not verified / open

- The flush time at the end of a real run was not measured. The default exporter (OTLP over HTTP) is exercised by the live
  runs only, not offline.
- `opentelemetry-sdk` is used by the tests through Langfuse's own dependency; it is not declared separately.
