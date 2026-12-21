"""Langfuse tracing, offline: the real Langfuse SDK and OpenTelemetry pipeline, with an in-memory span exporter instead of the network.

Level: integration (the workflow, gateway and MCP client emit the observations a Langfuse trace is built from) and end-to-end through
``main()`` (one run ID in the CLI output, the log file and the trace), with CONTROLLED MODEL RESPONSES. What it proves: which
observations exist, how they nest, which fields they carry, that nothing secret leaves, and that a tracing failure never changes a run.
What it cannot prove: that Langfuse Cloud accepts and displays the spans; that needs a live run with real keys, which has not been made.
"""

from __future__ import annotations

import io
import json
import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from conftest import FAKE_KEY, error
from langfuse import Langfuse
from langfuse._client.resource_manager import LangfuseResourceManager
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from scripted_agents import ScriptedAgents

from inquestswarm.evaluation.cli import main
from inquestswarm.llm import CallBudget, ModelCallFailed, ModelGateway
from inquestswarm.mcp_tools.client import McpToolbox
from inquestswarm.observability import LangfuseTracer, Redactor, Tracer, build_tracer
from inquestswarm.observability import tracer as tracer_module
from inquestswarm.synthetic.generate import generate
from inquestswarm.workflow.graph import InvestigationWorkflow

pytestmark = pytest.mark.anyio

OPENROUTER_CANARY = "sk-or-v1-CANARY0openrouter0key0000000000000000000000"
SECRET_CANARY = "sk-lf-CANARY0langfuse0secret0000"
PUBLIC_CANARY = "pk-lf-CANARY0langfuse0public0000"
ENV = {"OPENROUTER_API_KEY": OPENROUTER_CANARY, "LANGFUSE_SECRET_KEY": SECRET_CANARY, "LANGFUSE_PUBLIC_KEY": PUBLIC_CANARY}
CANARIES = (OPENROUTER_CANARY, SECRET_CANARY, PUBLIC_CANARY)


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
def db_path(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("trace") / "inquest.db"
    generate(path, path.with_suffix(".json"))
    return path


@dataclass
class Obs:
    name: str
    type: str
    span_id: int
    parent_id: int | None
    start: int
    end: int
    attrs: dict[str, Any]
    trace_id: int = 0

    def json(self, key: str) -> Any:
        raw = self.attrs.get(f"langfuse.observation.{key}")
        return json.loads(raw) if isinstance(raw, str) else raw

    @property
    def meta(self) -> dict[str, Any]:
        prefix = "langfuse.observation.metadata."
        return {k.removeprefix(prefix): json.loads(v) if isinstance(v, str) else v for k, v in self.attrs.items() if k.startswith(prefix)}

    @property
    def level(self) -> str | None:
        return self.attrs.get("langfuse.observation.level")

    @property
    def message(self) -> str | None:
        return self.attrs.get("langfuse.observation.status_message")


class Capture:
    """A real LangfuseTracer whose spans end up in memory."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, env: dict[str, str] | None = None) -> None:
        monkeypatch.setenv("OTEL_SDK_DISABLED", "false")  # the offline suite sets it to true; the tracer is also tested clearing it
        self.exporter = InMemorySpanExporter()
        self.public_key = f"pk-lf-{uuid.uuid4().hex}"  # the SDK keeps one client per public key
        self.tracer = LangfuseTracer.create(
            public_key=self.public_key, secret_key=f"sk-lf-{uuid.uuid4().hex}", host="http://langfuse.invalid", env=env or {},
            tracer_provider=TracerProvider(), span_exporter=self.exporter)

    def observations(self) -> list[Obs]:
        self.tracer.flush()
        return [Obs(s.name, s.attributes.get("langfuse.observation.type", "?"), s.context.span_id, s.parent.span_id if s.parent else None,
                    s.start_time, s.end_time, dict(s.attributes), s.context.trace_id) for s in self.exporter.get_finished_spans()]

    def of(self, kind: str) -> list[Obs]:
        return [o for o in self.observations() if o.type == kind]

    def everything(self) -> str:
        return json.dumps([o.attrs for o in self.observations()], default=str)


@pytest.fixture
def capture(monkeypatch):
    cap = Capture(monkeypatch, ENV)
    yield cap
    cap.tracer.shutdown()
    LangfuseResourceManager.reset()


def gateway_for(provider, run_id, limit=80, tracer=None):
    gateway = ModelGateway(CallBudget(limit, run_id=run_id), model="fake/model", api_key=OPENROUTER_CANARY, base_url="http://fake.test/v1",
                           http_client=provider.sync_client(), async_http_client=provider.async_client(), sleep=lambda _s: None, backoff_s=0)
    gateway.tracer = tracer or Tracer()
    return gateway


async def traced_run(db_path, fake_provider, capture, case="INV-1001", agents=None, *, run_id="run-trace-1", limit=80, fault=None):
    agents = agents or ScriptedAgents()
    provider = fake_provider(agents)
    gateway = gateway_for(provider, run_id, limit, capture.tracer)
    async with McpToolbox.open(db_path, run_id=run_id, fault=fault, tracer=capture.tracer) as toolbox:
        sent_before = toolbox.calls_sent
        workflow = InvestigationWorkflow(gateway=gateway, toolbox=toolbox, run_id=run_id, tracer=capture.tracer,
                                         trace_info={"fault": fault or "none"})
        result = await workflow.run(case)
        return result, provider, gateway, toolbox.calls_sent - sent_before


# --- one trace, one run ID ------------------------------------------------------------------------------

async def test_a_run_is_one_trace_that_carries_the_run_id(db_path, fake_provider, capture):
    result, *_ = await traced_run(db_path, fake_provider, capture, run_id="run-20261221-090000-abcd")
    obs = capture.observations()
    assert len({o.attrs["langfuse.trace.name"] for o in obs}) == 1 and "run-20261221-090000-abcd" in obs[0].attrs["langfuse.trace.name"]
    assert {o.attrs["session.id"] for o in obs} == {"run-20261221-090000-abcd"}
    assert {o.attrs["langfuse.trace.metadata.run_id"] for o in obs} == {'"run-20261221-090000-abcd"'}
    assert capture.tracer.trace_id == Langfuse.create_trace_id(seed="run-20261221-090000-abcd")  # the run ID finds the trace
    roots = [o for o in obs if o.attrs.get("langfuse.internal.as_root")]
    assert [r.name for r in roots] == ["investigation INV-1001"]
    assert result.status in {"completed", "degraded"}


async def test_the_observations_nest_run_agent_then_model_calls_and_tools(db_path, fake_provider, capture):
    await traced_run(db_path, fake_provider, capture)
    obs = capture.observations()
    by_id = {o.span_id: o for o in obs}
    root = next(o for o in obs if o.attrs.get("langfuse.internal.as_root"))
    agents = [o for o in obs if o.type == "agent"]
    assert {a.name.split(":")[0] for a in agents} == {"lead_investigator", "sales_analyst", "finance_analyst", "evidence_reviewer"}
    assert {"lead_investigator:plan", "lead_investigator:report", "evidence_reviewer:review-1"} <= {a.name for a in agents}
    assert all(a.parent_id == root.span_id for a in agents)
    for leaf in (o for o in obs if o.type in {"generation", "tool"}):
        assert by_id[leaf.parent_id].type == "agent", f"{leaf.type} {leaf.name} is not inside an agent observation"
    for agent in (a for a in agents if a.name.startswith(("sales_analyst", "finance_analyst"))):  # a task owns its own model calls
        own = [g for g in obs if g.type == "generation" and g.parent_id == agent.span_id]
        assert own and all(g.meta["agent"] == agent.name.split(":")[0] for g in own), agent.name


async def test_every_model_attempt_and_every_mcp_call_is_an_observation(db_path, fake_provider, capture):
    result, provider, gateway, calls = await traced_run(db_path, fake_provider, capture)
    generations, tools = capture.of("generation"), capture.of("tool")
    assert len(generations) == provider.count == gateway.budget.used  # nothing bypasses the trace, nothing is invented
    assert len(tools) == calls and calls > 0
    assert {t.name for t in tools} >= {"get_case", "ledger_recognition_shifts", "sales_record_review", "compute_bridge"}
    case_call = next(t for t in tools if t.name == "get_case")
    assert case_call.json("input") == {"case_id": "INV-1001"} and case_call.meta["role"] == "lead_investigator"
    assert case_call.json("output")["evidence_id"].startswith("EV-") and case_call.json("output")["row_count"] >= 1
    assert all(t.level is None for t in tools)  # a successful call is not flagged


async def test_handoffs_are_events_with_the_referral_and_its_trigger(db_path, fake_provider, capture):
    result, *_ = await traced_run(db_path, fake_provider, capture, agents=ScriptedAgents(plan=["sales_analyst", "bi_analyst"]),
                                  case="INV-1006")
    events = capture.of("event")
    handoffs = [e for e in events if e.meta.get("kind") == "handoff"]
    assert {"delegation", "referral_raised", "referral_lookup"} <= {e.name for e in handoffs}
    referral = next(e for e in handoffs if e.name == "delegation" and e.meta.get("referral"))
    meta = referral.meta
    assert meta["to"] == "finance_analyst" and meta["resolved_from_registry"] is True
    assert meta["trigger_evidence"] in result.evidence and meta["capability"] == "manual_journal_entries"
    lookup = next(e for e in handoffs if e.name == "referral_lookup" and e.meta["referral"] == meta["referral"])
    assert lookup.meta["candidates"] == ["finance_analyst"]
    names = {o.name for o in capture.observations()}
    assert not names & {"tool_selected", "tool_result", "task_start", "task_end"}  # these are spans already, not events too
    assert "mcp_discovery" in names and any(o.name == "finding" for o in events)


async def test_concurrent_agent_tasks_overlap_in_time_in_the_trace(db_path, fake_provider, capture):
    await traced_run(db_path, fake_provider, capture, agents=ScriptedAgents(latency_s=0.05))
    first_wave = {o.name: o for o in capture.of("agent") if o.name in {"sales_analyst:T1", "finance_analyst:T2"}}
    sales, finance = first_wave["sales_analyst:T1"], first_wave["finance_analyst:T2"]
    assert sales.start < finance.end and finance.start < sales.end
    assert all(o.end >= o.start for o in capture.observations())


# --- timing, tokens, outcomes ---------------------------------------------------------------------------------

async def test_model_calls_carry_model_parameters_usage_finish_reason_and_timing(db_path, fake_provider, capture):
    result, *_ = await traced_run(db_path, fake_provider, capture)
    generations = capture.of("generation")
    assert {g.attrs["langfuse.observation.model.name"] for g in generations} == {"fake/model"}
    assert {g.json("model.parameters")["max_tokens"] for g in generations} == {1400}
    assert all(g.json("usage_details") == {"input": 15, "output": 5, "total": 20} for g in generations)
    assert {g.meta["finish_reason"] for g in generations} <= {"stop", "tool_calls"}
    assert all(g.meta["duration_ms"] >= 0 and g.meta["attempt"] == 1 for g in generations)
    assert all(isinstance(g.json("input"), list) and g.json("input")[0]["role"] == "system" for g in generations)
    chose_tool = next(g for g in generations if g.json("output")["tool_calls"])
    assert chose_tool.json("output")["tool_calls"][0]["name"] in {"get_case", "sales_record_review", "ledger_recognition_shifts"}


async def test_the_run_observation_reports_outcome_tokens_and_time(db_path, fake_provider, capture):
    result, *_ = await traced_run(db_path, fake_provider, capture)
    root = next(o for o in capture.observations() if o.attrs.get("langfuse.internal.as_root"))
    out = root.json("output")
    assert out["status"] == result.status and out["outcome"] == result.answer["outcome"] == "explained"
    assert out["model_calls"] == result.budget_used and out["tokens"]["total"] == result.usage.total_tokens
    assert out["tokens"]["prompt"] + out["tokens"]["completion"] == out["tokens"]["total"] and out["elapsed_s"] > 0
    assert sum(a["total_tokens"] for a in out["by_agent"].values()) == out["tokens"]["total"]
    assert root.json("input")["model"] == "fake/model" and root.json("input")["budget_limit"] == 80 and root.json("input")["fault"] == "none"
    assert root.level in {None, "WARNING"} and root.end > root.start


# --- errors ---------------------------------------------------------------------------------------------------------

async def test_a_failing_tool_is_an_error_observation_and_the_run_is_flagged(db_path, fake_provider, capture):
    result, *_ = await traced_run(db_path, fake_provider, capture, fault="ledger_recognition_shifts", run_id="fault-run")
    failed = [t for t in capture.of("tool") if t.level == "ERROR"]
    assert failed and {t.name for t in failed} == {"ledger_recognition_shifts"} and "controlled fault" in failed[0].message
    assert failed[0].meta["role"] == "finance_analyst"
    root = next(o for o in capture.observations() if o.attrs.get("langfuse.internal.as_root"))
    assert result.status == "degraded" and root.level == "WARNING" and root.message == "degraded" and root.json("input")["fault"] == "ledger_recognition_shifts"
    assert any(a.level == "WARNING" for a in capture.of("agent") if a.name.startswith("finance_analyst"))


async def test_a_denied_tool_is_a_warning_observation(db_path, fake_provider, capture):
    await traced_run(db_path, fake_provider, capture, agents=ScriptedAgents(finance_tries="compute_bridge"))
    denied = [t for t in capture.of("tool") if t.level == "WARNING"]
    assert denied and denied[0].name == "compute_bridge" and "denied" in denied[0].message


async def test_failed_model_attempts_are_error_generations_with_the_provider_status(fake_provider, capture):
    provider = fake_provider(lambda body, n: error(503))
    gateway = gateway_for(provider, "err-run", tracer=capture.tracer)
    gateway.max_attempts = 2
    with capture.tracer.run("err-run", case_id="x", model="fake/model"):
        with pytest.raises(ModelCallFailed):
            await gateway.acomplete([{"role": "user", "content": "hi"}], component="finance_analyst:investigate")
    generations = capture.of("generation")
    assert len(generations) == 2 == gateway.budget.used  # every attempt, retries included, appears
    assert [g.meta["attempt"] for g in generations] == [1, 2]
    assert all(g.level == "ERROR" and "503" in g.message and g.meta["retryable"] is True for g in generations)


async def test_budget_exhaustion_is_visible_and_denied_attempts_are_not_model_calls(db_path, fake_provider, capture):
    result, provider, gateway, _ = await traced_run(db_path, fake_provider, capture, limit=5, run_id="low-budget")
    root = next(o for o in capture.observations() if o.attrs.get("langfuse.internal.as_root"))
    assert result.status == "budget_exhausted" and root.level == "WARNING" and root.message == "budget_exhausted"
    assert len(capture.of("generation")) == 5 == provider.count
    exhausted = [e for e in capture.of("event") if e.name == "budget_exhausted"]
    assert exhausted and exhausted[0].level == "WARNING" and exhausted[0].meta["limit"] == 5
    assert root.json("output")["budget_denied"] >= 1 and root.json("output")["outcome"] is None


async def test_the_coordination_rules_leave_their_marks_in_the_trace(db_path, fake_provider, capture):
    agents = ScriptedAgents(sales_capability="sales_refunds", reviewer_invents=True)
    await traced_run(db_path, fake_provider, capture, agents=agents, limit=30)
    names = [o.name for o in capture.observations()]
    assert "referral_duplicate" in names
    invalid = [e for e in capture.of("event") if e.name == "output_invalid" and e.meta["agent"] == "evidence_reviewer"]
    assert invalid and invalid[0].level == "WARNING" and "EV-REFUND-001" in invalid[0].meta["problem"]
    accepted = [e for e in capture.of("event") if e.name == "finding_accepted" and e.meta.get("observation_only")]
    assert accepted and accepted[0].meta["reservation"]


# --- secret protection ----------------------------------------------------------------------------------------------

async def test_no_secret_reaches_the_trace_even_when_it_is_inside_prompts_and_replies(db_path, fake_provider, monkeypatch):
    env = {**ENV, "SOME_PASSWORD": "hunter2-hunter2", "UNRELATED": "plain value"}
    cap = Capture(monkeypatch, env)
    leak = f" key={OPENROUTER_CANARY} Authorization: Bearer abcdefghijklmnop12345 pass=hunter2-hunter2"
    try:
        await traced_run(db_path, fake_provider, cap, agents=ScriptedAgents(claim_suffix=leak))
        text = cap.everything()
        assert [c for c in (*CANARIES, "hunter2-hunter2", "abcdefghijklmnop12345", cap.public_key) if c in text] == []
        critique = next(g for g in cap.of("generation") if g.name.startswith("evidence_reviewer:critique"))
        assert "[REDACTED]" in json.dumps(critique.json("input"))  # the secret was in the prompt, and was blanked on the way out
    finally:
        cap.tracer.shutdown()
        LangfuseResourceManager.reset()


def test_secrets_in_arguments_messages_and_error_texts_are_redacted_by_every_entry_point(capture):
    t = capture.tracer
    with t.run("secret-run", case_id=f"INV-1 {OPENROUTER_CANARY}", model="m"):
        with t.agent(f"agent {SECRET_CANARY}", note=PUBLIC_CANARY) as agent:
            t.tool("get_case", {"api_key": "plain-looking-value", "case": "INV-1"}, role="x").finish(
                level="ERROR", message=f"failed: Authorization: Bearer {'z' * 30} {SECRET_CANARY}")
            t.generation("x:y", model="m", messages=[{"role": "user", "content": f"use {OPENROUTER_CANARY}"}], params={}).finish(
                {"content": f"echo {SECRET_CANARY}"}, metadata={"headers": {"Authorization": "Basic QWxhZGRpbjpvcGVuc2VzYW1l"}})
            t.event("note", level="WARNING", detail=PUBLIC_CANARY)
            agent.finish({"out": OPENROUTER_CANARY})
    text = capture.everything()
    assert not [c for c in (*CANARIES, "plain-looking-value", "z" * 30, "QWxhZGRpbjpvcGVuc2VzYW1l") if c in text]


def test_the_redactor_blanks_values_shapes_and_secret_names_but_keeps_counters():
    r = Redactor.from_env({"MY_API_KEY": "abcd1234efgh", "HOME": "/Users/someone", "SHORT_TOKEN": "x"}, extra=["extra-secret-value"])
    out = r.value({"text": "a abcd1234efgh b extra-secret-value", "authorization": "anything", "total_tokens": 20, "prompt_tokens": 7,
                   "nested": [{"password": "p"}, "sk-or-v1-ABCDEFGH12345678"], 5: "int key", "path": "/Users/someone"})
    assert out["text"] == "a [REDACTED] b [REDACTED]" and out["authorization"] == "[REDACTED]"
    assert out["total_tokens"] == 20 and out["prompt_tokens"] == 7  # counters are not credentials
    assert out["nested"] == [{"password": "[REDACTED]"}, "[REDACTED]"] and out["5"] == "int key" and out["path"] == "/Users/someone"
    assert r(data="abcd1234efgh") == "[REDACTED]"  # the signature Langfuse's ``mask`` uses


def test_the_redactor_bounds_size_and_never_raises():
    class Hostile:
        def __repr__(self):
            raise RuntimeError("no repr for you")

    r = Redactor()
    assert len(r.value("x" * 100_000)) < 6200 and "cut" in r.value("x" * 100_000)
    assert len(r.value(list(range(500)))) == 61 and r.value(Hostile()) == "[REDACTED]"
    deep: Any = "leaf"
    for _ in range(30):
        deep = {"k": deep}
    assert r.value(deep) is not None


# --- the tracer never breaks a run -----------------------------------------------------------------------------------

class ExplodingClient:
    def start_observation(self, **_):
        raise RuntimeError("langfuse is down")

    def flush(self):
        raise RuntimeError("langfuse is down")

    shutdown = flush


async def test_a_broken_tracing_backend_never_changes_the_run(db_path, fake_provider, caplog, capture):
    caplog.set_level(logging.WARNING, logger="inquestswarm.observability")
    broken = LangfuseTracer(ExplodingClient(), redactor=Redactor())
    reference, *_ = await traced_run(db_path, fake_provider, capture, run_id="same-run")
    result, *_ = await traced_run(db_path, fake_provider, type("C", (), {"tracer": broken})(), run_id="same-run")
    assert (result.status, result.answer, result.budget_used) == (reference.status, reference.answer, reference.budget_used)
    broken.flush()
    broken.shutdown()
    warnings = [r.getMessage() for r in caplog.records if "langfuse tracing failed" in r.getMessage()]
    assert warnings and len(warnings) == len(set(warnings))  # reported once per place, not once per call


# --- configuration -----------------------------------------------------------------------------------------------------

def test_tracing_is_off_without_both_keys_and_says_why():
    for env in ({}, {"LANGFUSE_PUBLIC_KEY": "pk-lf-x"}, {"LANGFUSE_SECRET_KEY": "sk-lf-x"}):
        tracer = build_tracer(env)
        assert not tracer.enabled and "not both set" in tracer.description
    assert "disabled by option" in build_tracer(ENV, disabled=True).description


def test_configured_keys_build_the_langfuse_tracer_with_the_host_from_the_environment(monkeypatch):
    seen = {}

    def fake_create(cls, **kwargs):
        seen.update(kwargs)
        return Tracer()

    monkeypatch.setattr(LangfuseTracer, "create", classmethod(fake_create))
    build_tracer({**ENV, "LANGFUSE_HOST": "https://eu.cloud.langfuse.com"})
    assert seen["host"] == "https://eu.cloud.langfuse.com" and seen["public_key"] == PUBLIC_CANARY
    build_tracer({**ENV, "LANGFUSE_BASE_URL": "https://us.cloud.langfuse.com"})
    assert seen["host"] == "https://us.cloud.langfuse.com"


def test_a_client_that_cannot_start_degrades_to_no_tracing(monkeypatch):
    def boom(cls, **kwargs):
        raise ValueError("bad host")

    monkeypatch.setattr(LangfuseTracer, "create", classmethod(boom))
    tracer = build_tracer(ENV)
    assert not tracer.enabled and "could not start" in tracer.description


def test_otel_disabled_in_the_environment_would_silence_langfuse_so_it_is_cleared(monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    tracer_module.ensure_otel_enabled()
    import os

    assert os.environ["OTEL_SDK_DISABLED"] == "false"


# --- the CLI: one run ID in the output, the log and the trace -------------------------------------------------------------

def test_the_cli_run_id_is_the_session_id_of_the_trace_and_is_in_the_log(db_path, tmp_path, fake_provider, capture):
    provider = fake_provider(ScriptedAgents())

    def factory(budget, model):
        return ModelGateway(budget, model=model, api_key=FAKE_KEY, base_url="http://fake.test/v1", http_client=provider.sync_client(),
                            async_http_client=provider.async_client(), sleep=lambda _s: None, backoff_s=0)

    out = io.StringIO()
    code = main(["--case", "INV-1002", "--db", str(db_path), "--log-dir", str(tmp_path / "logs")], gateway_factory=factory,
                out=out, env={}, tracer=capture.tracer)
    text = out.getvalue()
    run_id = re.search(r"run-\d{8}-\d{6}-[0-9a-f]{4}", text).group(0)
    assert code == 0 and "Langfuse: Langfuse (http://langfuse.invalid)" in text
    assert f"Langfuse trace: {Langfuse.create_trace_id(seed=run_id)}" in text
    assert {o.attrs["session.id"] for o in capture.observations()} == {run_id}
    assert f"langfuse_trace_id={capture.tracer.trace_id}" in (tmp_path / "logs" / f"{run_id}.log").read_text()
    root = next(o for o in capture.observations() if o.attrs.get("langfuse.internal.as_root"))
    assert root.json("input")["case_id"] == "INV-1002"


def test_the_cli_option_turns_tracing_off(db_path, tmp_path, fake_provider):
    provider = fake_provider(ScriptedAgents())
    out = io.StringIO()
    main(["--case", "INV-1002", "--no-langfuse", "--db", str(db_path), "--log-dir", str(tmp_path / "logs")],
         gateway_factory=lambda budget, model: ModelGateway(budget, model=model, api_key=FAKE_KEY, base_url="http://fake.test/v1",
                                                            http_client=provider.sync_client(), async_http_client=provider.async_client(),
                                                            sleep=lambda _s: None, backoff_s=0),
         out=out, env=ENV)
    assert "Langfuse: off (disabled by option)" in out.getvalue() and "Langfuse trace:" not in out.getvalue()
