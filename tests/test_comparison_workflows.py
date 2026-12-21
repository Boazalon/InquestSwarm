"""The two-agent comparison workflow end to end, in both frameworks.

Level: end-to-end offline. Real framework, real MCP server over stdio, real gateway and budget, real scorer; only the
model is scripted (a fake provider on the HTTP transport). It proves the orchestration, not what a real model will do.
"""

from __future__ import annotations

import asyncio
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

FRAMEWORKS = ["langgraph"]


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("comparison")
    generate(root / "db.sqlite", root / "expected.json")
    return root / "db.sqlite", root / "expected.json"


def investigate(world, fake_provider, framework: str, case_id: str, *, flaw: bool = False, limit: int = 12,
                responder: Any = None) -> tuple[ComparisonResult, Any, CallBudget]:
    provider = fake_provider(responder or ScriptedAgents(refer_for_review="evidence_review"))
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
