# InquestSwarm

Multi-agent AI system for investigating business data discrepancies, verifying evidence and reconciling financial metrics through governed agent collaboration.

## The problem

Sales, finance and BI often report different numbers for what looks like the same metric. Finding out why means checking several systems: shipment timing, refund booking, metric definitions, ETL loads. An explanation is only useful if it can be traced to records and adds up.

InquestSwarm takes a discrepancy case and has a team of specialized agents investigate it. Language models decide what to examine; code computes the amounts and checks the evidence. When the data does not explain the gap, the intended answer is "insufficient evidence", and code blocks an "explained" verdict over an unexplained amount.

The data is synthetic: a fictional company with a sales system, a finance ledger and a BI pipeline, six scenarios and ground truth that the agents cannot read.

## Key capabilities

- **Five agents with separate responsibilities** and least-privilege tool access.
- **Your own investigations:** pick a month and two data sources, then judge the report against stated criteria.
- **Discovery-based delegation:** a finding can request a capability, which is resolved against an agent registry at runtime.
- **Parallel investigation** of independent hypotheses.
- **Independent review and bounded revision** of findings.
- **Deterministic reconciliation** in integer cents; amounts are never model arithmetic.
- **One shared model-call budget**, safe under concurrency, that also counts retries.
- **Tracing and monitoring** with Langfuse and Datadog, under a single run ID.

## Technology

| Area | Tools |
|---|---|
| Language and tooling | Python 3.12, uv, pytest |
| Orchestration | LangGraph (application), CrewAI (benchmark) |
| Tools and data | Model Context Protocol (official Python SDK), SQLite |
| Models | `gpt-oss` models through OpenRouter, OpenAI SDK, Pydantic schemas |
| Observability | Langfuse, Datadog HTTP API |

## Architecture

```mermaid
flowchart TB
    subgraph ORCH["Agent orchestration (LangGraph), started from the CLI"]
        direction LR
        REG[("Agent registry")] <-->|capability lookup| LEAD["Lead Investigator"]
        LEAD <-->|tasks and referrals| SPEC["Sales, Finance, BI Analysts<br/>(parallel)"]
        SPEC <-->|findings and revisions| REV["Evidence Reviewer"]
    end

    ORCH <--> GW["<b>Model access</b><br/>gateway: shared budget, retries<br/>to OpenRouter"]
    ORCH <--> CLIENT["<b>MCP client</b><br/>per-role tool allowlists"]
    ORCH <--> CHECK["<b>Evidence validation</b><br/>deterministic checks<br/>and answer verification"]
    ORCH -.-> OBS["<b>Observability</b><br/>Langfuse traces<br/>Datadog logs and metrics"]

    CLIENT <-->|stdio| SERVER["<b>MCP server</b><br/>9 read-only tools"]
    SERVER --> DATA[("<b>Data sources (SQLite)</b><br/>Sales, Finance ledger, BI and ETL")]
```

## The agents

| Agent | Responsibility | Data access |
|---|---|---|
| Lead Investigator | Plans independent investigations, routes referrals, chooses which accepted findings form the report | Case brief and reconciliation bridge only |
| Sales Analyst | Which orders and refunds the sales system counts | Sales records |
| Finance Analyst | Recognition timing, refund booking, unbooked and unlinked ledger entries | Ledger detectors |
| BI / Pipeline Analyst | Metric definitions and duplicate ETL loads | BI and ETL records |
| Evidence Reviewer | Challenges findings and asks the author to revise them | Bridge and order tracing |

All agents can read the case brief; all except the Lead can trace a single order.

## How an investigation works

1. **Plan.** The Lead reads the case and delegates at least two independent tasks to different analysts.
2. **Investigate.** Analysts run in parallel. Each chooses its MCP tools and returns findings that cite evidence IDs.
3. **Delegate on discovery.** A finding may refer to a capability it lacks. The registry resolves who has it. The Lead delegates, or dismisses the referral only if an accepted finding already covers it.
4. **Review.** Code first checks that the cited evidence exists, is of the right kind, matches the claimed amount and agrees with an independently computed bridge. The Reviewer then critiques the finding.
5. **Revise.** A rejected finding returns to its author, who can correct or withdraw it. A deterministic rejection cannot be overridden by repeating the claim. Referral waves, revision rounds and total tasks are all capped.
6. **Report.** Code copies amounts from accepted findings, computes the unexplained remainder and verifies the answer.

## MCP integration and evidence

The tools are served by a real MCP server over stdio and discovered at runtime. Each takes only a case or order ID, opens the database read-only and returns a structured `Evidence` object with a stable ID. There is no free-form SQL, and the client enforces each role's allowlist.

A claim counts as supported only if the cited rows are of a kind that can show that cause, cover the affected orders and add up to the claimed amount. See [MCP server and client](docs/mcp.md) and [dataset and scoring](docs/dataset.md).

## Budget and failure handling

Every HTTP attempt reserves a unit of one shared budget before it is sent, including retries. The OpenAI SDK's own retries are disabled so that none go uncounted.

| Situation | Behaviour |
|---|---|
| Tool failure or denied tool | Recorded and logged; the run continues as `degraded` |
| Malformed model output | One counted repair attempt, then the task fails |
| Transient provider error or timeout | Bounded, counted retries |
| Budget exhausted | No further requests; the run stops as `budget_exhausted` with no conclusion |

A tool failure can be injected on purpose with `--fault <tool>`.

## Observability

One run ID links the CLI output, the local logs, the Langfuse trace and the Datadog logs.

- **[Langfuse](docs/observability.md):** agents, model calls, tool calls, handoffs, token usage and errors, with secrets redacted.
- **[Datadog](docs/datadog.md):** logs and metrics sent at the end of a run, a [dashboard](monitoring/datadog/dashboard.json) and a [tool-failure monitor](monitoring/datadog/monitor-tool-errors.json), which was triggered in a live run with an injected fault ([definitions exported from Datadog](monitoring/datadog/exports/)).

## Your own investigations

Besides the six predefined cases, you can choose any published month (January to November 2025) and two of `sales`, `finance` and `bi`:

```bash
uv run --env-file .env inquestswarm --month 2025-07 --sources finance bi
```

Running `inquestswarm` without arguments and typing `new` asks for the same choices. Unsupported input is rejected before any model call.

There is no ground truth for such a case, and none is invented. The success criteria are printed before the run; afterwards you say whether the report meets them. The judgment is saved next to the run log, and success is reported only on an explicit yes. The database stays read-only: the case brief is built from the published figures.

When sales is not one of the two sources, `--verify-orders` requires the differing orders to be checked against the original sales records. The Sales Analyst is assigned even if the Lead does not ask for it, chooses its own tools, and its finding is reviewed and reported. A run that does not cover every differing order is marked `failed`.

## Example investigation

Case `INV-1004`: finance revenue and BI revenue for July 2025 differ by $599.75. Live run with `gpt-oss-120b`:

| Cause found | Amount |
|---|---|
| Timing cut-off: orders recognized on shipment in July | +$2,324.50 |
| Duplicate ETL load in the BI pipeline | −$1,724.75 |
| **Net gap explained** | **$599.75**, unexplained $0.00 |

The two causes have opposite signs, so the net gap is smaller than either one. The Finance and BI analysts ran concurrently (6.6 s wall time for 11.9 s of work). The run passed all five task checks using 18 of 30 model calls, 35,811 tokens and 34.0 s. The Sales Analyst was not needed for this case.

This is one stored run, not a success rate: [summary](docs/evidence/live-run-20261221-144807-b79d.md), [full CLI output](docs/evidence/live-run-20261221-144807-b79d/cli-output.txt).

### All five agents on a user-defined case

The same month and sources, run as a custom investigation with `--verify-orders`:

```bash
uv run --env-file .env inquestswarm --month 2025-07 --sources finance bi --verify-orders --model openai/gpt-oss-120b --budget 40
```

All five agents acted. The same two causes reconciled the $599.75 gap with nothing left over, the Sales Analyst's check covered all six differing orders, and the user judged the report as meeting the criteria (26 of 40 calls, 63,072 tokens, 66.2 s).

The run is not flawless: two Sales findings wrongly describe duplicated orders as refunds (the amounts are correct). Code verifies amounts and coverage, not the wording of a claim. [Summary and limitations](docs/evidence/live-run-20261221-184501-be21.md), [full CLI output](docs/evidence/live-run-20261221-184501-be21/cli-output.txt).

## LangGraph vs CrewAI

The same two-agent workflow (Finance Analyst and Evidence Reviewer) was implemented in both frameworks with shared prompts, model (`gpt-oss-120b`), tools and budget, and run live on three cases.

| Framework | Cases passed | Model calls | Total tokens | Elapsed |
|---|---|---|---|---|
| LangGraph | 3/3 | 23 | 46,720 | 40.9 s |
| CrewAI | 2/3 | 25 | 51,659 | 39.8 s |

**These results do not show that either framework is better.**

- Each case ran once per framework, on a hosted model that is not deterministic.
- The CrewAI failure came from a mistaken reviewer objection combined with a shared revision prompt. The prompt was fixed afterwards, and the benchmark was not rerun.
- In all six runs the analyst raised its referral only after validation required it.

What differed in practice (agent loop, retries, debugging, MCP integration) is described in the [framework comparison](docs/framework-comparison.md). [Raw results and logs](docs/evidence/comparison/cmp-20261221-131646-aa03/summary.md) are included.

## Testing

**438 tests pass offline**, without internet access or API keys. They cover reconciliation and scoring rules, the MCP server over real stdio, both frameworks, budget concurrency and exhaustion, failure paths and secret redaction. Model behaviour in these tests is scripted, so they verify the system's logic, not the quality of a model.

Live runs are recorded separately, failed ones included, in [docs/evidence](docs/evidence). Two of the six scenarios (`INV-1005`, `INV-1006`) have been tested offline only.

## Quick start

Requires [uv](https://docs.astral.sh/uv/), which installs Python 3.12 if needed.

```bash
git clone https://github.com/Boazalon/InquestSwarm.git
cd InquestSwarm
```

Offline setup and tests, no API key needed:

```bash
uv sync --group comparison   # a bare `uv sync` removes the optional CrewAI group
uv run python -m inquestswarm.synthetic.generate --force    # build data/inquest.db; eval/expected.json is rewritten unchanged
uv run pytest                                              # offline: no network, no API key
```

Live runs call a hosted model through OpenRouter. Copy the settings template and set `OPENROUTER_API_KEY`:

```bash
cp .env.example .env
```

```bash
uv run --env-file .env inquestswarm --case INV-1001 --budget 30   # real run: needs OPENROUTER_API_KEY, spends model calls
uv run --group comparison --env-file .env python -m inquestswarm.evaluation.compare   # LangGraph vs CrewAI, up to 72 model calls
```

- The template selects `openai/gpt-oss-20b`. Add `--model openai/gpt-oss-120b` to use the model behind the results above.
- The comparison also requires the Langfuse keys, or `--no-langfuse`.
- Langfuse tracing is on whenever `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are set (`--no-langfuse` turns it off).
- Datadog logs and metrics are sent when `DD_API_KEY` and `DD_SITE` are set (`--no-datadog` turns it off).

## Documentation

| Document | Content |
|---|---|
| [Architecture](docs/architecture.md) | Design decisions and trade-offs |
| [Workflow](docs/workflow.md) | Agent graph, review rules and failure behaviour |
| [MCP](docs/mcp.md) | Server, client, tools and evidence model |
| [Dataset](docs/dataset.md) | Synthetic data, scenarios and scoring |
| [Observability](docs/observability.md) and [Datadog](docs/datadog.md) | Tracing, metrics, dashboard and monitor |
| [Framework comparison](docs/framework-comparison.md) | LangGraph and CrewAI in detail |
| [Requirements](docs/requirements.md) | Requirement-by-requirement evidence |
