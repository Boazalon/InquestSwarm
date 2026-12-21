"""The two-agent comparison workflow end to end, in both frameworks.

Level: end-to-end offline. Real framework, real MCP server over stdio, real gateway and budget, real scorer; only the
model is scripted (a fake provider on the HTTP transport). It proves the orchestration, not what a real model will do.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import FAKE_KEY
from scripted_agents import ScriptedAgents

from inquestswarm.comparison.execute import CASES, ComparisonResult, execute
from inquestswarm.evaluation.judge import judge
from inquestswarm.llm import CallBudget, ModelGateway
from inquestswarm.mcp_tools.client import McpToolbox
from inquestswarm.synthetic.generate import generate

needs_crewai = pytest.mark.skipif(importlib.util.find_spec("crewai") is None, reason="requires the 'comparison' dependency group")
FRAMEWORKS = ["langgraph", pytest.param("crewai", marks=needs_crewai)]


def unwrapped(responder: Any) -> Any:
    """CrewAI puts its own scaffolding around the two prompts; the scripted model reads the prompts inside it."""

    def answer(body: dict[str, Any], n: int):
        body = copy.deepcopy(body)
        system, task = body["messages"][0], body["messages"][1]
        system["content"] = system["content"][system["content"].index("[agent="):]
        task["content"] = task["content"].removeprefix("\nCurrent Task: ")
        return responder(body, n)

    return answer


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("comparison")
    generate(root / "db.sqlite", root / "expected.json")
    return root / "db.sqlite", root / "expected.json"


def investigate(world, fake_provider, framework: str, case_id: str, *, flaw: bool = False, limit: int = 12,
                responder: Any = None) -> tuple[ComparisonResult, Any, CallBudget]:
    provider = fake_provider(unwrapped(responder or ScriptedAgents(refer_for_review="evidence_review")))
    budget = CallBudget(limit, run_id="cmp-test")
    gateway = ModelGateway(budget, model="fake/model", api_key=FAKE_KEY, base_url="http://fake.test/v1",
                           http_client=provider.sync_client(), async_http_client=provider.async_client(),
                           sleep=lambda _s: None, backoff_s=0)

    async def main() -> ComparisonResult:
        async with McpToolbox.open(world[0], run_id="cmp-test") as toolbox:
            return await execute(framework, case_id, gateway=gateway, toolbox=toolbox, run_id="cmp-test",
                                 controlled_flaw=flaw)

    return asyncio.run(main()), provider, budget


@pytest.mark.parametrize(("case_id", "flaw"), [(c.case_id, c.controlled_flaw) for c in CASES])
@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_each_comparison_case_passes_the_scorer_within_the_budget(world, fake_provider, framework, case_id, flaw):
    result, provider, budget = investigate(world, fake_provider, framework, case_id, flaw=flaw)

    judgment = judge(result, world[1])
    assert judgment.verdict == "passed", judgment.reason
    assert result.status == "completed"
    assert provider.count == budget.used == result.calls <= 12
    assert [(h.from_agent, h.to_agent) for h in result.handoffs][0] == ("finance_analyst", "evidence_reviewer")
    assert result.usage.total_tokens > 0 and result.elapsed_s > 0


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_the_flawed_case_shows_a_revision_to_version_two(world, fake_provider, framework):
    result, _, _ = investigate(world, fake_provider, framework, "INV-1001", flaw=True)

    assert result.controlled_flaw and result.revisions == 1
    assert [v.verdict for r in result.reviews for v in r.verdicts] == ["revise", "accept"]
    assert max(f.version for f in result.findings) == 2
    assert len(result.handoffs) == 2  # the corrected finding is handed over again


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_run_out_of_budget_stops_cleanly_and_is_recorded(world, fake_provider, framework):
    result, provider, budget = investigate(world, fake_provider, framework, "INV-1001", limit=2)

    assert result.status == "budget_exhausted" and result.answer is None
    assert provider.count == budget.used == result.calls == 2
    assert judge(result, world[1]).verdict == "not_judged"


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_provider_retries_are_counted_in_the_run_budget(world, fake_provider, framework):
    agents = ScriptedAgents(refer_for_review="evidence_review")

    def flaky(body: dict[str, Any], n: int):
        from conftest import error

        return error(500) if n == 1 else agents(body, n)

    result, provider, budget = investigate(world, fake_provider, framework, "INV-1002", responder=flaky)

    assert result.status == "completed"
    assert provider.count == budget.used == result.calls == result.usage.calls + 1


def first_analyst_request(world, fake_provider, framework: str) -> list[dict[str, Any]]:
    _, provider, _ = investigate(world, fake_provider, framework, "INV-1001")
    return provider.bodies


@needs_crewai
def test_both_frameworks_give_the_model_the_same_instructions_tools_and_limits(world, fake_provider):
    graph = first_analyst_request(world, fake_provider, "langgraph")
    crew = first_analyst_request(world, fake_provider, "crewai")

    for ours, theirs in zip((graph[0], graph[-1]), (crew[0], crew[-1]), strict=True):  # analyst and reviewer
        assert ours["messages"][0]["content"] in theirs["messages"][0]["content"]  # system instructions, verbatim
        assert ours["messages"][1]["content"] in theirs["messages"][1]["content"]  # task, verbatim
        assert ours["tools"] == theirs["tools"]  # the MCP schemas, not CrewAI's rewrite of them
        assert {k: ours[k] for k in ("model", "max_tokens", "temperature")} == \
               {k: theirs[k] for k in ("model", "max_tokens", "temperature")}


@needs_crewai
def test_both_frameworks_feed_back_the_same_tool_results(world, fake_provider):
    def results(framework: str) -> list[str]:
        bodies = first_analyst_request(world, fake_provider, framework)
        return sorted(m["content"] for m in bodies[1]["messages"] if m["role"] == "tool")

    assert results("langgraph") == results("crewai") != []


@needs_crewai
def test_crewai_sends_the_tool_exchange_in_the_shape_the_provider_already_accepted(world, fake_provider):
    def exchange(framework: str) -> list[dict[str, Any]]:
        messages = first_analyst_request(world, fake_provider, framework)[1]["messages"][2:]
        # LangGraph's shape is the one that has been sent to the real provider; an empty content may be "" or null.
        return [{**m, "content": m.get("content") or ""} for m in messages]

    assert exchange("crewai") == exchange("langgraph")


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_an_invalid_answer_is_repaired_once_without_losing_the_tool_results(world, fake_provider, framework):
    agents = ScriptedAgents(refer_for_review="evidence_review")
    broken: list[int] = []

    def breaks_once(body: dict[str, Any], n: int):
        from model_fakes import say

        answered_tools = any(m["role"] == "tool" for m in body["messages"])
        response = agents(body, n)
        if answered_tools and not broken and json.loads(response.content)["choices"][0]["finish_reason"] == "stop":
            broken.append(n)
            return say("I am fairly sure it is timing.")
        return response

    result, provider, _ = investigate(world, fake_provider, framework, "INV-1001", responder=breaks_once)

    assert result.status == "completed" and len(broken) == 1
    repair = provider.bodies[broken[0]]["messages"]  # the request that follows the broken reply
    assert any(m["role"] == "tool" for m in repair)
    assert "Your reply was invalid" in repair[-1]["content"]


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_tool_that_fails_is_reported_to_the_model_and_recorded(world, fake_provider, framework):
    provider = fake_provider(unwrapped(ScriptedAgents(refer_for_review="evidence_review")))
    gateway = ModelGateway(CallBudget(12, run_id="f"), model="fake/model", api_key=FAKE_KEY, base_url="http://fake.test/v1",
                           http_client=provider.sync_client(), async_http_client=provider.async_client())

    async def main() -> ComparisonResult:
        async with McpToolbox.open(world[0], run_id="f", fault="ledger_refund_treatment") as toolbox:
            return await execute(framework, "INV-1001", gateway=gateway, toolbox=toolbox, run_id="f", controlled_flaw=False)

    result = asyncio.run(main())

    assert result.status == "completed"
    assert any("ledger_refund_treatment" in detail for detail in result.tool_failures)


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_an_agent_that_never_stops_calling_tools_is_capped_at_the_same_number_of_calls(world, fake_provider, framework):
    def greedy(body: dict[str, Any], n: int):
        from model_fakes import call_tools, say

        return call_tools(("ledger_recognition_shifts", {"case_id": "INV-1001"})) if body.get("tools") else say("done")

    _, provider, _ = investigate(world, fake_provider, framework, "INV-1001", responder=greedy)

    offered = ["tools" in body for body in provider.bodies]
    assert offered[:5] == [True, True, True, True, False]  # four tool turns, then one forced answer without tools


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_empty_replies_end_as_a_failed_run_and_not_as_a_crash(world, fake_provider, framework):
    def mute(body: dict[str, Any], n: int):
        from model_fakes import say

        return say("")

    result, provider, budget = investigate(world, fake_provider, framework, "INV-1001", responder=mute)

    assert result.status == "failed", result.error
    assert provider.count == budget.used == result.calls == 2  # the call and one retry or repair


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_a_provider_that_keeps_failing_is_not_retried_by_the_framework(world, fake_provider, framework):
    def down(body: dict[str, Any], n: int):
        from conftest import error

        return error(429)

    result, provider, budget = investigate(world, fake_provider, framework, "INV-1001", responder=down)

    assert result.status == "failed", result.error
    assert provider.count == budget.used == result.calls == 2  # the gateway's two attempts and nothing on top


@needs_crewai
def test_crewai_does_not_print_the_prompts_to_the_terminal(world, fake_provider, capfd):
    investigate(world, fake_provider, "crewai", "INV-1001")
    from crewai.events import crewai_event_bus

    crewai_event_bus.flush()  # its console handlers run on the bus's own threads

    printed = capfd.readouterr()
    assert "Finance Analyst" not in printed.out + printed.err
