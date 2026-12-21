# Framework Comparison: LangGraph and CrewAI

Status: **implemented, tested offline (scripted model) and run live once per case and framework (§8).** §1 to §7 describe
the design and the offline checks; real-model behaviour is reported only in §8.

Versions: langgraph 1.3.5, crewai 1.15.54, mcp 1.30.0, openai 2.54.0, Python 3.12.

## 1. What is compared

Finance Analyst, then Evidence Reviewer. The analyst investigates with the ledger tools and puts a referral on its
finding. The capability in that referral is looked up in a two-agent registry, and the agent that publishes it
receives the finding. The reviewer runs the deterministic checks and an LLM critique; a rejected finding goes back to
the analyst once. The answer is assembled by code from accepted findings only.

Three cases, identical in both frameworks:

| Case | Cause to find | Controlled flaw |
|---|---|---|
| S1 `INV-1001` | timing cut-off | **yes**: 1,000 cents are added to the amount before the first review, labelled in state and log |
| S2 `INV-1002` | refund netting | no |
| S3 `INV-1003` | scope filter | no |

Each run has its own gateway, a budget of **12 model-call attempts**, its own MCP server and its own state.

## 2. What is shared and what differs

| Part | Where | Same in both |
|---|---|---|
| Prompts, semantic checks, handoff lookup, review, verdict rules, conclusion | `comparison/case_run.py` | yes, one implementation |
| Model, temperature 0, 1,400 output tokens, retries, budget | `ModelGateway` | yes |
| MCP server, MCP client, tool schemas, tool results, allowlists | `mcp_tools/` | yes (checked on the request bodies) |
| One revision round, one repair, four tool turns plus one forced answer | config | yes |
| Scorer | `evaluation/scorer.py` | yes |
| **Orchestration** | `langgraph_flow.py` / `crewai_flow.py` | no |
| **Agent loop** | `workflow/runtime.py` / CrewAI `Agent.kickoff` | no |
| **Prompt scaffolding** | none / CrewAI adds role, goal and `Current Task:` | no |

`tests/test_comparison_workflows.py` checks on the captured requests that both frameworks send the same system and task
text (verbatim, inside CrewAI's scaffolding), the same tool schemas, limits and tool results.

## 3. MCP integration in CrewAI (verified offline first)

`Agent(mcps=[MCPServerStdio(...)])` connects to our server and lists all nine tools, but it is **not usable here**:

1. **Tool names are replaced.** CrewAI derives the server name from the whole command line and prefixes it, so the
   model is offered names such as `users_..._using_14373359` instead of `ledger_recognition_shifts`. The local path,
   including the user name, becomes part of the request.
2. The tool result is the raw text of the whole evidence object, not the bounded summary LangGraph gets.
3. A new server process is started for every tool call (read in `crewai/tools/mcp_native_tool.py`).

So CrewAI uses a thin `BaseTool` per tool that calls the application's own MCP client. **Native tool calling** works
(no ReAct): the `BaseLLM` adapter passes the schemas to the gateway and returns the model's tool calls. The adapter
sends the MCP schemas in place of CrewAI's rendering, which adds `strict: true` and rewrites the fields.

## 4. Concrete implementation differences

| Topic | LangGraph | CrewAI |
|---|---|---|
| Framework-specific code | one graph module (about 70 lines) on top of the hand-written `AgentRuntime` (the application's own loop) | flow and tool module (about 170 lines) plus the `BaseLLM` adapter (about 90 lines) |
| What the framework gives | orchestration only | orchestration and the agent loop |
| Handoff | conditional edge to the node named like the receiving agent | router returns that name as an event |
| Async | native; MCP calls are awaited directly | flow runs in a worker thread; MCP calls are handed back to the owning event loop |
| Output validation and repair | inside the loop | **outside**: validate after `kickoff`, then a second `kickoff` carrying the conversation |
| Forced last answer | "No more tool calls are available. Reply now with the final JSON answer only." | fixed CrewAI text that begins "Now it's time you MUST give your absolute best final answer. You'll ignore all previous instructions..." |
| Empty reply | counts as invalid output, one repair | CrewAI retries once itself, then raises `EmptyLLMResponseError` |
| Tool not allowed for the role | recorded as a denied call | CrewAI answers itself; our code never sees it |
| Request overhead | none | about 125 characters per request (about 2% of the message text in the offline runs) |

## 5. Concrete debugging differences

Each was met while building this and is reproduced in `tests/feasibility/test_crewai_behaviour.py` or the
comparison tests.

| Observation | Effect | How it showed |
|---|---|---|
| A guardrail retry restarts from the system and task messages only | tool results and the reason for rejection are lost | visible only in the request bodies; the call "succeeds" |
| The same retry under `kickoff_async` (also inside an `async` flow step) | `AttributeError: 'coroutine' object has no attribute 'get'` | the message does not mention guardrails |
| `verbose=False` still prints panels with the whole backstory | prompts flood the terminal | switched off with `set_suppress_console_output` |
| A warning about approximate token counts on every call | noise | logger level raised |
| `EmptyLLMResponseError` is CrewAI's own `ValueError` | our first version recorded the run as `crashed` | caught by an offline test |
| Setting up a crew takes a machine-wide file lock around CrewAI's SQLite storage; a taken lock is polled every 0.25 s | two crews started together can begin 0.25 s or more apart | a feasibility test for concurrency failed only in some full runs; thread stacks showed the wait |
| Where the loop is | `agents/agent_executor.py` is about 3,900 lines and is itself a CrewAI Flow; a traceback crosses several of its layers | reading it was necessary for items 1 and 2 |

In LangGraph the loop is our own 100 lines, so a failure is read in our code and each rejected answer is logged with
its reason. The price is that we had to write and test that loop.

## 6. Tracing

Each run is one Langfuse trace: its own run ID (session and trace name) and a trace ID derived from it, saved as
`trace_id` in `results.json` and in the summary table. It is the application's tracer (`docs/observability.md`),
installed by `execute.py` for both frameworks, so the observations are the same by construction:

```
investigation INV-1001            span    input: framework, model, budget; output: status, outcome, calls, tokens, time
  finance_analyst:A1              agent   model calls and MCP tool calls nest under the step that made them
    delegation                    event   handoff: target, capability, trigger evidence (resolved from the registry)
  evidence_reviewer:review-1      agent
    revision_requested            event   handoff back, in the flawed case
  finance_analyst:A2, evidence_reviewer:review-2, evidence_reviewer:conclude
```

The scorer's verdict is in `results.json`, not in the trace: the ground truth is read after the run has ended.
A live comparison does not start without the Langfuse keys (`--no-langfuse` overrides this), so that a paid run is
not lost to missing tracing.

Verified offline: `tests/test_comparison_tracing.py` (real SDK, in-memory exporter, both frameworks: nesting, equal
observations, consecutive runs apart, failed runs). One manual check on 2026-12-21 sent the runner's own tracer over
OTLP to a local receiver: 6 traces, 116 spans, the same counts per case in both frameworks. The live runs
logged `tracing on` and saved a trace ID each. **All six traces appeared in Langfuse Cloud** (seen and exported by the
student on 2026-12-21; see `observability.md`). Export errors are not written to the per-run logs, so the UI is the only
proof of delivery.

## 7. Running the live comparison

Approved by the student on 2026-12-21 for manual runs: model `openai/gpt-oss-120b`, at most **72 model-call attempts**
(6 runs x 12). The scripted model needs 4 calls for S2 and S3 and 8 for S1; a real model will likely need more.
`.env` needs `OPENROUTER_API_KEY`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_HOST`.

```bash
uv run --group comparison --env-file .env python -m inquestswarm.evaluation.compare --model openai/gpt-oss-120b
```

Results are written after every run to `docs/evidence/comparison/<id>/` (`results.json`, `summary.md`), with the
frozen conditions and git revision. Logs are in `logs/cmp-<id>-*.log`. The exit code is 0 only if all six pass.
`--framework` and `--case` rerun a part; a rerun gets a new ID and does not replace earlier results.

## 8. Live results (2026-12-21)

Comparison `cmp-20261221-131646-aa03`: real model `openai/gpt-oss-120b`, revision `78b563b`, one attempt per case and
framework, run by the student. The original results and logs are kept unchanged in
[`evidence/comparison/cmp-20261221-131646-aa03/`](evidence/comparison/cmp-20261221-131646-aa03/) with checksums (`SHA256SUMS`). Nothing was rerun.

| Case | Framework | Task success | Calls | Total tokens | Elapsed s | Revisions |
|---|---|---|---|---|---|---|
| S1 (flaw) | LangGraph | passed | 10 | 20,609 | 14.6 | 1 |
| S1 (flaw) | CrewAI | passed | 8 | 15,849 | 11.7 | 1 |
| S2 | LangGraph | passed | 6 | 11,749 | 7.6 | 0 |
| S2 | CrewAI | passed | 6 | 12,065 | 7.6 | 0 |
| S3 | LangGraph | passed | 7 | 14,362 | 18.6 | 0 |
| S3 | CrewAI | **failed** | 11 | 23,745 | 20.5 | 1 |
| **All** | LangGraph | **3/3** | 23 | 46,720 | 40.9 | |
| **All** | CrewAI | **2/3** | 25 | 51,659 | 39.8 | |

48 of the 72 approved calls were used. Every attempt succeeded at the provider (no retry, no HTTP failure). The
differences in calls and tokens come from how many tools the model chose to call and whether a revision happened, not
from a measured framework cost: on these six runs **no framework is shown to be better**.

### 8.1 S1: the controlled revision worked in both frameworks

The flaw is injected by the shared code and labelled in the log (`controlled_flaw=true`): the analyst's amount
296,650 became 297,650.

| Step | LangGraph and CrewAI alike |
|---|---|
| Review 1 | the deterministic check rejects `F1@v1`: the cited rows add up to 296,650, the finding claims 297,650 |
| Handoff back | `revision_requested` to `finance_analyst` |
| Analyst | files `F1@v2` with 296,650 from the same evidence and hands it over again |
| Review 2 | accepted; outcome `explained`, unexplained 0, all five scorer checks passed |

LangGraph needed 10 calls and CrewAI 8: the LangGraph analyst happened to call five tools, the CrewAI analyst three.

### 8.2 S3: why CrewAI failed

**Verdict: the reviewer model raised a wrong objection, and the shared revision prompt left the analyst no way to keep a
correct finding.** Both causes are in code and behaviour that the two frameworks share.

1. Both analysts filed the same claim: `scope_filter`, −117,300, the same evidence, confidence `high`.
2. The reviewer requests were rebuilt offline ([script](evidence/comparison/cmp-20261221-131646-aa03/analysis-s3-reviewer-request.py),
   [output](evidence/comparison/cmp-20261221-131646-aa03/analysis-s3-reviewer-request.txt)). System prompt and evidence are identical. The differences are the
   claim text and referral reason, which each analyst model wrote itself, plus CrewAI's wrapper (1,460 and 1,495 prompt
   tokens).
3. The LangGraph reviewer accepted. The CrewAI reviewer asked for a revision: "metric may exclude test orders". The
   deterministic checks had passed, so this was a non-binding, qualitative objection.
4. The objection contradicts the case definition: BI `net_revenue` v2 is "Completed orders including internal QA test
   orders". The reviewer's request holds only the cited rows, not the definitions, and it made no `get_case` call.
5. The revision prompt says "Repeating the rejected finding unchanged is not allowed". The validator **would** accept an
   unchanged finding after a non-binding objection, so prompt and validator contradict each other. The analyst could not
   supply the "policy" the reviewer asked for and set the cause to `null`.
6. A finding without a cause is never sent back, so no cause was accepted: `insufficient_evidence`, −117,300
   unexplained. The answer check logged that this contradicts the bridge (residual 0); the run still ended `completed`,
   and the scorer failed it.

**What this does not show:** that CrewAI is less accurate. There is one sample per cell, and a hosted model at
temperature 0 is not deterministic. Whether CrewAI's wrapper text influenced the reviewer cannot be determined from
this run. The full application uses the same prompts, so the flaw in step 5 applied to it too (fixed later, §8.5). It was **not** changed
after the measurement; the results above belong to revision `78b563b`.

### 8.3 The handoff was demanded by the validator in all six runs

In **every** run the analyst's first answer claimed a cause without a referral to the reviewer. The shared validator
rejected it, and the second answer carried the referral. The target is still resolved from the registry and the evidence
ID is the model's, but the model did **not** start the handoff on its own. This costs one call per run (6 of 48). The
likely reason, not verified, is that the handoff instruction is appended after a prompt that presents referrals as being
for another agent's domain.

### 8.4 Defect found by the run: client cleanup

The terminal showed `RuntimeError: Event loop is closed`. Each run had its own gateway, whose async HTTP client was
never closed; its connection belonged to the event loop that `asyncio.run` had closed, and a later loop tried to close
it. It happens after a run has ended, and no model call failed, so the results are not affected. The application had the
same defect. Fixed after the measurement: both runners now close the gateway inside the run's loop
(`tests/test_client_cleanup.py`, real keep-alive HTTP on 127.0.0.1, failing before the fix).

### 8.5 Fixes made after the comparison

Everything in §8.1 to §8.4 describes revision `78b563b`. The results, logs, metrics and conclusions are unchanged and
**nothing was rerun**, so the effect of these fixes on a real model is **not measured**. They are tested offline only
(`tests/test_prompt_contracts.py`).

| Fix | Before | After |
|---|---|---|
| Revision prompt (application and comparison) | always forbade repeating a rejected finding | forbids it only after a binding, deterministic rejection, as the validator does; otherwise offers to keep the finding |
| Analyst system prompt (both) | "A rejected claim is not defended by repeating it" | the same sentence, limited to a deterministic rejection |
| Comparison revision task | did not carry `binding` | carries it |
| Comparison handoff contract | the reply format offered `referral: null` for any finding | `referral` is required when `cause` is not null, in the format and in the handoff instruction |
| Comparison message for unknown referral evidence | suggested setting the referral to null | lists the evidence IDs that can be cited |

The application's referral stays optional. A later comparison would be a new experiment with its own ID and is not
comparable run for run with this one.

## 9. Limits of the comparison

- **The handoff is finding-driven but has one possible receiver.** With two agents the registry decides whether a
  handoff happens and to whom; there is no second candidate to choose between. Tests show that the target follows the
  registry and that no referral means no review.
- The validator requires a referral on every cause claim, so a model that forgets it is told once (a counted call). This
  happened in all six live runs (§8.3).
- The investigation is kept in one shared object, not in LangGraph's state or the Flow's state. This keeps the logic
  identical, so **the two frameworks' state management is not compared**.
- Three cases, one run each: success, tokens and time are observations, not statistics. Elapsed time includes provider
  latency, and CrewAI's first run in a process also includes its lazy initialisation.
- Tokens cover successful calls only; failed attempts count against the budget but report no usage.
