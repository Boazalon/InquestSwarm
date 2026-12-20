"""Datadog logs and metrics for one investigation run (R12), sent straight to the Datadog HTTP API.

No Datadog Agent and no new dependency: the standard library posts JSON to the two intake endpoints, so the setup is an API key and a
site and nothing else to install. The price is that this is batch delivery at the end of the run, not a live stream (see
``docs/datadog.md``). Everything is behind ``Datadog``, a null object like the Langfuse ``Tracer``: a run without keys behaves exactly
as before, and a failing Datadog never changes the outcome of an investigation.

What is sent

* **Logs** (``POST https://http-intake.logs.<site>/api/v2/logs``): every record of the ``inquestswarm`` logger tree of this process, one JSON
  object each with ``timestamp``, ``status`` (the severity), ``service``, ``run_id``, ``logger``, ``message`` and the ``event`` / ``tool`` /
  ``outcome`` pairs found in the message. The MCP server process writes its own file log and is not shipped: it repeats what the client
  logs about every tool call.
* **Metrics** (``POST https://api.<site>/api/v2/series``), three of them, all tagged with low-cardinality values only:

  ====================================  =====  =====================================================
  ``inquestswarm.run.count``            count  one per run; tags ``status``, ``outcome``, ``verdict``, ``case``
  ``inquestswarm.run.duration_seconds`` gauge  wall time of the run; tags ``status``, ``case``
  ``inquestswarm.tool.errors``          count  failed MCP tool calls of the run, per ``tool`` (0 for a healthy tool)
  ====================================  =====  =====================================================

**The run ID is never a metric tag.** A tag value that is different for every run makes a new time series per run (the cost and the
limit of custom metrics are counted in series). The run ID is a *log attribute*, where it is searchable and free to vary; the tags are
chosen from sets that stay small (a handful of statuses, outcomes, verdicts, cases and tools). ``FORBIDDEN_TAGS`` and a test enforce it.

Secrets: the API key is sent only in the ``DD-API-KEY`` header, never logged, and every message goes through ``Redactor`` first (which
also removes the exact key value, because the variable name says ``api_key``). The machine's host name is **not** sent: it often holds
the owner's name.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from inquestswarm.observability.redact import Redactor

logger = logging.getLogger("inquestswarm.observability.datadog")

SERVICE = "inquestswarm"
METRIC_RUNS = "inquestswarm.run.count"
METRIC_DURATION = "inquestswarm.run.duration_seconds"
METRIC_TOOL_ERRORS = "inquestswarm.tool.errors"
METRICS = (METRIC_RUNS, METRIC_DURATION, METRIC_TOOL_ERRORS)
METRIC_TAG_KEYS = ("service", "env", "status", "outcome", "verdict", "case", "tool")
FORBIDDEN_TAGS = ("run_id", "run", "trace_id", "evidence_id", "task_id", "finding_id")  # unbounded or per-run values

COUNT, GAUGE = 1, 3  # the integer ``type`` of the v2 series endpoint
COUNT_INTERVAL_S = 10  # required for a count; each point counts the events of that many seconds
MAX_LOGS_PER_REQUEST = 1000  # intake limits: 1,000 entries and 5 MB per request; stay far below the size limit
MAX_LOG_BYTES = 3_000_000
TIMEOUT_S = 10.0

# Only Datadog hosts: the API key travels to whatever host this names, so a typo or a hostile value must not get through.
_SITE = re.compile(r"^([a-z0-9-]+\.)?(datadoghq\.(com|eu)|ddog-gov\.com)$")
_PAIR = re.compile(r"\b(event|tool|outcome)=('?)([A-Za-z0-9_.:-]+)\2")
_LEVELS = {logging.DEBUG: "debug", logging.INFO: "info", logging.WARNING: "warning", logging.ERROR: "error",
           logging.CRITICAL: "critical"}

Transport = Callable[[str, bytes, Mapping[str, str]], int]


def post_json(url: str, body: bytes, headers: Mapping[str, str]) -> int:
    """POST and return the HTTP status, or 0 when the request never got an answer. Never raises."""
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:  # noqa: S310 - https URL built from a validated site
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except Exception as exc:  # DNS, TLS, timeout: the reason goes to the log; the headers (and the key) never do
        logger.warning("datadog request failed (%s) for %s", type(exc).__name__, url.split("?")[0])
        return 0


@dataclass(frozen=True)
class DatadogConfig:
    api_key: str
    site: str  # e.g. us5.datadoghq.com (student accounts are created in US5)
    env: str = "dev"

    @property
    def logs_url(self) -> str:
        return f"https://http-intake.logs.{self.site}/api/v2/logs"

    @property
    def series_url(self) -> str:
        return f"https://api.{self.site}/api/v2/series"

    @property
    def headers(self) -> dict[str, str]:
        return {"DD-API-KEY": self.api_key, "Content-Type": "application/json", "Accept": "application/json"}

    @property
    def tags(self) -> list[str]:
        return [f"service:{SERVICE}", f"env:{self.env}"]


class RunSummary(Protocol):
    """The part of an ``InvestigationResult`` the metrics need (kept narrow so tests can use a plain object)."""

    status: str
    case_id: str
    elapsed_s: float
    answer: dict[str, Any] | None
    tool_errors: Mapping[str, int]


@dataclass(frozen=True)
class CrashSummary:
    case_id: str
    elapsed_s: float
    status: str = "crashed"
    answer: dict[str, Any] | None = None
    tool_errors: Mapping[str, int] = field(default_factory=dict)


def _tag(value: Any) -> str:
    """A Datadog-safe tag value: lower case, letters, digits, ``_ - . /``; anything else becomes ``_``."""
    return re.sub(r"[^a-z0-9_./-]", "_", str(value).lower())[:80] or "none"


def build_series(summary: RunSummary, verdict: str, *, env: str, now: float | None = None) -> list[dict[str, Any]]:
    """The metric series of one finished run. Pure: no clock, no network (``now`` is injectable)."""
    ts = int(time.time() if now is None else now)
    base = [f"service:{SERVICE}", f"env:{env}"]
    case, status = f"case:{_tag(summary.case_id)}", f"status:{_tag(summary.status)}"
    outcome = _tag((summary.answer or {}).get("outcome") or "none")
    series: list[dict[str, Any]] = [
        {"metric": METRIC_RUNS, "type": COUNT, "interval": COUNT_INTERVAL_S, "points": [{"timestamp": ts, "value": 1}],
         "tags": [*base, status, f"outcome:{outcome}", f"verdict:{_tag(verdict)}", case]},
        {"metric": METRIC_DURATION, "type": GAUGE, "points": [{"timestamp": ts, "value": round(float(summary.elapsed_s), 3)}],
         "tags": [*base, status, case]},
    ]
    for tool, errors in sorted(summary.tool_errors.items()):  # 0 is sent too: a healthy tool is data, and the monitor recovers on it
        series.append({"metric": METRIC_TOOL_ERRORS, "type": COUNT, "interval": COUNT_INTERVAL_S,
                       "points": [{"timestamp": ts, "value": int(errors)}], "tags": [*base, f"tool:{_tag(tool)}"]})
    return series


def build_log_entry(record: logging.LogRecord, *, run_id: str, config: DatadogConfig, redactor: Redactor) -> dict[str, Any]:
    message = redactor.text(record.getMessage())
    entry: dict[str, Any] = {
        "ddsource": "python", "ddtags": ",".join(config.tags), "service": SERVICE, "env": config.env,
        "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
        "status": _LEVELS.get(record.levelno, "info"), "logger": record.name, "run_id": run_id, "message": message,
    }
    for key, _quote, value in _PAIR.findall(message):
        entry.setdefault(key, value)
    if record.exc_info and record.exc_info[1] is not None:
        entry["error.kind"] = type(record.exc_info[1]).__name__
        entry["error.message"] = redactor.text(str(record.exc_info[1]))
    return entry


class DatadogLogHandler(logging.Handler):
    """Collects the run's log records and posts them in as few requests as the intake limits allow.

    Records are buffered and sent by ``flush`` (the CLI calls it when the run is over), so logging never waits for the network.
    A record from this module's own logger is not collected: a delivery failure must not feed the delivery.
    """

    def __init__(self, config: DatadogConfig, run_id: str, transport: Transport, redactor: Redactor) -> None:
        super().__init__(level=logging.INFO)
        self.config, self.run_id, self.transport, self.redactor = config, run_id, transport, redactor
        self._buffer: list[dict[str, Any]] = []
        self.sent = 0
        self.statuses: list[int] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == logger.name:
            return
        try:
            self._buffer.append(build_log_entry(record, run_id=self.run_id, config=self.config, redactor=self.redactor))
        except Exception:  # a record that cannot be shaped must not break the run
            self.handleError(record)

    def flush(self) -> None:
        self.acquire()
        try:
            pending, self._buffer = self._buffer, []
        finally:
            self.release()
        batch: list[dict[str, Any]] = []
        size = 0
        for entry in pending:
            encoded = len(json.dumps(entry))
            if batch and (len(batch) >= MAX_LOGS_PER_REQUEST or size + encoded > MAX_LOG_BYTES):
                self._send(batch)
                batch, size = [], 0
            batch.append(entry)
            size += encoded
        if batch:
            self._send(batch)

    def _send(self, batch: list[dict[str, Any]]) -> None:
        status = self.transport(self.config.logs_url, json.dumps(batch).encode(), self.config.headers)
        self.statuses.append(status)
        if status == 202:
            self.sent += len(batch)
        else:
            logger.warning("datadog logs not accepted: HTTP %s for %d entries", status, len(batch))

    def close(self) -> None:
        try:
            self.flush()
        finally:
            super().close()


class Datadog:
    """The no-op Datadog and the interface of every Datadog."""

    enabled = False
    description = "off"

    def log_handler(self, run_id: str) -> logging.Handler | None:
        return None

    def finish_logs(self, handler: logging.Handler) -> str:
        return "Datadog: off"

    def publish_run(self, summary: RunSummary, verdict: str) -> str:
        return "Datadog: off"

    def publish_crash(self, case_id: str, elapsed_s: float) -> str:
        return "Datadog: off"


class DatadogClient(Datadog):
    enabled = True

    def __init__(self, config: DatadogConfig, *, transport: Transport = post_json, redactor: Redactor | None = None) -> None:
        self.config, self.transport = config, transport
        self.redactor = redactor or Redactor([config.api_key])
        self.description = f"logs and metrics to {config.site} (service {SERVICE}, env {config.env})"

    def log_handler(self, run_id: str) -> logging.Handler:
        return DatadogLogHandler(self.config, run_id, self.transport, self.redactor)

    def finish_logs(self, handler: logging.Handler) -> str:
        """Post what the handler collected and report it in one line; never raises."""
        try:
            handler.close()
            if isinstance(handler, DatadogLogHandler):
                ok = handler.sent
                return f"Datadog logs: {ok} record(s) accepted" + ("" if ok else f" (HTTP {handler.statuses or 'nothing to send'})")
        except Exception as exc:
            logger.warning("datadog logs failed: %s", type(exc).__name__)
            return f"Datadog: logs failed ({type(exc).__name__})"
        return "Datadog logs: closed"

    def _post_series(self, series: list[dict[str, Any]]) -> str:
        status = self.transport(self.config.series_url, json.dumps({"series": series}).encode(), self.config.headers)
        if status != 202:
            logger.warning("datadog metrics not accepted: HTTP %s for %d series", status, len(series))
        return f"{len(series)} metric series, HTTP {status or 'no answer'}"

    def publish_run(self, summary: RunSummary, verdict: str) -> str:
        """Send the metrics of a finished run; never raises. Returns one line for the CLI."""
        try:
            return "Datadog: " + self._post_series(build_series(summary, verdict, env=self.config.env))
        except Exception as exc:
            logger.warning("datadog metrics failed: %s", type(exc).__name__)
            return f"Datadog: metrics failed ({type(exc).__name__})"

    def publish_crash(self, case_id: str, elapsed_s: float) -> str:
        """A run that died before it produced a result still counts, with the final status ``crashed``."""
        return self.publish_run(CrashSummary(case_id=case_id, elapsed_s=elapsed_s), "not_judged")


def build_datadog(env: Mapping[str, str], *, disabled: bool = False, transport: Transport = post_json) -> Datadog:
    """Datadog when ``DD_API_KEY`` and ``DD_SITE`` are set, otherwise the no-op object (never an error: monitoring is optional to run)."""
    if disabled:
        off = Datadog()
        off.description = "off (disabled by option)"
        return off
    key, site = env.get("DD_API_KEY", "").strip(), env.get("DD_SITE", "").strip().lower()
    if not (key and site):
        off = Datadog()
        off.description = "off (DD_API_KEY and DD_SITE are not both set)"
        return off
    if not _SITE.match(site):
        off = Datadog()
        off.description = f"off (DD_SITE {site!r} is not a Datadog site such as us5.datadoghq.com)"
        return off
    config = DatadogConfig(api_key=key, site=site, env=env.get("DD_ENV", "").strip() or "dev")
    return DatadogClient(config, transport=transport, redactor=Redactor.from_env(env, extra=[key]))


def main(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None, transport: Transport = post_json) -> int:
    """``python -m inquestswarm.observability.datadog``: send one test log and one test metric, to check keys and site. No model call."""
    import os
    import sys

    env = os.environ if env is None else env
    client = build_datadog(env, transport=transport)
    if not isinstance(client, DatadogClient):
        print(f"Datadog {client.description}", file=sys.stderr)
        return 2
    run_id = "datadog-check"
    handler = client.log_handler(run_id)
    record = logging.LogRecord("inquestswarm.check", logging.INFO, __file__, 0,
                               "run_id=%s event=datadog_check outcome=ok connectivity test", (run_id,), None)
    assert isinstance(handler, DatadogLogHandler)
    handler.emit(record)
    handler.flush()
    ts = int(time.time())
    series = [{"metric": "inquestswarm.check.ping", "type": GAUGE, "points": [{"timestamp": ts, "value": 1}],
               "tags": [f"service:{SERVICE}", f"env:{client.config.env}"]}]
    metrics_status = client.transport(client.config.series_url, json.dumps({"series": series}).encode(), client.config.headers)
    logs_status = handler.statuses[-1] if handler.statuses else 0
    print(f"site {client.config.site}: logs HTTP {logs_status or 'no answer'}, metrics HTTP {metrics_status or 'no answer'} "
          "(202 means accepted; 403 usually means a wrong key or the wrong site)")
    return 0 if logs_status == 202 and metrics_status == 202 else 1


if __name__ == "__main__":
    raise SystemExit(main())
