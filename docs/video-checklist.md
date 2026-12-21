# Video evidence checklist (R14)

Built from the requirement rows in `requirements.md` and compared with PDF pp. 1, 8 and 11 on 2026-12-21. No item here is
recorded yet.

Rules for the recording: 5–8 minutes, your own voice (no AI narration or text-to-speech), readable text, no keys or
account details. A saved run may be used if you say it was recorded earlier. Set the Drive link to "Anyone with the link"
and test it signed out.

Also say (pp. 1, 11): why the task is useful and challenging; your process; one design decision; what happened in your
experiments; how the logs help follow a run and diagnose a problem.

`Ready` = the evidence exists and can be shown. `Student` = it exists in a UI and has to be opened or captured.
`Missing` = it has not been produced; do not present it as done.

| # | Show | Where | State |
|---|---|---|---|
| R1, R2 | Five agents, each with its own instructions and tools | `workflow/registry.py`, `mcp_tools/access.py`; `evidence/live-run-20261221-184501-be21.md` | Ready (all five in one run) |
| R3 | A handoff resolved from the registry after a finding | log of run 1; comparison S1 `delegation` | Ready. Say that in the comparison the validator demanded the referral (all six runs) |
| R4 | Two concurrent tasks with overlapping times | `evidence/live-run-20261221-144807-b79d.md` | Ready (finance and BI) |
| R5 | Reviewer rejects, the analyst files version 2 | comparison S1 logs, both frameworks | Ready. Say that the flaw was injected on purpose |
| R6 | MCP discovery and a tool the model chose | any live log: `mcp_discovery`, `tool_selected` | Ready |
| R7 | The deterministic scorer, a pass and a failure | `evidence/live-run-20261221-144807-b79d/cli-output.txt` (pass); comparison `summary.md` (failure) | Ready |
| R8 | Langfuse trace: agents, model calls, handoffs, tools, result | Langfuse UI, trace IDs in the comparison `summary.md` | Student: open and capture |
| R9 | Every attempt reserves the shared budget, retries too | run 4 log; `tests/test_budget.py` | Ready |
| R10 | Controlled low-budget run that stops cleanly | `evidence/live-run-20261221-144925-9f87/cli-output.txt` | Ready |
| R11 | Injected tool failure, the run degrades | `evidence/live-run-20261221-105142-8f62.md` | Ready |
| R12 | Datadog logs, metrics, dashboard, monitor in ALERT | Datadog UI; definitions in `monitoring/datadog/exports/` | Definitions exported and compared. Student: still capture the UI and the ALERT state |
| R13 | The same three cases in LangGraph and CrewAI, table and differences | `framework-comparison.md` §8 | Ready. Show the CrewAI S3 failure and its cause, not only the passes |

## Main demonstration: `run-20261221-184501-be21` (all five agents)

A successful live run exists. Use its saved output and trace, and **say that it was recorded earlier** (p. 11 allows saved
output when a provider is unavailable; a new live take is optional and costs model calls, and may turn out differently).

| Show | Where |
|---|---|
| Banner, success criteria, input `CUS-202507-finance-bi-verify` | `evidence/live-run-20261221-184501-be21/cli-output.txt` |
| What each of the five agents is responsible for | same output, "Tokens by agent"; README "The agents" |
| Three tasks overlapping (22.38 s wall, 47.70 s summed) | "Agents and concurrency"; Langfuse trace `ed55a0d3f0859c7bec6d61a22ff45de5` |
| MCP call, arguments, result, use | Sales `sales_record_review`, `EV-317631e0018c`, then "Source verification" |
| Gap $599.75 = $2,324.50 - $1,724.75, unexplained $0.00 | report |
| Criteria, your judgment, `TASK SUCCESS: PASSED` | end of the output; `judgment.json` |

Say aloud (a real limitation): `T1.3` and `T1.4` call two orders refunds. **They are duplicate BI loads, not refunds.** The
amounts are right; code checks amounts and coverage, not wording.

This run does **not** show two items, so take them from the sections below: a handoff **between different agents** (its
referrals go from an agent back to itself) and a **revision** after feedback.

Student: open the Langfuse trace and Datadog for this run ID and check they arrived before recording.

## What each recording must show

The examples are real values from stored logs. A screen recording of the files is possible for them; a **new live run
needs an approved call allowance**.

### 1. A handoff: the finding and what was transferred

Source: `evidence/live-run-20261221-105142-8f62/run.log.txt`.

| Step | Show |
|---|---|
| Finding | `finance_analyst` files `T2.1`: no cause, 296,650 cents, evidence `EV-ffe3bbfc6bd9`, referral `manual_journal_entries` |
| Transferred | `delegation` to `finance_analyst` as task `T3`: the capability, the reason, the trigger evidence ID and a question about that evidence. The task prompt also holds the rendered evidence |
| Result | `T3.1` raises the same referral again; it is dropped as a duplicate |

A handoff between two different agents: comparison S1 `delegation` (`F1@v1`, `EV-4a01670d767f`, to
`evidence_reviewer`). Say that there the validator demanded the referral.

### 2. Two concurrent tasks: both results and the overlap

Same log.

| Task | Start to end (s) | Result |
|---|---|---|
| `T1` `sales_analyst` | 3.260 to 10.742 (7.5 s) | four observations, 58,900 + 124,950 + 45,075 + 67,725 = 296,650 cents, no cause |
| `T2` `finance_analyst` | 3.266 to 9.629 (6.4 s) | `T2.1`: no cause, 296,650 cents, referral |

Point at the overlap, **3.266 to 9.629 s**: the two `task_start` lines come before either `task_end`.

### 3. An MCP tool: call, arguments, result and use

Source: `evidence/comparison/cmp-20261221-131646-aa03/`, the S1 LangGraph log.

| Step | Show |
|---|---|
| Tool and arguments | `ledger_recognition_shifts`, `{'case_id': 'INV-1001'}`, chosen by the model |
| Result | `EV-4a01670d767f`, 4 rows, 296,650 cents |
| Use | finding `F1` cites it; the reviewer's check compares the claimed amount with it, rejects the injected 297,650 and accepts 296,650 |

### 4. Datadog failure logs and the matching Langfuse trace

| Step | Show |
|---|---|
| Datadog Logs Explorer | `service:inquestswarm status:error @run_id:run-20261221-105142-8f62`: the failed `ledger_recognition_shifts` call |
| Langfuse | session `run-20261221-105142-8f62`, trace `365281807b37ae9c3478bf3d420e1743`: the failed tool observation |

**Student:** neither view is stored here, and arrival of this trace in the Langfuse UI was never reported. Check both
before recording; Datadog keeps logs only for its retention period. If either is gone, a new fault run is needed
(`--fault ledger_recognition_shifts`), with approval.

### 5. Fallback: a stored predefined run (S4, four agents)

The CLI is `inquestswarm`. The command for this case:

```bash
uv run --env-file .env inquestswarm --case INV-1004
```

Stored output of the successful run: `evidence/live-run-20261221-144807-b79d/cli-output.txt`. Show, in this order:

| Part | In the output |
|---|---|
| Input and run | `case INV-1004`, `Run ID: run-20261221-144807-b79d`, budget 30 |
| Agents | `T1` finance and `T2` BI start together at 4.4 s |
| Tools | `bi_duplicate_loads` gives -$1,724.75; `ledger_recognition_shifts` gives $2,324.50 |
| Result | `explained`, gap $599.75 = $2,324.50 - $1,724.75, unexplained $0.00 |
| Task check | `TASK SUCCESS: PASSED`, five checks |
| Cost | 18/30 calls, 35,811 tokens, 34.0 s |

The stored file holds the output, **not the typed command**. To show the user entering it, film a new live run (needs an
approved allowance; its result may differ). Otherwise show the stored file and say that it is a recording of an earlier run.

The sections above on handoff (run 6) and MCP use (comparison S1) stay: in S4 the only referral goes from finance back to
finance, so do not use it to show a handoff between agents.
