# InquestSwarm — Approved Architecture

Status: approved by the student on 2026-12-20, including the mandatory corrections below.
Scope: Assignment 3, Exercise 2. The official assignment PDF remains the source of truth.

## 1. Problem and purpose

Given a discrepancy between organizational data sources (sales system, finance ledger,
BI metric), a team of agents investigates it, tests hypotheses, collects evidence,
challenges explanations and produces a verifiable investigation report.

The problem is split across agents for concrete reasons, not for decoration:

- **Least privilege:** each specialist can only use the tools of its own data source.
  The coordinator has no direct data access and must delegate.
- **Independent work in parallel:** hypotheses about different sources are tested concurrently.
- **Independent review:** the reviewer did not produce the findings it checks.
- **Small context per agent:** a small, inexpensive model handles 2–3 tools better than 10.

## 2. Agents

| Agent | Unique decisions | Tool domain |
|---|---|---|
| Lead Investigator (coordinator) | Reads the case, plans, discovers agents in the registry, delegates, decides when to stop, writes the report | case, bridge |
| Sales Analyst | Scope: which orders count (cancelled, refunded, test orders) | `sales_record_review`, `trace_order` |
| Finance Analyst | Timing and value: recognition date, FX, fees | `ledger_*`, `fx_*` |
| BI / Pipeline Analyst | Definition and process: metric definition, filters, ETL duplicates or gaps | `bi_*`, `etl_*` |
| Evidence Reviewer | Accepts or rejects each finding and returns targeted feedback | evidence, bridge |

Numerical reconciliation is **not** an LLM agent. It is a deterministic tool (`compute_bridge`).

## 3. Discovery-based delegation (correction 1)

Initial selection from the registry alone does not satisfy the requirement.

1. Each agent publishes a capability card (name, data sources, cause families, tool domain) in an agent registry.
2. A specialist that discovers something outside its own domain returns a `Finding` with a
   `referral`: the capability needed, the reason, and the `evidence_id` that triggered it.
3. The coordinator resolves the referral against the registry at runtime and delegates to
   the matching agent. The handoff target is therefore a consequence of an actual finding, not a fixed edge.
4. The trace and the logs record the referral, the registry lookup and the chosen agent.

## 4. Concurrency

Independent tasks are dispatched in parallel (LangGraph `Send`). Each task logs `start`/`end`.
Timing evidence: overlapping intervals, and wall time smaller than the sum of task durations.

## 5. Feedback and revision (correction 6)

- The reviewer first runs deterministic checks: every cited `evidence_id` exists, the claimed
  amounts agree with the bridge, and the unexplained residual is within tolerance. Then it runs an LLM critique.
- Verdict per finding: `accept | revise` + reason + required evidence. A `revise` goes back to
  the same specialist. At most 2 rounds. Each finding is versioned, so the v1 → v2 difference is the evidence of revision.
- If a natural revision cannot be demonstrated reliably, a **controlled flawed intermediate result**
  may be injected, only through the explicit flag `INQUEST_CONTROLLED_FLAW`. It is labelled
  `controlled_flaw=true` in state, logs, traces and the report.

## 6. Deterministic reconciliation (correction 7)

- `compute_bridge` computes the gap decomposition from source data only. It never reads
  expected answers (`eval/expected.json` is used only by the scorer).
- Each record is attributed to **at most one** cause, using a fixed and documented precedence
  order, so overlapping causes are never double-counted or misattributed.
- Scenarios stay simple and objectively verifiable: each planted cause touches a disjoint, known set of records.

## 7. Cause taxonomy and success checks (correction 5)

Closed enum: `timing_cutoff`, `refund_netting`, `fx_conversion`, `duplicate_load`, `scope_filter`,
`no_discrepancy`, `insufficient_evidence`.

- `no_discrepancy`: the gap is within tolerance. Success means the system reports no material discrepancy.
- `insufficient_evidence`: a material gap exists but the data cannot explain it. Success means
  the system reports the residual as unexplained instead of inventing a cause.

Task success is deterministic. The predicted cause set equals the expected set, the explained
amount is within tolerance of the gap, and every claim cites an existing `evidence_id`.

## 8. Shared state and evidence

Blackboard pattern: agents share structured findings, not free-form conversation.

```
InvestigationState: run_id, case, plan, evidence{id→Evidence}, findings[Finding], reviews[Review],
                    revision_round, status, controlled_flaw
Evidence: id (hash of tool+args+rows), tool, source, args, summary, amount, row_count, rows[], gap, residual
          (rows: observation, record_id, order_id?, related_record_ids, signed amount, values). The agent and ts
          are added by the workflow when it stores the evidence.
Finding:  id, agent, cause, claim, amount, evidence_ids, confidence, version, referral?
```

Parallel branches write only through LangGraph reducers. Prompts receive summaries and samples, never full tables.

## 9. Model access and shared budget (correction 8)

- Every model request goes through one `ModelGateway` (OpenAI-compatible client to OpenRouter).
- The SDK's own retries are disabled (`max_retries=0`). Retries are performed by the gateway,
  so every attempt, including retries, reserves one unit of the shared `CallBudget` first.
- `CallBudget` uses a `threading.Lock` held only for the counter update (no I/O under the lock).
  It is therefore safe for asyncio tasks, LangGraph's thread pool for parallel sync nodes, and CrewAI worker threads.
- CrewAI uses a custom `BaseLLM` adapter that forwards every call to the same gateway.
- This routing is verified offline with a fake HTTP transport and blocked network
  (see `tests/feasibility/` and `docs/evidence/framework-budget-feasibility.md`). It is not assumed.
- CrewAI-specific settings required by that evidence: `max_retry_limit=0` on agents,
  `CREWAI_DISABLE_TELEMETRY=true`, `CREWAI_TRACING_ENABLED=false` and `CREWAI_DISABLE_VERSION_CHECK=true`.
  The gateway raises `ModelCallFailed` unchained, so CrewAI's rate-limit wrapper does not retry it.

## 10. MCP

Read-only custom MCP server over stdio. 8 typed tools (no free-form SQL). The official `mcp`
client is used directly with a thin adapter to OpenAI tool schemas, so `list_tools` discovery and
tool selection are visible in the logs. Fault injection via `INQUEST_FAULT=<tool>[:error]`.
Details, tool list and allowlists: `docs/mcp.md`.

## 11. Observability (corrections 2 and 3)

- One `run_id` across CLI output, logs and Langfuse traces.
- **Datadog metrics never carry `run_id` or any other unique ID as a tag.** Metric tags have low
  cardinality only: `agent`, `tool`, `model`, `scenario`, `outcome`. The `run_id` goes into Datadog logs.
- Datadog is accessed agentless over its HTTP API (no local Datadog Agent).
- Datadog access must come from the **GitHub Student Developer Pack**. Eligibility and access are
  verified early by the student. A generic time-limited trial is not relied on.
- Langfuse Cloud free tier. No self-hosting. Implemented behind the `Tracer` interface (`src/inquestswarm/observability/`): run, agent, model-attempt, handoff and
  MCP-tool observations, secret redaction, failure isolation. Details and verification level: `docs/observability.md`.

## 12. Framework comparison (correction 4)

- Full application: LangGraph. Comparison only: CrewAI, in a separate `comparison` dependency group.
- Shared two-agent workflow: Finance Analyst + Evidence Reviewer, using the same model, the same MCP
  tools and the same budget gateway in both frameworks.
- The workflow must contain a **discovery-based handoff**: the receiving agent is resolved from the
  registry according to the first agent's output, not through a fixed sequence.
- Three identical comparison cases, each meaningful for both agents: each requires an analyst
  finding and a reviewer decision, and at least one leads to `revise`.

Implementation, verified CrewAI behaviour and how to run it: `docs/framework-comparison.md`.

## 13. Workflow, CLI and judgment

Implemented as described in `docs/workflow.md` (graph, state, delegation, review, failure policy, CLI). The CLI and the task-success judgment live in `evaluation/` so that the workflow never imports or reads the ground truth.

## 14. Explicitly out of scope

UI, external databases, Docker, self-hosted services, free-form SQL tools, and LangChain chat-model wrappers.
