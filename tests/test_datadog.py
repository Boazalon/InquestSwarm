"""Datadog logs, metrics, dashboard and monitor definitions (R12), offline.

Levels, stated so that nothing here is read as more than it is:

* unit: the metric series, the log entries, the site check, the definition files;
* integration: the real ``post_json`` transport against a throw-away HTTP server on 127.0.0.1;
* end-to-end: the real CLI, workflow and MCP server with controlled model responses and a recording transport in place of Datadog.

None of it proves that Datadog accepts the payloads, that the dashboard imports or that the monitor triggers: that needs the student's
account (``docs/datadog.md``, "Verification").
"""

from __future__ import annotations

import io
import json
import logging
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from conftest import FAKE_KEY
from scripted_agents import ScriptedAgents

from inquestswarm.evaluation.cli import main as cli_main
from inquestswarm.llm import ModelGateway
from inquestswarm.observability import build_datadog
from inquestswarm.observability import datadog as dd
from inquestswarm.observability.redact import Redactor
from inquestswarm.synthetic.generate import generate

REAL_CONNECT = socket.socket.connect  # captured before the offline guard replaces it
ROOT = Path(__file__).resolve().parent.parent
DD_KEY = "d0d0cafe" * 4  # 32 hex characters, the shape of a real key; not one
ENV = {"DD_API_KEY": DD_KEY, "DD_SITE": "us5.datadoghq.com"}
RUN_ID_SHAPE = re.compile(r"run-\d{8}-\d{6}-[0-9a-f]{4}")


class Recorder:
    """A transport that records every request and answers 202."""

    def __init__(self, status: int = 202) -> None:
        self.status, self.requests = status, []

    def __call__(self, url, body, headers):
        self.requests.append((url, json.loads(body), dict(headers)))
        return self.status

    def logs(self):
        return [e for url, body, _ in self.requests if url.endswith("/api/v2/logs") for e in body]

    def series(self):
        return [s for url, body, _ in self.requests if url.endswith("/api/v2/series") for s in body["series"]]


class Summary:
    def __init__(self, status="degraded", outcome="insufficient_evidence", tool_errors=None, elapsed_s=12.3456, case_id="INV-1001"):
        self.status, self.case_id, self.elapsed_s = status, case_id, elapsed_s
        self.answer = {"outcome": outcome} if outcome else None
        self.tool_errors = {"get_case": 0, "ledger_recognition_shifts": 2} if tool_errors is None else tool_errors


def tags_of(series):
    return dict(t.split(":", 1) for t in series["tags"])


# --- configuration ---------------------------------------------------------------------------------------------------------------

def test_datadog_is_off_without_both_values_and_never_an_error():
    assert not build_datadog({}).enabled and "not both set" in build_datadog({"DD_API_KEY": "x"}).description
    assert "not both set" in build_datadog({"DD_SITE": "us5.datadoghq.com"}).description
    assert build_datadog(ENV, disabled=True).description == "off (disabled by option)"
    client = build_datadog({**ENV, "DD_ENV": "demo"})
    assert client.enabled and client.config.env == "demo" and client.config.logs_url == \
        "https://http-intake.logs.us5.datadoghq.com/api/v2/logs"
    assert client.config.series_url == "https://api.us5.datadoghq.com/api/v2/series"


@pytest.mark.parametrize("site", ["evil.example.com", "datadoghq.com.evil.io", "us5.datadoghq.com/x", "http://us5.datadoghq.com",
                                  "datadoghq.com:443", "a b.datadoghq.com", "localhost"])
def test_the_key_is_never_sent_to_a_host_that_is_not_a_datadog_site(site):
    client = build_datadog({"DD_API_KEY": DD_KEY, "DD_SITE": site})
    assert not client.enabled and "not a Datadog site" in client.description
    assert DD_KEY not in client.description


@pytest.mark.parametrize("site", ["datadoghq.com", "datadoghq.eu", "us3.datadoghq.com", "us5.datadoghq.com", "ap1.datadoghq.com",
                                  "ddog-gov.com"])
def test_the_documented_sites_are_accepted(site):
    assert build_datadog({"DD_API_KEY": DD_KEY, "DD_SITE": site}).enabled


# --- metrics ---------------------------------------------------------------------------------------------------------------------

def test_a_run_becomes_three_metrics_with_the_documented_types():
    series = dd.build_series(Summary(), "failed", env="dev", now=1_700_000_000.9)
    by_name = {}
    for s in series:
        by_name.setdefault(s["metric"], []).append(s)
    assert set(by_name) == set(dd.METRICS)
    (runs,), (duration,) = by_name[dd.METRIC_RUNS], by_name[dd.METRIC_DURATION]
    assert runs["type"] == dd.COUNT == 1 and runs["interval"] == dd.COUNT_INTERVAL_S and runs["points"] == [{"timestamp": 1_700_000_000, "value": 1}]
    assert duration["type"] == dd.GAUGE == 3 and "interval" not in duration and duration["points"][0]["value"] == 12.346
    assert tags_of(runs) == {"service": "inquestswarm", "env": "dev", "status": "degraded", "outcome": "insufficient_evidence",
                             "verdict": "failed", "case": "inv-1001"}
    assert tags_of(duration) == {"service": "inquestswarm", "env": "dev", "status": "degraded", "case": "inv-1001"}


def test_tool_errors_are_one_series_per_tool_and_a_healthy_tool_reports_zero():
    errors = {s["metric"]: s for s in dd.build_series(Summary(), "failed", env="dev")}  # last one wins; check both tools below
    series = [s for s in dd.build_series(Summary(), "failed", env="dev") if s["metric"] == dd.METRIC_TOOL_ERRORS]
    assert {tags_of(s)["tool"]: s["points"][0]["value"] for s in series} == {"get_case": 0, "ledger_recognition_shifts": 2}
    assert all(s["type"] == dd.COUNT and s["interval"] for s in series) and errors


def test_a_run_without_an_answer_has_the_outcome_none():
    runs = [s for s in dd.build_series(Summary("budget_exhausted", None, {}), "not_judged", env="dev") if s["metric"] == dd.METRIC_RUNS]
    assert tags_of(runs[0])["outcome"] == "none" and tags_of(runs[0])["status"] == "budget_exhausted"


def test_the_run_id_is_never_a_metric_tag_and_tag_keys_stay_in_a_small_closed_set():
    summary = Summary(case_id="run-20261220-182422-638c")  # even a run ID that leaks into a field must not look like a free-form tag key
    for s in dd.build_series(summary, "passed", env="dev"):
        keys = {t.split(":", 1)[0] for t in s["tags"]}
        assert keys <= set(dd.METRIC_TAG_KEYS) and not keys & set(dd.FORBIDDEN_TAGS)
        assert not any("run_id" in t for t in s["tags"])
    crash = dd.CrashSummary(case_id="INV-1001", elapsed_s=1.0)
    assert all(not any("run_id" in t for t in s["tags"]) for s in dd.build_series(crash, "not_judged", env="dev"))


def test_tag_values_are_made_safe_for_datadog():
    assert dd._tag("Needs Review!") == "needs_review_" and dd._tag("") == "none" and len(dd._tag("x" * 500)) == 80


# --- logs ------------------------------------------------------------------------------------------------------------------------

def record(msg, level=logging.INFO, name="inquestswarm.workflow", *args, exc_info=None):
    return logging.LogRecord(name, level, __file__, 1, msg, args, exc_info)


def test_a_log_entry_has_timestamp_severity_service_and_run_id():
    config = dd.DatadogConfig(DD_KEY, "us5.datadoghq.com", "dev")
    entry = dd.build_log_entry(record("run_id=run-1 event=tool_failed agent=finance tool='get_case' reason=boom", logging.WARNING),
                               run_id="run-1", config=config, redactor=Redactor([DD_KEY]))
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00", entry["timestamp"])
    assert entry["status"] == "warning" and entry["service"] == "inquestswarm" and entry["run_id"] == "run-1"
    assert entry["event"] == "tool_failed" and entry["tool"] == "get_case" and entry["env"] == "dev"
    assert entry["ddtags"] == "service:inquestswarm,env:dev" and entry["logger"] == "inquestswarm.workflow"
    assert "hostname" not in entry and "host" not in entry, "the machine name often contains the owner's name"


@pytest.mark.parametrize(("level", "status"), [(logging.DEBUG, "debug"), (logging.INFO, "info"), (logging.WARNING, "warning"),
                                               (logging.ERROR, "error"), (logging.CRITICAL, "critical")])
def test_severity_names_are_the_ones_datadog_recognises(level, status):
    entry = dd.build_log_entry(record("m", level), run_id="r", config=dd.DatadogConfig("k", "datadoghq.com"), redactor=Redactor())
    assert entry["status"] == status


def test_secrets_never_reach_a_log_entry_not_even_the_datadog_key_itself():
    config = dd.DatadogConfig(DD_KEY, "us5.datadoghq.com")
    msg = f"call failed key={DD_KEY} auth=Bearer abcdefghijklmnop key2=sk-or-v1-abcdefghijklmnop"
    entry = dd.build_log_entry(record(msg), run_id="r", config=config, redactor=build_datadog(ENV).redactor)
    text = json.dumps(entry)
    assert DD_KEY not in text and "abcdefghijklmnop" not in text and text.count("[REDACTED]") == 3


def test_the_redactor_also_knows_an_application_key_by_the_name_of_its_variable():
    secret = "0123456789abcdef0123456789abcdef01234567"
    assert Redactor.from_env({"DD_APP_KEY": secret}).text(f"x {secret} y") == "x [REDACTED] y"


def test_an_exception_adds_its_kind_and_a_redacted_message():
    try:
        raise ValueError(f"bad {DD_KEY}")
    except ValueError as exc:
        rec = record("failed", logging.ERROR, exc_info=(type(exc), exc, exc.__traceback__))
    entry = dd.build_log_entry(rec, run_id="r", config=dd.DatadogConfig(DD_KEY, "datadoghq.com"), redactor=Redactor([DD_KEY]))
    assert entry["error.kind"] == "ValueError" and DD_KEY not in json.dumps(entry)


def test_the_handler_sends_nothing_until_it_is_flushed_and_the_key_only_travels_in_the_header():
    recorder = Recorder()
    handler = build_datadog(ENV, transport=recorder).log_handler("run-1")
    handler.emit(record("run_id=run-1 event=run_start"))
    assert recorder.requests == []
    handler.flush()
    (url, body, headers), = recorder.requests
    assert url.endswith("/api/v2/logs") and headers["DD-API-KEY"] == DD_KEY and len(body) == 1
    assert DD_KEY not in json.dumps(body) and handler.sent == 1
    handler.flush()
    assert len(recorder.requests) == 1, "an empty buffer is not posted"


def test_a_long_run_is_split_to_respect_the_intake_limit_of_1000_entries():
    recorder = Recorder()
    handler = build_datadog(ENV, transport=recorder).log_handler("run-1")
    for i in range(2_050):
        handler.emit(record(f"run_id=run-1 n={i}"))
    handler.close()
    assert [len(body) for _, body, _ in recorder.requests] == [1000, 1000, 50] and handler.sent == 2_050


def test_a_rejected_delivery_is_remembered_and_never_raises():
    recorder = Recorder(status=403)
    client = build_datadog(ENV, transport=recorder)
    handler = client.log_handler("run-1")
    handler.emit(record("m"))
    assert "HTTP [403]" in client.finish_logs(handler) and handler.sent == 0
    assert "HTTP 403" in client.publish_run(Summary(), "failed")


def test_the_handlers_own_delivery_warnings_are_not_fed_back_into_the_delivery():
    recorder = Recorder(status=500)
    handler = build_datadog(ENV, transport=recorder).log_handler("run-1")
    root = logging.getLogger("inquestswarm")
    root.addHandler(handler)
    try:
        logging.getLogger("inquestswarm.workflow").warning("one")
        handler.flush()  # the failed delivery logs a warning through the same logger tree
        handler.flush()
    finally:
        root.removeHandler(handler)
    assert len(recorder.requests) == 1 and [e["message"] for e in recorder.logs()] == ["one"]


def test_a_broken_transport_never_changes_the_run():
    def explode(*_):
        raise RuntimeError("network on fire")

    client = build_datadog(ENV, transport=explode)
    assert "metrics failed (RuntimeError)" in client.publish_run(Summary(), "passed")
    handler = client.log_handler("r")
    handler.emit(record("m"))
    assert "logs failed (RuntimeError)" in client.finish_logs(handler)


def test_a_crashed_run_still_counts_with_the_final_status_crashed():
    recorder = Recorder()
    build_datadog(ENV, transport=recorder).publish_crash("INV-1001", 3.2)
    runs = [s for s in recorder.series() if s["metric"] == dd.METRIC_RUNS]
    assert len(runs) == 1 and tags_of(runs[0])["status"] == "crashed" and tags_of(runs[0])["verdict"] == "not_judged"


# --- integration: the real transport against a local server -------------------------------------------------------------------------

class _Server:
    def __init__(self, status: int) -> None:
        received = self.received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - the name http.server looks for
                received.append((self.path, dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_):
                return None

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/api/v2/logs"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def allow_localhost(monkeypatch):
    def connect(self, address, *args):
        if address[0] != "127.0.0.1":
            raise ConnectionRefusedError(f"network blocked in offline tests: {address!r}")
        return REAL_CONNECT(self, address, *args)

    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.mark.parametrize("status", [202, 403])
def test_the_real_transport_posts_json_with_the_headers_and_returns_the_status(allow_localhost, status):
    server = _Server(status)
    try:
        got = dd.post_json(server.url, b'[{"message":"hi"}]', dd.DatadogConfig(DD_KEY, "datadoghq.com").headers)
    finally:
        server.close()
    path, raw_headers, body = server.received[0]
    headers = {k.lower(): v for k, v in raw_headers.items()}  # HTTP header names are case-insensitive; urllib writes "Dd-api-key"
    assert got == status and path == "/api/v2/logs" and body == b'[{"message":"hi"}]'
    assert headers["dd-api-key"] == DD_KEY and headers["content-type"] == "application/json"


def test_an_unreachable_server_is_status_zero_and_the_key_stays_out_of_the_log(allow_localhost, caplog):
    caplog.set_level(logging.INFO)
    server = _Server(202)
    url = server.url
    server.close()  # nothing listens any more
    assert dd.post_json(url, b"[]", dd.DatadogConfig(DD_KEY, "datadoghq.com").headers) == 0
    assert DD_KEY not in caplog.text


# --- end to end: the CLI with a recording transport ---------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def db(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("dd") / "inquest.db"
    generate(path, path.with_suffix(".json"))
    return path


def run_cli(db, tmp_path, argv, fake_provider, recorder, env=ENV):
    out = io.StringIO()

    def factory(budget, model):
        provider = fake_provider(ScriptedAgents())
        return ModelGateway(budget, model=model, api_key=FAKE_KEY, base_url="http://fake.test/v1", http_client=provider.sync_client(),
                            async_http_client=provider.async_client(), sleep=lambda _s: None, backoff_s=0)

    code = cli_main([*argv, "--db", str(db), "--log-dir", str(tmp_path / "logs")], gateway_factory=factory, out=out, env=env,
                    datadog=build_datadog(env, disabled="--no-datadog" in argv, transport=recorder))
    text = out.getvalue()
    return code, text, RUN_ID_SHAPE.search(text).group(0)


def test_a_clean_run_sends_structured_logs_and_metrics_with_the_same_run_id(db, tmp_path, fake_provider):
    recorder = Recorder()
    code, text, run_id = run_cli(db, tmp_path, ["--case", "INV-1002"], fake_provider, recorder)
    assert code == 0 and "Datadog: logs and metrics to us5.datadoghq.com" in text and "Datadog logs:" in text
    logs = recorder.logs()
    assert len(logs) > 20 and {e["run_id"] for e in logs} == {run_id}
    assert all(e["service"] == "inquestswarm" and e["timestamp"] and e["status"] in {"info", "warning", "error"} for e in logs)
    assert {"event=run_start", "event=run_end"} <= {m for e in logs for m in re.findall(r"event=\w+", e["message"])}
    assert not any(e["logger"] == "inquestswarm.mcp_server" for e in logs), "the server process log is not shipped"
    assert DD_KEY not in json.dumps(recorder.requests[0][1]) and all(h["DD-API-KEY"] == DD_KEY for _, _, h in recorder.requests)
    runs = [s for s in recorder.series() if s["metric"] == dd.METRIC_RUNS]
    assert len(runs) == 1 and tags_of(runs[0])["status"] in {"completed", "degraded"} and tags_of(runs[0])["verdict"] == "passed"
    assert [s["points"][0]["value"] for s in recorder.series() if s["metric"] == dd.METRIC_DURATION][0] > 0
    assert {s["points"][0]["value"] for s in recorder.series() if s["metric"] == dd.METRIC_TOOL_ERRORS} == {0}
    assert all(run_id not in t for s in recorder.series() for t in s["tags"]), "the run ID is a log attribute, never a metric tag"


def test_a_controlled_tool_failure_is_counted_once_per_failed_call_not_once_per_log_line(db, tmp_path, fake_provider, caplog):
    recorder = Recorder()
    code, text, run_id = run_cli(db, tmp_path, ["--case", "INV-1001", "--fault", "ledger_recognition_shifts"], fake_provider, recorder)
    assert code == 1 and "TOOL FAILED ledger_recognition_shifts" in text
    errors = {tags_of(s)["tool"]: s["points"][0]["value"] for s in recorder.series() if s["metric"] == dd.METRIC_TOOL_ERRORS}
    failed = errors["ledger_recognition_shifts"]
    assert failed >= 1 and sum(v for t, v in errors.items() if t != "ledger_recognition_shifts") == 0
    # The same failure is written three times: by the server (fault_injected), by the client (outcome=failed), and as a workflow event.
    logs = recorder.logs()
    client_lines = [e for e in logs if e["logger"] == "inquestswarm.mcp_client" and e.get("outcome") == "failed"]
    workflow_events = [e for e in logs if e.get("event") == "tool_failed" and e.get("tool") == "ledger_recognition_shifts"]
    server_lines = (tmp_path / "logs" / f"{run_id}.server.log").read_text().count("outcome=fault_injected")
    assert len(client_lines) == failed == len(workflow_events) == server_lines
    assert len(client_lines) + len(workflow_events) + server_lines == 3 * failed, "summing the log lines would triple the count"
    assert any(e["status"] == "error" for e in client_lines), "a failed tool call is an error-severity record"
    runs = [s for s in recorder.series() if s["metric"] == dd.METRIC_RUNS]
    assert tags_of(runs[0])["status"] == "degraded" and tags_of(runs[0])["verdict"] == "failed"


def test_tool_errors_equal_the_failed_calls_the_toolbox_saw(db, tmp_path, fake_provider):
    recorder = Recorder()
    run_cli(db, tmp_path, ["--case", "INV-1001", "--fault", "ledger_recognition_shifts"], fake_provider, recorder)
    sent = sum(s["points"][0]["value"] for s in recorder.series() if s["metric"] == dd.METRIC_TOOL_ERRORS)
    assert sent == len([e for e in recorder.logs() if e["logger"] == "inquestswarm.mcp_client" and e.get("outcome") == "failed"]) > 0


def test_a_cut_off_run_counts_as_budget_exhausted_with_no_tool_errors(db, tmp_path, fake_provider):
    recorder = Recorder()
    code, _, _ = run_cli(db, tmp_path, ["--case", "INV-1001", "--budget", "4"], fake_provider, recorder)
    runs = [s for s in recorder.series() if s["metric"] == dd.METRIC_RUNS]
    assert code == 3 and tags_of(runs[0])["status"] == "budget_exhausted" and tags_of(runs[0])["outcome"] == "none"
    assert tags_of(runs[0])["verdict"] == "not_judged"
    assert all(s["points"][0]["value"] == 0 for s in recorder.series() if s["metric"] == dd.METRIC_TOOL_ERRORS)


def test_no_datadog_and_missing_keys_send_nothing(db, tmp_path, fake_provider):
    for argv, env in ((["--case", "INV-1002", "--no-datadog"], ENV), (["--case", "INV-1002"], {})):
        recorder = Recorder()
        code, text, _ = run_cli(db, tmp_path, argv, fake_provider, recorder, env=env)
        assert code == 0 and recorder.requests == [] and "Datadog: off" in text


def test_a_failing_datadog_does_not_change_the_result_of_the_investigation(db, tmp_path, fake_provider):
    code, text, _ = run_cli(db, tmp_path, ["--case", "INV-1002"], fake_provider, Recorder(status=403))
    assert code == 0 and "TASK SUCCESS: PASSED" in text and "HTTP 403" in text


def test_the_connectivity_check_sends_one_log_and_one_metric_and_reports_both(capsys):
    recorder = Recorder()
    assert dd.main(env=ENV, transport=recorder) == 0
    assert len(recorder.logs()) == 1 and [s["metric"] for s in recorder.series()] == ["inquestswarm.check.ping"]
    assert "logs HTTP 202, metrics HTTP 202" in capsys.readouterr().out
    assert dd.main(env=ENV, transport=Recorder(status=403)) == 1
    assert dd.main(env={}, transport=recorder) == 2


# --- dashboard and monitor definitions ----------------------------------------------------------------------------------------------

DEFINITIONS = ROOT / "monitoring" / "datadog"
METRIC_QUERY = re.compile(r"(?:sum|avg|min|max):([a-z_.]+)\{([^}]*)\}")


def dashboard():
    return json.loads((DEFINITIONS / "dashboard.json").read_text())


def monitor():
    return json.loads((DEFINITIONS / "monitor-tool-errors.json").read_text())


def all_queries(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "query" and isinstance(value, str):
                yield value
            else:
                yield from all_queries(value)
    elif isinstance(node, list):
        for item in node:
            yield from all_queries(item)


def test_the_dashboard_has_at_least_three_panels_each_on_one_of_our_metrics():
    board = dashboard()
    assert board["layout_type"] == "ordered" and board["title"]
    widgets = [w["definition"] for w in board["widgets"]]
    assert len(widgets) >= 3 and {w["type"] for w in widgets} <= {"timeseries", "query_value"}
    assert all(w["title"] and w["requests"] for w in widgets)
    for w in widgets:
        for request in w["requests"]:
            assert request["queries"] and request["formulas"] and request["response_format"] in {"timeseries", "scalar"}
            assert {q["name"] for q in request["queries"]} >= {f["formula"] for f in request["formulas"]}
    queried = {m.group(1) for q in all_queries(board) for m in METRIC_QUERY.finditer(q)}
    assert queried == set(dd.METRICS), "every panel reads a metric the code sends, and every metric is shown"
    titles = " ".join(w["title"].lower() for w in widgets)
    assert "status" in titles and "duration" in titles and "tool error" in titles  # the three things R12 asks to see


def test_no_definition_filters_or_groups_by_the_run_id_or_any_unbounded_tag():
    for query in [*all_queries(dashboard()), *all_queries(monitor())]:
        for _name, scope in METRIC_QUERY.findall(query):
            assert not any(bad in scope for bad in dd.FORBIDDEN_TAGS), query
        grouped = re.findall(r"by \{([^}]*)\}", query)
        assert all(set(g.split(",")) <= set(dd.METRIC_TAG_KEYS) for g in grouped), query
        assert "run_id" not in query
    assert "run_id" not in json.dumps(dashboard()["template_variables"])


def test_the_monitor_alerts_on_failed_tool_calls_and_not_on_the_budget():
    m = monitor()
    assert m["type"] == "query alert" and m["name"] and m["message"]
    assert m["query"] == "sum(last_5m):sum:inquestswarm.tool.errors{service:inquestswarm}.as_count() > 0"
    assert m["options"]["thresholds"] == {"critical": 0} and m["options"]["notify_no_data"] is False
    assert "budget" not in m["query"] and dd.METRIC_TOOL_ERRORS in m["query"]
    assert "{{#is_alert}}" in m["message"] and "{{#is_recovery}}" in m["message"]
    threshold = int(m["query"].rsplit(">", 1)[1])
    assert m["options"]["thresholds"]["critical"] == threshold


def test_the_definitions_contain_no_secret_and_no_address():
    for path in DEFINITIONS.glob("*.json"):
        text = path.read_text()
        assert not re.search(r"[0-9a-f]{32}", text) and "@" not in text.replace("{{#", "").replace("{{/", ""), path.name
        json.loads(text)
