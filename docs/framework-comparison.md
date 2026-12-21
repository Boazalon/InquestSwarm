# Framework Comparison: LangGraph and CrewAI

Status: **implemented and tested offline (scripted model). The six live runs have not been run.** Nothing below says
anything about how a real model behaves in either framework.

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
OTLP to a local receiver: 6 traces, 116 spans, the same counts per case in both frameworks. **Not verified:** that the
comparison traces arrive and display in Langfuse Cloud; that needs the live runs.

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

## 8. Limits of the comparison

- **The handoff is finding-driven but has one possible receiver.** With two agents the registry decides whether a
  handoff happens and to whom; there is no second candidate to choose between. Tests show that the target follows the
  registry and that no referral means no review.
- The validator requires a referral on every cause claim, so a model that forgets it is told once (a counted call).
- The investigation is kept in one shared object, not in LangGraph's state or the Flow's state. This keeps the logic
  identical, so **the two frameworks' state management is not compared**.
- Three cases, one run each: success, tokens and time are observations, not statistics. Elapsed time includes provider
  latency, and CrewAI's first run in a process also includes its lazy initialisation.
- Tokens cover successful calls only; failed attempts count against the budget but report no usage.
