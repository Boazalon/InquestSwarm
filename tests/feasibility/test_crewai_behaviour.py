"""Characterization of CrewAI 1.15.54 behaviour that decided the design of the framework comparison.

These tests pin what the installed version does, not what we would like it to do. If an upgrade changes one of them,
the matching decision in ``docs/framework-comparison.md`` has to be revisited. Offline: a fake LLM, the real MCP server.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("crewai", reason="requires the 'comparison' dependency group")

from crewai import Agent  # noqa: E402
from crewai.flow.flow import Flow, start  # noqa: E402
from crewai.llms.base_llm import BaseLLM  # noqa: E402
from crewai.mcp import MCPServerStdio  # noqa: E402
from crewai.tools import BaseTool  # noqa: E402

from inquestswarm.synthetic.generate import generate  # noqa: E402


class RecordingLLM(BaseLLM):
    """Calls the first offered tool once, then replies with the scripted texts in order."""

    llm_type: str = "characterization"
    replies: list[str]
    seen: list[tuple[list[dict[str, Any]], list[str]]] = []

    def call(self, messages: Any, tools: list[dict[str, Any]] | None = None, **_: Any) -> Any:
        names = [t["function"]["name"] for t in tools or []]
        self.seen.append(([dict(m) for m in messages], names))
        if len(self.seen) == 1:
            return [{"id": "c1", "type": "function", "function": {"name": names[0], "arguments": '{"case_id": "INV-1001"}'}}]
        return self.replies.pop(0)

    def supports_function_calling(self) -> bool:
        return True


class Lookup(BaseTool):
    name: str = "lookup"
    description: str = "Look up a case."

    def _run(self, **kwargs: Any) -> str:
        return "TOOL-RESULT"


def not_json(output: Any) -> tuple[bool, str]:
    return (True, output.raw) if output.raw.startswith("{") else (False, "FEEDBACK: not JSON")


def agent(llm: RecordingLLM, **kwargs: Any) -> Agent:
    return Agent(role="Analyst", goal="g", backstory="b", llm=llm, verbose=False, max_retry_limit=0,
                 respect_context_window=False, **kwargs)


def test_native_mcp_integration_loses_the_mcp_tool_names(tmp_path: Path):
    generate(tmp_path / "db.sqlite", tmp_path / "expected.json")
    llm = RecordingLLM(model="fake/model", replies=['{"ok": true}'], seen=[])
    server = MCPServerStdio(command=sys.executable,
                            args=["-m", "inquestswarm.mcp_tools.server", "--db", str(tmp_path / "db.sqlite")])

    agent(llm, mcps=[server]).kickoff("Investigate INV-1001")

    offered = llm.seen[0][1]
    assert len(offered) == 9  # the server's tools are all there
    assert not any("get_case" in name or "ledger" in name for name in offered)  # but none can be told apart by name


def test_guardrail_retry_restarts_without_tool_results_or_feedback():
    llm = RecordingLLM(model="fake/model", replies=["not json", '{"ok": true}'], seen=[])

    agent(llm, tools=[Lookup()], guardrail=not_json, guardrail_max_retries=1).kickoff("Investigate INV-1001")

    retry_messages = llm.seen[2][0]
    assert [m["role"] for m in retry_messages] == ["system", "user"]
    assert not any("FEEDBACK" in m["content"] or "TOOL-RESULT" in m["content"] for m in retry_messages)


def test_guardrail_retry_crashes_under_async_kickoff_inside_a_flow():
    llm = RecordingLLM(model="fake/model", replies=["not json", '{"ok": true}'], seen=[])
    subject = agent(llm, tools=[Lookup()], guardrail=not_json, guardrail_max_retries=1)

    class AsyncStep(Flow):
        @start()
        async def step(self) -> None:
            await subject.kickoff_async("Investigate INV-1001")

    with pytest.raises(AttributeError, match="coroutine"):
        AsyncStep().kickoff()
