# Framework Budget-Routing Feasibility — Offline Evidence

| Field | Value |
|---|---|
| Label | **mocked / offline** (fake OpenAI-compatible transport, sockets blocked, no API keys) |
| Date | 2026-12-20 |
| Versions | Python 3.12.14, langgraph 1.3.5, crewai 1.15.54, openai 2.54.0, httpx 0.28.1, mcp 1.30.0 |
| Command | `uv run --all-groups pytest -q` → 29 passed (3 consecutive runs) |
| Tests | `tests/test_budget.py`, `tests/test_gateway.py`, `tests/feasibility/` |

## Claim under test

Every HTTP request to the model provider, including retries and framework-internal calls, is
counted by the shared `CallBudget` in both LangGraph and CrewAI, under concurrency.
Check used everywhere: `fake_provider.count == budget.used`. Any socket connection fails the test.

## Results

| Scenario | LangGraph | CrewAI |
|---|---|---|
| Finding-driven handoff (3 referrals → reviewer / BI / no handoff) | pass | pass (Flow `@router`) |
| Tool loop: each step is a separate counted call | n/a (no tools yet) | pass (2 calls) |
| Parallel requests overlap in time and share the budget | pass (sync thread pool and async event loop) | pass (two crews in worker threads) |
| Budget exhausted in a parallel step: no extra request sent | pass (sync and async) | pass |
| Framework-internal task retries counted | n/a | pass (default `max_retry_limit=2` → 3 counted calls) |
| Framework rate-limit wrapper does not multiply gateway attempts | n/a | pass (persistent 429 → exactly `max_attempts` calls) |

## Findings that changed the design

1. **The OpenAI SDK retries silently by default.** With `max_retries=2`, one failing call sends
   3 HTTP requests (reproduced). The gateway sets `max_retries=0` and performs counted retries itself.
2. **CrewAI wraps every custom `BaseLLM.call` in its own rate-limit retry** (up to 3 attempts, 1–8 s backoff).
   It inspects the exception chain for a 429. When `ModelCallFailed` is chained to the provider's
   `RateLimitError`, CrewAI's classifier returns *retry*. When the exception is raised unchained, it does not.
   The gateway therefore raises the final error outside the `except` block.
3. **CrewAI re-runs a failed task by default** (`max_retry_limit=2`). These calls pass through the
   adapter and are counted, but they multiply the cost. The comparison workflow sets `max_retry_limit=0`.
4. **CrewAI contacts pypi.org for a version check** unless `CREWAI_DISABLE_VERSION_CHECK=true`.
   This was detected by the socket guard. It is not a model call, but it is unwanted network traffic.
   The flag is set in tests and in `.env.example`.
5. In CrewAI 1.15, text without a `Final Answer:` marker is accepted as the final answer (even with tools),
   so no parser-error re-prompt occurred. Output validation must therefore be done by our own code.

## Limits of this evidence

- A test double proves controlled behavior only. Real provider behavior (latency, rate limits,
  tool-call quality) still needs a live run.
- CrewAI features left at their defaults and not exercised here (memory, planning, reasoning,
  hierarchical manager) stay disabled in the comparison workflow. They are not covered by this check.
- The handoff and registry are spike code in `tests/feasibility/`. They are not the production implementation.
