# OpenRouter Smoke Test — Historical Live Evidence

| Field | Value |
|---|---|
| Label | **historical / live** (recorded after the fact; raw output not stored in this repository) |
| Date | 2026-12-20, 14:21 (local time, UTC+2) |
| Repository revision at the time | `08dfa56` (the test script was not committed) |
| Endpoint | OpenRouter, OpenAI-compatible chat completions |
| Model | `openai/gpt-oss-20b` |
| Provider (routed by OpenRouter) | AkashML |
| Elapsed | 0.82 s |
| Total tokens | 180 |
| Cost | $0.000005328 |
| Result | A correct structured tool call was returned |

## What this proves

- The course key can reach OpenRouter, and this model returns a valid tool call.

## What this does not prove

- Multi-step agent behavior, concurrent requests, rate limits under load, or provider stability across runs.
- The exact prompt, the tool schema and the request settings were not recorded, so this run is not reproducible as-is.
  Future live runs will store their settings with the evidence.
