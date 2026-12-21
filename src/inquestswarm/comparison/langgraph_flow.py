"""The comparison workflow in LangGraph.

    START -> finance_analyst --handoff--> evidence_reviewer --revision--> finance_analyst
                        \\                           \\
                         +--> conclude -> END  <------+

LangGraph contributes the orchestration. The agent loop (tool selection, tool execution, output repair) is the
application's own ``AgentRuntime``, because LangGraph does not bring one without LangChain chat models. The node of
the receiving agent carries the agent's name, so the conditional edge follows the name the registry resolved.
"""

from __future__ import annotations

import logging
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel

from inquestswarm.comparison.case_run import ANALYST, REVIEWER, AgentRequest, CaseRun
from inquestswarm.llm import ModelCallFailed, ModelGateway
from inquestswarm.mcp_tools.client import McpToolbox
from inquestswarm.workflow.runtime import AgentFailed, AgentRuntime

logger = logging.getLogger("inquestswarm.comparison")

CONCLUDE = "conclude"


class _State(TypedDict):
    next: str  # the node that runs next; the investigation itself is kept in CaseRun


async def investigate(run: CaseRun, *, gateway: ModelGateway, toolbox: McpToolbox) -> None:
    runtime = AgentRuntime(gateway, run.emitter, run.config)

    async def ask(request: AgentRequest) -> BaseModel:
        return await runtime.run(
            agent=request.role, task_id=request.task_id, phase=request.phase, system=request.system, user=request.user,
            schema=request.schema, record=run.record, role=toolbox.for_role(request.role), tool_names=request.tool_names,
            validator=request.validator, known_ids=request.known_ids)

    async def analyse(_: _State) -> dict[str, Any]:
        with run.analysis_step():
            handoff = run.file_analysis(await ask(run.analysis_request()))
        return {"next": handoff.to_agent if handoff else CONCLUDE}

    async def review(_: _State) -> dict[str, Any]:
        with run.review_step():
            request = run.review_request(await toolbox.for_role(REVIEWER).call("compute_bridge", case_id=run.case_id))
            try:
                critique = await ask(request)
            except (ModelCallFailed, AgentFailed) as exc:
                logger.warning("run_id=%s critique failed, deterministic verdicts only: %s", run.run_id, exc)
                critique = None
            revision = run.file_review(critique)
        return {"next": ANALYST if revision else CONCLUDE}

    async def conclude(_: _State) -> dict[str, Any]:
        with run.step(REVIEWER, "conclude"):
            run.conclude(run.case_brief() or await toolbox.for_role(REVIEWER).call("get_case", case_id=run.case_id))
        return {"next": END}

    graph = StateGraph(_State)
    graph.add_node(ANALYST, analyse)
    graph.add_node(REVIEWER, review)
    graph.add_node(CONCLUDE, conclude)
    graph.add_edge(START, ANALYST)
    graph.add_conditional_edges(ANALYST, lambda s: s["next"], [REVIEWER, CONCLUDE])
    graph.add_conditional_edges(REVIEWER, lambda s: s["next"], [ANALYST, CONCLUDE])
    graph.add_edge(CONCLUDE, END)
    await graph.compile().ainvoke({"next": ANALYST})
