# Video evidence checklist (R14)

Built from the requirement rows in `requirements.md`. The official checklist (PDF p. 8) is not stored in this
repository: **compare this list with it before recording**. No item here is recorded yet.

`Ready` = the evidence exists and can be shown. `Student` = it exists in a UI and has to be opened or captured.
`Missing` = it has not been produced; do not present it as done.

| # | Show | Where | State |
|---|---|---|---|
| R1, R2 | Five agents, each with its own instructions and tools | `workflow/registry.py`, `mcp_tools/access.py`, a live trace | **Missing** for `bi_analyst`: no live run in which it acted (S4) |
| R3 | A handoff resolved from the registry after a finding | log of run 1; comparison S1 `delegation` | Ready. Say that in the comparison the validator demanded the referral (all six runs) |
| R4 | Two concurrent tasks with overlapping times | `evidence/live-run-20261221-105142-8f62.md` | Ready |
| R5 | Reviewer rejects, the analyst files version 2 | comparison S1 logs, both frameworks | Ready. Say that the flaw was injected on purpose |
| R6 | MCP discovery and a tool the model chose | any live log: `mcp_discovery`, `tool_selected` | Ready |
| R7 | The deterministic scorer, a pass and a failure | CLI output; comparison `summary.md` | Ready |
| R8 | Langfuse trace: agents, model calls, handoffs, tools, result | Langfuse UI, trace IDs in the comparison `summary.md` | Student: open and capture |
| R9 | Every attempt reserves the shared budget, retries too | run 4 log; `tests/test_budget.py` | Ready |
| R10 | Controlled low-budget run that stops cleanly | — | **Missing**: controlled live run |
| R11 | Injected tool failure, the run degrades | `evidence/live-run-20261221-105142-8f62.md` | Ready |
| R12 | Datadog logs, metrics, dashboard, monitor in ALERT | Datadog UI | Student: open and capture; compare the monitor with `monitoring/datadog/` |
| R13 | The same three cases in LangGraph and CrewAI, table and differences | `framework-comparison.md` §8 | Ready. Show the CrewAI S3 failure and its cause, not only the passes |
