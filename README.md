# InquestSwarm
Governed Multi-Agent AI Investigation &amp; Evidence Verification

## Run

```
uv sync --group comparison   # a bare `uv sync` removes the optional CrewAI group
uv run python -m inquestswarm.synthetic.generate --force    # build data/inquest.db; eval/expected.json is rewritten unchanged
uv run pytest                                              # offline: no network, no API key
uv run --env-file .env inquestswarm --case INV-1001 --budget 30   # real run: needs OPENROUTER_API_KEY, spends model calls
uv run --group comparison --env-file .env python -m inquestswarm.evaluation.compare   # LangGraph vs CrewAI, up to 72 model calls
```

Langfuse tracing is on whenever `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are set (`--no-langfuse` turns it off): `docs/observability.md`.

Datadog logs and metrics are sent when `DD_API_KEY` and `DD_SITE` are set (`--no-datadog` turns it off); setup, dashboard and monitor: `docs/datadog.md`.

Design: `docs/architecture.md`, framework comparison: `docs/framework-comparison.md`, workflow: `docs/workflow.md`, MCP layer: `docs/mcp.md`, requirements: `docs/requirements.md`.
