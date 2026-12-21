"""Feasibility: CrewAI sends every model request through the shared budget.

CrewAI makes model calls on its own (agent steps, tool loops, agent-level task
retries, rate-limit retries). The BudgetedCrewLLM adapter is the only LLM given to
CrewAI. These tests check, with the network blocked, that every HTTP request CrewAI
triggers is one that the gateway counted.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

pytest.importorskip("crewai", reason="requires the 'comparison' dependency group")

from conftest import completion, error  # noqa: E402
from crewai import Agent, Crew, Task  # noqa: E402
from crewai.flow.flow import Flow, listen, router, start  # noqa: E402
from crewai.tools import tool  # noqa: E402
from spike_common import (  # noqa: E402
    ANALYST,
    BI,
    REVIEWER,
    ScriptedModel,
    assert_overlap,
    make_gateway,
    parse_json,
    resolve,
)

from inquestswarm.comparison.crewai_llm import BudgetedCrewLLM  # noqa: E402
from inquestswarm.llm import BudgetExhausted, CallBudget, ModelCallFailed  # noqa: E402


def run_agent(llm: BudgetedCrewLLM, role: str, description: str, **agent_kwargs: Any) -> str:
    agent_kwargs.setdefault("max_retry_limit", 0)
    agent = Agent(role=role, goal="Investigate the discrepancy", backstory="", llm=llm,
                  verbose=False, **agent_kwargs)
    task = Task(description=description, expected_output="JSON", agent=agent)
    return Crew(agents=[agent], tasks=[task], verbose=False).kickoff().raw


class HandoffFlow(Flow):
    """Analyst first; the next agent is resolved from the registry by the finding's referral."""

    llm: BudgetedCrewLLM | None = None

    @start()
    def analyse(self) -> None:
        self.state["finding"] = parse_json(run_agent(self.llm, ANALYST, "Explain the revenue gap"))
        self.state["handled_by"] = [ANALYST]

    @router(analyse)
    def route(self) -> str:
        return resolve(self.state["finding"].get("referral")) or "unresolved"

    @listen(REVIEWER)
    def review(self) -> None:
        run_agent(self.llm, REVIEWER, f"Review: {json.dumps(self.state['finding'])}")
        self.state["handled_by"].append(REVIEWER)

    @listen(BI)
    def pipeline_check(self) -> None:
        run_agent(self.llm, BI, f"Check the pipeline: {json.dumps(self.state['finding'])}")
        self.state["handled_by"].append(BI)


def crew_llm(provider, budget, **gateway_kwargs) -> BudgetedCrewLLM:
    gateway = make_gateway(provider, budget, **gateway_kwargs)
    return BudgetedCrewLLM(model=gateway.model, gateway=gateway)


@pytest.mark.parametrize(
    ("referral", "expected_target"),
    [("evidence_review", REVIEWER), ("pipeline_check", BI), ("unknown_capability", None)],
)
def test_handoff_target_follows_the_finding(fake_provider, referral, expected_target):
    model = ScriptedModel(referral=referral)
    provider = fake_provider(model)
    budget = CallBudget(10)
    flow = HandoffFlow()
    flow.llm = crew_llm(provider, budget)
    flow.kickoff()

    expected = [ANALYST] + ([expected_target] if expected_target else [])
    assert flow.state["handled_by"] == expected
    assert model.roles == expected
    assert provider.count == budget.used == len(expected)


def test_tool_loop_steps_are_each_counted(fake_provider):
    @tool("ledger_total")
    def ledger_total(period: str) -> str:
        """Return the ledger total for a period."""
        return "ledger total 1000"

    script = [
        'Thought: need data\nAction: ledger_total\nAction Input: {"period": "2026-11"}',
        'Thought: done\nFinal Answer: {"ok": true}',
    ]
    provider = fake_provider(lambda body, n: completion(script[min(n, 2) - 1]))
    budget = CallBudget(10)
    out = run_agent(crew_llm(provider, budget), ANALYST, "Use the tool", tools=[ledger_total])
    assert parse_json(out) == {"ok": True}
    assert provider.count == budget.used == 2


def test_agent_level_task_retries_are_counted(fake_provider):
    # CrewAI's default max_retry_limit=2 re-runs a failed task: 3 hidden model calls.
    provider = fake_provider(lambda body, n: error(500))
    budget = CallBudget(10)
    with pytest.raises(ModelCallFailed):
        run_agent(crew_llm(provider, budget), ANALYST, "x", max_retry_limit=2)
    assert provider.count == budget.used == 3


def test_crewai_rate_limit_wrapper_does_not_multiply_gateway_attempts(fake_provider):
    provider = fake_provider(lambda body, n: error(429))
    budget = CallBudget(10)
    with pytest.raises(ModelCallFailed):
        run_agent(crew_llm(provider, budget, max_attempts=2), ANALYST, "x")
    assert provider.count == budget.used == 2


def test_budget_exhaustion_stops_crewai(fake_provider):
    provider = fake_provider(ScriptedModel())
    budget = CallBudget(0)
    with pytest.raises(BudgetExhausted):
        run_agent(crew_llm(provider, budget), ANALYST, "x", max_retry_limit=2)
    assert provider.count == budget.used == 0


def test_concurrent_crews_overlap_and_share_budget(fake_provider):
    # CrewAI takes a machine-wide file lock around its SQLite storage when a crew is set up, and polls a taken lock every
    # 0.25 s. The model latency must be well above that, or the crew that had to wait starts after the other one finished.
    model = ScriptedModel(latency_s=1.0)
    provider = fake_provider(model)
    budget = CallBudget(10)
    llm = crew_llm(provider, budget)

    async def main() -> list[str]:
        return await asyncio.gather(
            asyncio.to_thread(run_agent, llm, ANALYST, "sales vs ledger"),
            asyncio.to_thread(run_agent, llm, ANALYST, "ledger vs BI"),
        )

    outputs = asyncio.run(main())
    assert all(parse_json(o)["referral"] == "evidence_review" for o in outputs)
    assert_overlap(model.intervals)
    assert provider.count == budget.used == 2
