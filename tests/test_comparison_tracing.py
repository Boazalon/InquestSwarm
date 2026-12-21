"""Langfuse tracing of the framework comparison, in both frameworks.

Level: end-to-end offline. Real framework, real MCP server, real gateway and the real Langfuse SDK with an in-memory span
exporter instead of the network; only the model is scripted. It proves which observations each comparison run emits, how
they nest and that runs stay apart. It does not prove that Langfuse Cloud displays them.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import pytest
from conftest import FAKE_KEY
from langfuse import Langfuse
from langfuse._client.resource_manager import LangfuseResourceManager
from scripted_agents import ScriptedAgents
from test_comparison_workflows import FRAMEWORKS, needs_crewai, unwrapped
from test_tracing import Capture, Obs

from inquestswarm.comparison.execute import ComparisonResult, execute
from inquestswarm.evaluation import compare
from inquestswarm.llm import CallBudget, ModelGateway
from inquestswarm.mcp_tools.client import McpToolbox
from inquestswarm.synthetic.generate import generate


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("comparison-trace")
    generate(root / "db.sqlite", root / "expected.json")
    return root


@pytest.fixture
def capture(monkeypatch):
    cap = Capture(monkeypatch)
    yield cap
    cap.tracer.shutdown()
    LangfuseResourceManager.reset()


def gateway_for(fake_provider, budget: CallBudget, model: str = "fake/model") -> ModelGateway:
    provider = fake_provider(unwrapped(ScriptedAgents(refer_for_review="evidence_review")))
    return ModelGateway(budget, model=model, api_key=FAKE_KEY, base_url="http://fake.test/v1", http_client=provider.sync_client(),
                        async_http_client=provider.async_client(), sleep=lambda _s: None, backoff_s=0)


def traced(world, fake_provider, capture, framework: str, *, run_id: str, case_id: str = "INV-1001", flaw: bool = True,
           limit: int = 12) -> tuple[ComparisonResult, int]:
    gateway = gateway_for(fake_provider, CallBudget(limit, run_id=run_id))

    async def main() -> tuple[ComparisonResult, int]:
        async with McpToolbox.open(world / "db.sqlite", run_id=run_id) as toolbox:
            before = toolbox.calls_sent
            result = await execute(framework, case_id, gateway=gateway, toolbox=toolbox, run_id=run_id,
                                   controlled_flaw=flaw, tracer=capture.tracer)
            return result, toolbox.calls_sent - before

    return asyncio.run(main())


def trace_of(capture, run_id: str) -> list[Obs]:
    wanted = int(Langfuse.create_trace_id(seed=run_id), 16)
    return sorted((o for o in capture.observations() if o.trace_id == wanted), key=lambda o: o.start)


def root_of(observations: list[Obs]) -> Obs:
    roots = [o for o in observations if o.attrs.get("langfuse.internal.as_root")]
    assert len(roots) == 1
    return roots[0]


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_comparison_run_traces_agents_models_tools_handoffs_and_the_result(world, fake_provider, capture, framework):
    run_id = f"cmp-test-S1-{framework}"
    result, tool_calls = traced(world, fake_provider, capture, framework, run_id=run_id)

    observations = trace_of(capture, run_id)
    assert observations == sorted(capture.observations(), key=lambda o: o.start)  # nothing lands outside this trace
    assert result.trace_id == Langfuse.create_trace_id(seed=run_id)
    assert {o.attrs["session.id"] for o in observations} == {run_id}

    root = root_of(observations)
    assert root.name == "investigation INV-1001" and root.json("input")["framework"] == framework

    agents = [o for o in observations if o.type == "agent"]
    assert [a.name for a in agents] == ["finance_analyst:A1", "evidence_reviewer:review-1", "finance_analyst:A2",
                                        "evidence_reviewer:review-2", "evidence_reviewer:conclude"]
    assert all(a.parent_id == root.span_id and a.level is None for a in agents)

    by_id = {o.span_id: o for o in observations}
    generations = [o for o in observations if o.type == "generation"]
    tools = [o for o in observations if o.type == "tool"]
    assert len(generations) == result.calls and len(tools) == tool_calls > 0
    for leaf in generations + tools:
        assert by_id[leaf.parent_id].type == "agent", f"{leaf.type} {leaf.name} is not inside an agent observation"
    assert all(by_id[g.parent_id].name.startswith(g.meta["agent"] + ":") for g in generations)
    assert {"get_case", "ledger_recognition_shifts", "compute_bridge"} <= {t.name for t in tools}

    handoffs = [o for o in observations if o.type == "event" and o.meta.get("kind") == "handoff"]
    assert [(h.name, h.meta["to"], by_id[h.parent_id].name) for h in handoffs] == [
        ("delegation", "evidence_reviewer", "finance_analyst:A1"),
        ("revision_requested", "finance_analyst", "evidence_reviewer:review-1"),
        ("delegation", "evidence_reviewer", "finance_analyst:A2")]
    assert handoffs[0].meta["trigger_evidence"] in result.evidence and handoffs[0].meta["resolved_from_registry"] is True

    out = root.json("output")
    assert root.level is None and out["status"] == result.status == "completed"
    assert out["outcome"] == result.answer["outcome"] and out["model_calls"] == result.calls
    assert out["tokens"]["total"] == result.usage.total_tokens > 0 and out["elapsed_s"] > 0


@needs_crewai
def test_both_frameworks_record_the_same_observations(world, fake_provider, capture):
    shapes = []
    for framework in ("langgraph", "crewai"):
        traced(world, fake_provider, capture, framework, run_id=f"cmp-same-{framework}")
        observations = trace_of(capture, f"cmp-same-{framework}")
        shapes.append(sorted((o.type, o.name) for o in observations))

    assert shapes[0] == shapes[1]


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_consecutive_runs_stay_in_their_own_traces(world, fake_provider, capture, framework):
    first, _ = traced(world, fake_provider, capture, framework, run_id=f"cmp-a-{framework}")
    second, _ = traced(world, fake_provider, capture, framework, run_id=f"cmp-b-{framework}", case_id="INV-1002", flaw=False)
    recorded = len(capture.observations())
    capture.tracer.tool("get_case", {}).finish()  # after the runs: there is no run to attach to
    capture.tracer.event("late")

    assert len(capture.observations()) == recorded
    assert first.trace_id != second.trace_id
    for result in (first, second):
        observations = trace_of(capture, result.run_id)
        ids = {o.span_id for o in observations}
        root = root_of(observations)
        assert root.name == f"investigation {result.case_id}"
        assert all(o.parent_id in ids for o in observations if o is not root)  # no parent in the other run
        assert {o.attrs["session.id"] for o in observations} == {result.run_id}
        assert len([o for o in observations if o.type == "generation"]) == result.calls
    assert len(trace_of(capture, first.run_id)) + len(trace_of(capture, second.run_id)) == recorded


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_run_that_fails_is_traced_as_failed(world, fake_provider, capture, framework):
    run_id = f"cmp-low-{framework}"
    result, _ = traced(world, fake_provider, capture, framework, run_id=run_id, limit=2)

    observations = trace_of(capture, run_id)
    root = root_of(observations)
    assert result.status == "budget_exhausted" and result.trace_id == Langfuse.create_trace_id(seed=run_id)
    assert root.level == "WARNING" and root.json("output")["status"] == "budget_exhausted"
    assert any(o.level == "ERROR" for o in observations if o.type == "agent")


def runner_arguments(world: Path, tmp_path: Path, *extra: str) -> list[str]:
    return ["--db", str(world / "db.sqlite"), "--expected", str(world / "expected.json"), "--out", str(tmp_path / "out"),
            "--log-dir", str(tmp_path / "logs"), "--model", "fake/model", *extra]


@needs_crewai
def test_the_runner_saves_a_separate_trace_id_with_every_result(world, tmp_path, fake_provider, capture):
    out = io.StringIO()
    code = compare.main(runner_arguments(world, tmp_path), out=out, env={}, tracer=capture.tracer,
                        gateway_factory=lambda budget, model: gateway_for(fake_provider, budget, model))

    assert code == 0, out.getvalue()
    saved = json.loads(next((tmp_path / "out").glob("*/results.json")).read_text())
    assert saved["conditions"]["tracing"] == "langfuse"
    assert len({r["trace_id"] for r in saved["runs"]}) == 6
    summary = next((tmp_path / "out").glob("*/summary.md")).read_text()
    for r in saved["runs"]:
        assert r["trace_id"] == Langfuse.create_trace_id(seed=r["run_id"]) and r["trace_id"] in summary
        observations = trace_of(capture, r["run_id"])
        assert root_of(observations).json("output")["model_calls"] == r["calls"]
        assert {o.type for o in observations} >= {"agent", "generation", "tool", "event"}
        assert f"langfuse_trace_id={r['trace_id']}" in (tmp_path / "logs" / f"{r['run_id']}.log").read_text()


def test_a_live_comparison_without_tracing_does_not_start(world, tmp_path):
    env = {"OPENROUTER_API_KEY": "not-a-key", "OPENROUTER_BASE_URL": "http://127.0.0.1:9/v1"}  # nothing leaves the machine
    out = io.StringIO()

    assert compare.main(runner_arguments(world, tmp_path), out=out, env=env) == 2
    assert "LANGFUSE_PUBLIC_KEY" in out.getvalue() and not (tmp_path / "out").exists()
