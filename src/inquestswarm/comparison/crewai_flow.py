"""The comparison workflow with native CrewAI Agents inside a CrewAI Flow.

    open_case -> analyse --handoff--> review --revision--> analyse
                     \\                    \\
                      +--> conclude  <-----+

CrewAI contributes the orchestration (the Flow's routers) and the agent loop (``Agent.kickoff`` with native tool
calling). Three parts are deliberately not CrewAI's own, each because of an observed behaviour of the installed
version (``tests/feasibility/test_crewai_behaviour.py``, ``docs/framework-comparison.md``):

- tools are thin ``BaseTool`` wrappers over the application's MCP client, because ``mcps=`` renames every tool;
- the answer is validated after ``kickoff`` and repaired by a second ``kickoff`` that carries the conversation,
  because a guardrail retry restarts without the tool results or the feedback;
- the flow methods are synchronous, because that retry path also breaks under ``kickoff_async``.

The Flow runs in a worker thread; MCP calls are handed back to the event loop that owns the MCP session.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable, Coroutine
from typing import Any

# Before crewai is imported: no telemetry, no tracing upload, no version check against pypi.org.
os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")
os.environ.setdefault("CREWAI_DISABLE_VERSION_CHECK", "true")

from crewai import Agent  # noqa: E402
from crewai.events.utils.console_formatter import set_suppress_console_output  # noqa: E402
from crewai.flow.flow import Flow, listen, or_, router, start  # noqa: E402
from crewai.llms.base_llm import EmptyLLMResponseError  # noqa: E402
from crewai.tools import BaseTool  # noqa: E402
from openai.types.chat.chat_completion_message_tool_call import ChatCompletionMessageToolCall  # noqa: E402
from pydantic import BaseModel, ConfigDict, ValidationError  # noqa: E402

from inquestswarm.comparison.case_run import ANALYST, REVIEWER, AgentRequest, CaseRun  # noqa: E402
from inquestswarm.comparison.crewai_llm import BudgetedCrewLLM  # noqa: E402
from inquestswarm.llm import ModelCallFailed, ModelGateway  # noqa: E402
from inquestswarm.mcp_tools.client import McpToolbox, RoleToolbox  # noqa: E402
from inquestswarm.workflow.runtime import AgentFailed, AgentRuntime, extract_json, problem_text  # noqa: E402

logger = logging.getLogger("inquestswarm.comparison")
logging.getLogger("crewai.llms.base_llm").setLevel(logging.ERROR)  # warns on every call that it only estimates token counts

CONCLUDE = "close_case"


class _AnyArguments(BaseModel):
    """CrewAI must not validate or drop arguments: the MCP server validates them, as for every other client."""

    model_config = ConfigDict(extra="allow")


class McpCrewTool(BaseTool):
    """A CrewAI tool whose execution is the application's own MCP tool call."""

    args_schema: type[BaseModel] = _AnyArguments
    execute: Callable[[str, dict[str, Any]], str]

    def _run(self, **arguments: Any) -> str:
        return self.execute(self.name, arguments)


class CrewAgents:
    """Runs one ``AgentRequest`` as a native CrewAI agent."""

    def __init__(self, run: CaseRun, gateway: ModelGateway, toolbox: McpToolbox, wait: Callable[[Coroutine], Any]) -> None:
        self.run = run
        self.gateway = gateway
        self.toolbox = toolbox
        self.wait = wait
        self.runtime = AgentRuntime(gateway, run.emitter, run.config)  # only for its tool execution

    def _tools(self, request: AgentRequest, role: RoleToolbox) -> tuple[list[McpCrewTool], dict[str, dict[str, Any]]]:
        def execute(name: str, arguments: dict[str, Any]) -> str:
            call = ChatCompletionMessageToolCall.model_validate(
                {"id": "crew", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}})
            return self.wait(self.runtime.execute_tool(request.role, request.task_id, role, call, self.run.record))

        schemas = {t["function"]["name"]: t for t in role.openai_tools() if t["function"]["name"] in request.tool_names}
        tools = [McpCrewTool(name=name, description=schema["function"]["description"], execute=execute)
                 for name, schema in schemas.items()]
        return tools, schemas

    def ask(self, request: AgentRequest) -> BaseModel:
        config = self.run.config
        tools, schemas = self._tools(request, self.toolbox.for_role(request.role))
        llm = BudgetedCrewLLM(model=self.gateway.model, gateway=self.gateway, max_completion_tokens=config.max_tokens,
                              native_tools=True, component=request.component, tool_schemas=schemas)
        agent = Agent(
            role=self.run.registry.cards[request.role].title, goal="Complete the task and answer in the required JSON format.",
            backstory=request.system, llm=llm, tools=tools, verbose=False, allow_delegation=False, cache=False,
            max_iter=config.max_task_steps - 1,  # CrewAI adds one forced, tool-free call after the last iteration
            max_retry_limit=0, respect_context_window=False)
        messages: str | list[dict[str, Any]] = request.user
        for attempt in range(config.max_repairs + 1):
            try:
                output = agent.kickoff(messages)
            except EmptyLLMResponseError as exc:  # CrewAI already retried the empty answer once; both calls are counted
                raise AgentFailed("malformed_output", str(exc)[:200]) from None
            known = set(request.known_ids) | set(self.run.record.evidence)
            try:
                answer = request.schema.model_validate(extract_json(output.raw))
                request.validator(answer, known)
                return answer
            except (ValueError, ValidationError) as exc:
                problem = problem_text(exc, known)
                self.run.emitter.emit("output_invalid", agent=request.role, task_id=request.task_id, phase=request.phase,
                                      repair=attempt + 1, problem=problem[:300])
                messages = [m for m in output.messages if m["role"] != "system"]
                messages.append({"role": "user", "content": f"Your reply was invalid: {problem}. "
                                                            "Reply again with ONLY the JSON object in the required format."})
        raise AgentFailed("malformed_output", f"no valid answer after {config.max_repairs} repair(s): {problem[:200]}")


class InvestigationFlow(Flow):
    """The routers return the name of the receiving agent, which is the event its method listens to."""

    investigation: Any = None  # CaseRun
    agents: Any = None  # CrewAgents
    evidence_of: Any = None  # (tool name) -> Evidence, called by code and not by a model

    @start()
    def open_case(self) -> None:
        self.state["next"] = ANALYST

    @listen(or_(open_case, ANALYST))
    def analyse(self) -> None:
        with self.investigation.analysis_step():
            handoff = self.investigation.file_analysis(self.agents.ask(self.investigation.analysis_request()))
        self.state["next"] = handoff.to_agent if handoff else CONCLUDE

    @router(analyse)
    def hand_over(self) -> str:
        return self.state["next"]

    @listen(REVIEWER)
    def review(self) -> None:
        with self.investigation.review_step():
            request = self.investigation.review_request(self.evidence_of("compute_bridge"))
            try:
                critique = self.agents.ask(request)
            except (ModelCallFailed, AgentFailed) as exc:
                logger.warning("run_id=%s critique failed, deterministic verdicts only: %s", self.investigation.run_id, exc)
                critique = None
            revision = self.investigation.file_review(critique)
        self.state["next"] = ANALYST if revision else CONCLUDE

    @router(review)
    def decide(self) -> str:
        return self.state["next"]

    @listen(CONCLUDE)
    def conclude(self) -> None:
        with self.investigation.step(REVIEWER, "conclude"):
            self.investigation.conclude(self.investigation.case_brief() or self.evidence_of("get_case"))


async def investigate(run: CaseRun, *, gateway: ModelGateway, toolbox: McpToolbox) -> None:
    loop = asyncio.get_running_loop()

    def wait(coroutine: Coroutine) -> Any:
        return asyncio.run_coroutine_threadsafe(coroutine, loop).result()

    set_suppress_console_output(True)  # CrewAI prints whole prompts in panels even with verbose=False
    flow = InvestigationFlow(suppress_flow_events=True)
    flow.investigation = run
    flow.agents = CrewAgents(run, gateway, toolbox, wait)
    flow.evidence_of = lambda name: wait(toolbox.for_role(REVIEWER).call(name, case_id=run.case_id))
    await asyncio.to_thread(flow.kickoff)
