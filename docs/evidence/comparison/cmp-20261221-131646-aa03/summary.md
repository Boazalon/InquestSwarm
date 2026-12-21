# Framework comparison cmp-20261221-131646-aa03

Label: **live**. Started 2026-12-21T11:16:46+00:00. Model `openai/gpt-oss-120b`, budget 12 calls per run, 1400 output tokens, temperature 0.0, revision `78b563b`, langgraph 1.3.5, crewai 1.15.54.

Calls include provider retries. Tokens are those of successful calls. Elapsed is the wall time of the investigation, without starting the MCP server.

| Case | Framework | Task success | Status | Calls | Prompt tok | Completion tok | Total tok | Elapsed s | Revisions | Langfuse trace ID |
|---|---|---|---|---|---|---|---|---|---|---|
| S1 | langgraph (flaw) | passed | completed | 10 | 18194 | 2415 | 20609 | 14.64 | 1 | 4444e090780d5fdd1a3eede42c48b9a4 |
| S1 | crewai (flaw) | passed | completed | 8 | 14087 | 1762 | 15849 | 11.69 | 1 | 4db398f61df654d112d694fb5cdc024c |
| S2 | langgraph | passed | completed | 6 | 10455 | 1294 | 11749 | 7.64 | 0 | 862cfa391bb3c4b5fba1b9bd1e336f65 |
| S2 | crewai | passed | completed | 6 | 10885 | 1180 | 12065 | 7.62 | 0 | c2f17d55e0b59523d0a2607922249589 |
| S3 | langgraph | passed | completed | 7 | 12656 | 1706 | 14362 | 18.61 | 0 | 514f60cd6a5f9cbf311d3536919c7efe |
| S3 | crewai | failed | completed | 11 | 20499 | 3246 | 23745 | 20.48 | 1 | 5ae474b76b8fc5dafc96d78b0bc63f72 |

| Framework | Passed | Calls | Total tok | Elapsed s |
|---|---|---|---|---|
| langgraph | 3/3 | 23 | 46720 | 40.9 |
| crewai | 2/3 | 25 | 51659 | 39.8 |

## Runs that did not pass

- S3 crewai (`cmp-20261221-131646-aa03-S3-crewai`): outcome: expected explained, got insufficient_evidence; causes: missing cause scope_filter; amounts: unexplained -117300 != expected 0; no_unsupported_claims: claimed unexplained -117300 is not computed by any cited evidence
