# Datadog logs, metrics, dashboard and monitor (R12)

Status: **written and tested offline** (unit, one local-HTTP integration test, and the real CLI end to end with a recording transport in
place of Datadog), and **verified live**: Datadog accepted the logs and metrics of runs 5 and 6, the dashboard import succeeded, and in run
`run-20261221-105142-8f62` (controlled tool failure) the monitor went to **ALERT** on exactly one tool error (created and observed by the
student; `docs/evidence/live-run-20261221-105142-8f62.md`).

## Design in one page

| Decision | Choice | Why / trade-off |
|---|---|---|
| Transport | the Datadog **HTTP API** from the standard library (`observability/datadog.py`) | no Agent to install (8 GB RAM, tight disk), no new dependency, the setup is one key and one site. Cost: delivery is a **batch at the end of the run**, not a live stream, and a run killed with `SIGKILL` loses its logs (the local file log remains) |
| Switch | on when `DD_API_KEY` **and** `DD_SITE` are set; `--no-datadog` turns it off; `python -m inquestswarm.observability.datadog` sends one test log and one test metric | same pattern as Langfuse; a failure of Datadog is logged and never changes the investigation |
| Key safety | the key travels only in the `DD-API-KEY` header, never in a log or message; `DD_SITE` must be a Datadog site (`us5.datadoghq.com`, `datadoghq.eu`, ...), otherwise Datadog stays off and nothing is sent | the key goes to whatever host `DD_SITE` names, so a typo or a hostile value must not get through |
| Privacy | the machine's host name is not sent; every message passes `Redactor` (the key by value, credential shapes, `DD_APP_KEY` by name) | host names often contain the owner's name; the repository and the traces are public |
| Where failures are counted | one counter in `McpToolbox._log_failure` | see "No double counting" |
| Final status | the four workflow statuses plus `crashed` (the process died before a result: the CLI sends the run count in its `except`) | "run counts by final status" should include the run that never finished |

## What is sent

**Logs** (`POST https://http-intake.logs.<site>/api/v2/logs`): every record of the `inquestswarm` logger tree of the CLI process: the
workflow events, the model gateway, the MCP client, the tracer. One JSON object per record:

| Field | Meaning |
|---|---|
| `timestamp` | UTC, ISO 8601, milliseconds (when the record was created, not when it was sent) |
| `status` | severity: `debug`, `info`, `warning`, `error`, `critical` |
| `service` | `inquestswarm` |
| `run_id` | the run ID of the CLI output, the log file, the Langfuse session and the trace ID seed |
| `logger`, `message` | the logger name and the redacted message |
| `event`, `tool`, `outcome` | the `key=value` pairs of that name found in the message (so they are facets without a Datadog pipeline) |
| `env`, `ddsource`, `ddtags` | `env:<DD_ENV>`, `python`, `service:inquestswarm,env:<DD_ENV>` |
| `error.kind`, `error.message` | when the record carries an exception |

The MCP **server** process keeps its own file log (`logs/<run>.server.log`) and is not shipped: it repeats what the client logs.

**Metrics** (`POST https://api.<site>/api/v2/series`; `type` 1 = count, 3 = gauge, as in the API reference):

| Metric | Type | When | Tags |
|---|---|---|---|
| `inquestswarm.run.count` | count (value 1, interval 10 s) | once per run, after the judgment | `service`, `env`, `status`, `outcome`, `verdict`, `case` |
| `inquestswarm.run.duration_seconds` | gauge | once per run | `service`, `env`, `status`, `case` |
| `inquestswarm.tool.errors` | count | once per run for **every** MCP tool, `0` when it did not fail | `service`, `env`, `tool` |

`status` is `completed`, `degraded`, `budget_exhausted`, `failed` or `crashed`; `verdict` is the task judgment `passed`, `failed` or
`not_judged`. Sending `0` for healthy tools is deliberate: the monitor then has data to recover on, and the dashboard shows a flat zero
instead of nothing.

### The run ID is not a metric tag

Datadog bills and limits custom metrics by the number of distinct tag combinations ("time series"). A `run_id` tag is different for every
run, so every run would create its own series and the metric would never aggregate. The tags above come from small closed sets (5
statuses, 4 outcomes, 3 verdicts, 6 cases, 9 tools, one env). The run ID lives in the **logs**, where a free-valued attribute is normal and
searchable. To go from a metric spike to the run: look at the logs of that time (`service:inquestswarm status:error`) and read `run_id`.
Enforced by `FORBIDDEN_TAGS`, by `test_the_run_id_is_never_a_metric_tag_...`, by the end-to-end test that scans every sent tag for the real
run ID, and by `test_no_definition_filters_or_groups_by_the_run_id_...` over both definition files.

### No double counting of tool errors

One failed tool call is written **three times**: by the server (`outcome=fault_injected`), by the client (`outcome=failed`) and as a
workflow event (`tool_failed`). Counting log lines or events would triple it, and a metric computed from the logs with a Datadog
log-based metric would too. The count therefore comes from **one counter at the one place every failed call passes**
(`McpToolbox.failed_calls`, incremented in `_log_failure`) and is read once, at the end of the run, from `InvestigationResult.tool_errors`.
Not counted on purpose: a call denied by role (`tool_denied`, a policy decision) and a call with malformed arguments that never reached
the server.
Evidence: `test_a_controlled_tool_failure_is_counted_once_per_failed_call_not_once_per_log_line` shows for the same run that client lines
= workflow events = server lines = the metric value, and that summing the lines would give three times the count. Mutation check: counting
twice in `_log_failure` fails two tests; adding a `run_id` tag to a metric fails two tests.

## Definitions (exportable)

The files below were **written by hand** (the tests check them). What actually exists in Datadog is in the next section.

| File | Content |
|---|---|
| `monitoring/datadog/dashboard.json` | "InquestSwarm: runs, duration and tool errors": runs by final status (bars), runs in the period (number), run duration by status, tool errors by tool (bars), task verdict (bars); template variable `env` |
| `monitoring/datadog/monitor-tool-errors.json` | metric monitor, `type: query alert`: `sum(last_5m):sum:inquestswarm.tool.errors{service:inquestswarm}.as_count() > 0`, critical threshold 0, recovers when the 5-minute window has no failed call |

The monitor reads **only** the tool-error metric. A run that ends by budget exhaustion sends `tool.errors = 0` for every tool, so R10 can
never trigger it; only a failed tool call (R11) does.

**Schema caveat.** The widget and monitor JSON were written from the field names on the official widget and monitor pages
(`requests`, `queries`, `formulas`, `response_format`, `options.thresholds`, `notify_no_data`, `require_full_window`, `evaluation_delay`)
and from the documented query syntax; the full create-dashboard and create-monitor reference pages were too large to read completely, so no
complete official example was compared. The offline tests check the files are valid JSON, consistent with the code's metric and tag names,
and free of run-ID tags; they cannot prove Datadog accepts them. If the import reports an error, the message names the field: fix the file
and keep it in the repository, since it is the exportable definition.

## Exported definitions (cloud)

Exported from Datadog by the student on 2026-12-21 and stored byte for byte in `monitoring/datadog/exports/`
(`dashboard.json`, `monitor-tool-errors.json`, `SHA256SUMS`, equal to the checksums of the downloaded files). **These are the
submitted definitions.** A scan found no key, token, e-mail address, URL or local path. The monitor file contains its
Datadog ID (`24881667`), which grants no access.

**Dashboard: no difference in content.** Title, description, the five widgets, every query and the `env` variable equal
`dashboard.json`. Datadog only added widget IDs and default fields (`notify_list`, `pause_auto_refresh`, `reflow_type`,
`available_values`).

**Monitor: same name, type, query and critical threshold** (`sum(last_5m):sum:inquestswarm.tool.errors{service:inquestswarm}.as_count() > 0`).
It was created by hand, and differs from `monitor-tool-errors.json` in:

| Field | Repository file | Datadog export | Meaning |
|---|---|---|---|
| `message` | separate alert and recovery texts, with `{{value}}` | one plain text: check the logs, use `run_id` to find the Langfuse trace | the same "An MCP tool failed" text is also shown on recovery |
| `tags` | `service:inquestswarm`, `requirement:tool-failure` | none | the monitor cannot be filtered by these tags |
| `include_tags` | `true` | `false` | tags are not added to the notification title |
| missing data | `notify_no_data: false` | `on_missing_data: "default"` | a newer form of the setting; Datadog's default for this query type |
| `require_full_window` | `false` | not exported | the value in effect is not visible in the export |
| added by Datadog | | `id`, `new_host_delay`, `notify_audit`, `priority`, `draft_status: published`, `assets` | defaults and metadata |

Neither version names a notification recipient, so the monitor changes state but sends nothing to anyone.

**Checks on the exports** (run once, offline): the three definition tests for panels, run-ID tags and secrets pass. The monitor
test stops at `notify_no_data`, a field the export does not have; the query, type and threshold it checks are equal.

The export is the definition, not the state: it does not show the monitor in **Alert**, and it does not prove the monitor was
unchanged since the alert of run `run-20261221-105142-8f62`.

## Manual setup (the student)

1. **Claim the offer.** Sign in to the GitHub Student Developer Pack (<https://education.github.com/pack>), then open
   <https://studentpack.datadoghq.com/> and choose *Log in to GitHub to get started*. The program page states free Datadog for up to two
   years while you are a student, non-commercial use, and lists monthly allowances (10 hosts, 500 GB of ingested logs among them). It
   states that **all student accounts are created in the US5 region** (`https://us5.datadoghq.com`) and cannot be moved. It does not
   mention a credit card; if the sign-up asks for one, stop and tell me. An existing trial account cannot be converted.
2. **Create an API key.** In Datadog: *Organization Settings* → *API Keys* → *New Key* (name it `inquestswarm`). Copy it once.
3. **Fill the git-ignored `.env`** (never paste a key into the chat, a file under version control or a screenshot):

   ```
   DD_API_KEY=<the key>
   DD_SITE=us5.datadoghq.com
   DD_ENV=dev
   ```

   The site is the *Site Parameter* of the site table in the official "Datadog Sites" page (US5: `us5.datadoghq.com`); your own is shown
   in the account menu under *My Preferences*.
4. **Check the connection (no model call, no cost):**

   ```bash
   uv run --env-file .env python -m inquestswarm.observability.datadog
   ```

   Expected: `logs HTTP 202, metrics HTTP 202`. 202 is "accepted for processing" (not "visible yet"). 403 means a wrong key or site.
   Exit code 0 on two 202s, 1 otherwise, 2 when Datadog is not configured.
5. **Import the dashboard.** *Dashboards* → *New Dashboard* (any title) → the **Configure** (cog) icon at the top right → *Import dashboard
   JSON* → paste the whole of `monitoring/datadog/dashboard.json`. The official page warns that the import **overwrites all content of the
   dashboard**, so use a fresh one.
6. **Create the monitor.** The monitor pages read in preparation describe no "import from JSON" in the UI, so use either:

   *(a) by hand:* *Monitors* → *New Monitor* → *Metric*; detection method *Threshold*; query `sum:inquestswarm.tool.errors{service:inquestswarm}`
   with the aggregation *sum*, evaluate over the last 5 minutes; alert threshold `> 0`; name and message from
   `monitoring/datadog/monitor-tool-errors.json`.

   *(b) from the file, with the API* (needs an **application key**: *Organization Settings* → *Application Keys* → *New Key*; put it in `.env`
   as `DD_APP_KEY`; the app itself never reads it). `set -a` exports what `.env` defines to this shell only:

   ```bash
   set -a; . ./.env; set +a
   curl -sS -X POST "https://api.${DD_SITE}/api/v1/monitor/validate" -H "Content-Type: application/json" \
     -H "DD-API-KEY: ${DD_API_KEY}" -H "DD-APPLICATION-KEY: ${DD_APP_KEY}" -d @monitoring/datadog/monitor-tool-errors.json
   curl -sS -X POST "https://api.${DD_SITE}/api/v1/monitor" -H "Content-Type: application/json" \
     -H "DD-API-KEY: ${DD_API_KEY}" -H "DD-APPLICATION-KEY: ${DD_APP_KEY}" -d @monitoring/datadog/monitor-tool-errors.json
   ```

   The first command only validates (`{}` means valid); the second creates it. The endpoint `POST /api/v1/monitor` is in the official
   monitors API reference; the `/validate` path and the `DD-APPLICATION-KEY` header name are from the API reference as I know it and
   were **not** re-read for this document.

## The demonstration that R12 asks for

Spending model calls needs the student's approval of an allowance first (`AGENTS.md`); each run below is about 20 to 30 calls of a free
or cheap model (run 4: 21 calls). Both runs print `Datadog: logs and metrics to us5.datadoghq.com` before and, after the report,
`Datadog: 11 metric series, HTTP 202` (run count, duration and nine tools) and `Datadog logs: N record(s) accepted`.

```bash
# 1. a healthy run: tool.errors = 0 for every tool, the monitor (once created) reads OK
uv run --env-file .env inquestswarm --case INV-1001 --budget 30

# 2. the controlled tool failure (R11): ledger_recognition_shifts fails on every call; the run degrades, the monitor must alert
uv run --env-file .env inquestswarm --case INV-1001 --budget 30 --fault ledger_recognition_shifts
```

Wait one to two minutes (metrics are processed; the monitor evaluates about once a minute, with a 60 s evaluation delay) and look at:

| Where | What to see |
|---|---|
| *Monitors* → the monitor | state **Alert** because `inquestswarm.tool.errors` was > 0 in the last 5 minutes (its graph should show the tool-failure metric, not the budget). After about 5 minutes without a failure it recovers |
| *Dashboards* | runs by status (one `degraded` bar for run 2), duration, tool errors for `ledger_recognition_shifts` |
| *Logs* → Explorer | `service:inquestswarm` (all records), `service:inquestswarm status:error` (the failed tool calls), `@run_id:<run id of the CLI output>` (one run) |
| *Metrics* → Explorer | `inquestswarm.run.count`, `inquestswarm.run.duration_seconds`, `inquestswarm.tool.errors`; check that no tag is a run ID |

Optional checks from the shell (the query endpoint is from the API reference as I know it, not re-read here):

```bash
set -a; . ./.env; set +a
curl -sS -G "https://api.${DD_SITE}/api/v1/query" -H "DD-API-KEY: ${DD_API_KEY}" -H "DD-APPLICATION-KEY: ${DD_APP_KEY}" \
  --data-urlencode "from=$(( $(date +%s) - 3600 ))" --data-urlencode "to=$(date +%s)" \
  --data-urlencode "query=sum:inquestswarm.tool.errors{*} by {tool}.as_count()"
```

For the video: show the failing run's CLI output, the log line `outcome=failed` in Logs Explorer with its `run_id`, the metric, the dashboard and
the monitor page in the **Alert** state with its query visible.

## Verification

| Claim | Level | Evidence |
|---|---|---|
| Three metrics with the documented integer types, count interval, closed tag sets, no run-ID tag | unit | `tests/test_datadog.py` (series, tags, `FORBIDDEN_TAGS`) |
| Log entries carry timestamp, severity, service, run ID; no host name; secrets and the Datadog key removed | unit | entry, severity, secret, exception tests |
| Batching respects 1,000 entries per request; nothing is sent before the run ends; the key is only a header | unit | batching and header tests |
| A failing or unreachable Datadog never changes the result | unit + end-to-end | broken-transport test, rejected-delivery test, CLI test with HTTP 403 (task still passes) |
| The real transport posts JSON with the header and returns the status | integration (local HTTP server on 127.0.0.1) | `test_the_real_transport_posts_json_...` (202, 403), unreachable server returns 0 |
| One failed tool call = one counted error, not three | end-to-end (real CLI, workflow, MCP server and fault injection; scripted model) | `test_a_controlled_tool_failure_is_counted_once_...`, plus the two mutations |
| A cut-off run is `budget_exhausted` with zero tool errors, so R10 cannot trigger the monitor | end-to-end | `test_a_cut_off_run_counts_...` |
| Dashboard has >= 3 panels on our metrics; the monitor queries only the tool-error metric; no run-ID filter or grouping; no secret | unit on the definition files | the last four tests |
| Datadog accepts the logs and metrics; the dashboard JSON imports | **live, student-reported** (run 5: 11 series, 127 records, import succeeded) | `docs/evidence/live-run-20261220-190321-80ad.md` |
| The dashboard and monitor exist in Datadog with the intended queries | **live, exported by the student** (2026-12-21) | `monitoring/datadog/exports/` |
| The monitor triggers on the controlled tool failure | **live, student-observed** (run 6: ALERT at 10:53:27, one tool error) | `docs/evidence/live-run-20261221-105142-8f62.md` |

## Verified in the Datadog UI (student, 2026-12-21)

| Observation | Detail |
|---|---|
| Log Explorer, `service:inquestswarm`, past day | 398 logs: 390 info, 7 warning, 1 error |
| The one `status:error` log | `ledger_recognition_shifts`, `outcome=failed`, controlled fault, `run_id=run-20261221-105142-8f62` |
| Monitor | **Alert** at 10:53:27, **OK** again at 10:58:27 |
| Dashboard | all five widgets with data; 5 runs in the selected day |

Screenshots are kept by the student outside the repository. The saved image of the recovered monitor shows the OK state and
the error peak; the 10:58:27 timestamp itself was read in the UI and is not in a saved image.

## Not verified / open

- Filtering Log Explorer by `@run_id` has not been demonstrated.
- Whether the `status` attribute is mapped to the severity facet with the default pipeline (the official pipelines page lists `status`
  among the attributes Datadog reads as the log's status, and the status remapper accepts the names used here).
- Whether Datadog accepts `monitor-tool-errors.json` as written (the monitor was created by hand, not from the file); the dashboard JSON was accepted by the import.
- Logs are sent after the run; a very long run keeps its records in memory until then (a 30-call run is about 100 records).
- Student-offer terms may change; check the program page when you sign up.

## Interpretations (approved by the student on 2026-12-20)

1. Datadog is **on whenever `DD_API_KEY` and `DD_SITE` are set** (as Langfuse is), off otherwise or with `--no-datadog`.
2. Direct HTTP API instead of the Datadog Agent; batch delivery at the end of each run; the MCP server log is not shipped.
3. The task verdict (`passed`, `failed`, `not_judged`) is a metric tag next to the workflow status, and a process that dies counts as `crashed`.

## Sources read for this document

- Send logs: <https://docs.datadoghq.com/api/latest/logs/send-logs/> (endpoint per site, body fields, 1,000 entries and 5 MB limits, 202)
- Submit metrics: <https://docs.datadoghq.com/api/latest/metrics/submit-metrics/> (v2 series, `type` 0/1/2/3, `interval` for count, timestamp window)
- Log pipelines: <https://docs.datadoghq.com/logs/log_configuration/pipelines/> and the status remapper (default `status` and date attributes)
- Datadog sites: <https://docs.datadoghq.com/getting_started/site/>; API and application keys: <https://docs.datadoghq.com/account_management/api-app-keys/>
- Dashboard import: <https://docs.datadoghq.com/dashboards/configure/>; widgets: <https://docs.datadoghq.com/dashboards/widgets/timeseries/>,
  <https://docs.datadoghq.com/dashboards/widgets/query_value/>; monitors: <https://docs.datadoghq.com/api/latest/monitors/>,
  <https://docs.datadoghq.com/monitors/types/metric/>
- Student offer: <https://studentpack.datadoghq.com/> and <https://education.github.com/pack/offers>
