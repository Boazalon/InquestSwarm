"""Feasibility: LangGraph sends every model request through the shared budget.

LangGraph makes no model calls by itself; nodes call the gateway explicitly. These
tests check that claim for a finding-driven handoff, for parallel branches executed
in LangGraph's thread pool (sync nodes) and on the event loop (async nodes), and for
budget exhaustion in the middle of a parallel step.
"""

from __future__ import annotations

import asyncio
import operator
import time
from typing import Annotated, Any, TypedDict

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from spike_common import (
    ANALYST,
    BI,
    REVIEWER,
    ScriptedModel,
    assert_overlap,
    make_gateway,
    parse_json,
    resolve,
    system_prompt,
)

from inquestswarm.llm import BudgetExhausted, CallBudget


class HandoffState(TypedDict, total=False):
    case: str
    finding: dict[str, Any]
    handled_by: Annotated[list[str], operator.add]


def build_handoff_graph(gateway):
    def ask(role: str, content: str) -> dict[str, Any]:
        resp = gateway.complete([system_prompt(role), {"role": "user", "content": content}],
                                component=f"langgraph:{role}")
        return parse_json(resp.choices[0].message.content)

    def analyst(state: HandoffState) -> dict[str, Any]:
        return {"finding": ask(ANALYST, state["case"]), "handled_by": [ANALYST]}

    def specialist(role: str):
        def node(state: HandoffState) -> dict[str, Any]:
            ask(role, str(state["finding"]))
            return {"handled_by": [role]}
        return node

    def route(state: HandoffState) -> str:
        return resolve(state["finding"].get("referral")) or END

    graph = StateGraph(HandoffState)
    graph.add_node(ANALYST, analyst)
    graph.add_node(REVIEWER, specialist(REVIEWER))
    graph.add_node(BI, specialist(BI))
    graph.add_edge(START, ANALYST)
    graph.add_conditional_edges(ANALYST, route, [REVIEWER, BI, END])
    graph.add_edge(REVIEWER, END)
    graph.add_edge(BI, END)
    return graph.compile()


@pytest.mark.parametrize(
    ("referral", "expected_target"),
    [("evidence_review", REVIEWER), ("pipeline_check", BI), ("unknown_capability", None)],
)
def test_handoff_target_follows_the_finding(fake_provider, referral, expected_target):
    model = ScriptedModel(referral=referral)
    provider = fake_provider(model)
    budget = CallBudget(10)
    result = build_handoff_graph(make_gateway(provider, budget)).invoke({"case": "gap in November revenue"})

    expected = [ANALYST] + ([expected_target] if expected_target else [])
    assert result["handled_by"] == expected
    assert model.roles == expected
    assert provider.count == budget.used == len(expected)


class FanOutState(TypedDict, total=False):
    cases: list[str]
    case: str
    done: Annotated[list[str], operator.add]


def build_fanout_graph(gateway, *, use_async: bool):
    def dispatch(state: FanOutState) -> list[Send]:
        return [Send("task", {"case": c}) for c in state["cases"]]

    messages = lambda case: [system_prompt(ANALYST), {"role": "user", "content": case}]  # noqa: E731

    def task(state: FanOutState) -> dict[str, Any]:
        gateway.complete(messages(state["case"]), component="langgraph:task")
        return {"done": [state["case"]]}

    async def atask(state: FanOutState) -> dict[str, Any]:
        await gateway.acomplete(messages(state["case"]), component="langgraph:task")
        return {"done": [state["case"]]}

    graph = StateGraph(FanOutState)
    graph.add_node("task", atask if use_async else task)
    graph.add_conditional_edges(START, dispatch, ["task"])
    graph.add_edge("task", END)
    return graph.compile()


@pytest.mark.parametrize("use_async", [False, True], ids=["sync-threadpool", "async-eventloop"])
def test_parallel_branches_overlap_and_share_budget(fake_provider, use_async):
    model = ScriptedModel(latency_s=0.3)
    provider = fake_provider(model)
    budget = CallBudget(10)
    graph = build_fanout_graph(make_gateway(provider, budget), use_async=use_async)

    started = time.perf_counter()
    state = {"cases": ["sales vs ledger", "ledger vs BI"]}
    result = asyncio.run(graph.ainvoke(state)) if use_async else graph.invoke(state)
    wall = time.perf_counter() - started

    assert sorted(result["done"]) == sorted(state["cases"])
    assert_overlap(model.intervals)
    assert wall < sum(e - s for s, e in model.intervals)
    assert provider.count == budget.used == 2


@pytest.mark.parametrize("use_async", [False, True], ids=["sync-threadpool", "async-eventloop"])
def test_budget_exhaustion_inside_parallel_step(fake_provider, use_async):
    provider = fake_provider(ScriptedModel(latency_s=0.05))
    budget = CallBudget(1)
    graph = build_fanout_graph(make_gateway(provider, budget), use_async=use_async)
    state = {"cases": ["a", "b", "c"]}

    with pytest.raises(BudgetExhausted):
        asyncio.run(graph.ainvoke(state)) if use_async else graph.invoke(state)
    assert provider.count == budget.used == 1
    assert budget.denied >= 1
