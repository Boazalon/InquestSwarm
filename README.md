# InquestSwarm
Governed Multi-Agent AI Investigation &amp; Evidence Verification

## Run

```
uv sync
uv run python -m inquestswarm.synthetic.generate --db data/inquest.db --expected eval/expected.json
uv run pytest                                              # offline: no network, no API key
uv run python -m inquestswarm.evaluation --case INV-1001   # real run: needs OPENROUTER_API_KEY, spends model calls
```

Design: `docs/architecture.md`, workflow: `docs/workflow.md`, MCP layer: `docs/mcp.md`, requirements: `docs/requirements.md`.
