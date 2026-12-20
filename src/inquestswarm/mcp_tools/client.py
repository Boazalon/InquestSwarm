"""MCP client: starts the server over stdio, discovers tools, invokes them, enforces allowlists.

    async with McpToolbox.open(db_path, run_id="r1") as toolbox:
        finance = toolbox.for_role("finance_analyst")
        tools = await finance.list_tools()                       # discovery, filtered by allowlist
        evidence = await finance.call("ledger_recognition_shifts", case_id="INV-1001")

The allowlist is checked **before** anything is sent, so a denied call never reaches the server.
Every discovery, call, denial and failure is logged with the run ID, role, tool and duration.
The server subprocess receives only a minimal environment: no API keys can reach it.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import IO, Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import ValidationError

from inquestswarm.mcp_tools.access import ROLE_TOOLS
from inquestswarm.mcp_tools.evidence import Evidence
from inquestswarm.observability import Tracer

logger = logging.getLogger("inquestswarm.mcp_client")


class ToolAccessDenied(PermissionError):
    """The role's allowlist does not include the requested tool."""


class ToolCallFailed(RuntimeError):
    """The tool failed, timed out, or returned something that is not valid evidence."""

    def __init__(self, tool: str, reason: str) -> None:
        super().__init__(f"tool {tool} failed: {reason}")
        self.tool = tool
        self.reason = reason


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    read_only: bool

    def as_openai_tool(self) -> dict[str, Any]:
        """Thin adapter to the OpenAI-compatible function-calling format."""
        return {"type": "function",
                "function": {"name": self.name, "description": self.description, "parameters": self.input_schema}}


@dataclass
class McpToolbox:
    session: ClientSession
    run_id: str
    timeout_s: float = 30.0
    tools: dict[str, ToolSpec] = field(default_factory=dict)
    calls_sent: int = 0  # requests that actually reached the server
    # Failed tool calls per tool, counted at the one place every failure passes (``_log_failure``): once per call, whatever number of
    # log lines and trace events the same failure also produces (the server log, this log and the workflow event each mention it).
    failed_calls: Counter[str] = field(default_factory=Counter)
    tracer: Tracer = field(default_factory=Tracer)  # every call, denial and failure becomes a tool observation when a real one is set

    @classmethod
    @asynccontextmanager
    async def open(cls, db_path: str | Path, *, run_id: str = "-", fault: str | None = None,
                   timeout_s: float = 30.0, errlog: IO[str] | None = None,
                   tracer: Tracer | None = None) -> AsyncIterator[McpToolbox]:
        env = {"INQUEST_RUN_ID": run_id, "INQUEST_FAULT": fault or ""}
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "inquestswarm.mcp_tools.server", "--db", str(db_path)], env=env)
        async with stdio_client(params, errlog=errlog or sys.stderr) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                toolbox = cls(session, run_id, timeout_s)
                if tracer is not None:
                    toolbox.tracer = tracer
                await toolbox.discover()
                yield toolbox

    async def discover(self) -> list[ToolSpec]:
        started = time.perf_counter()
        result = await self.session.list_tools()
        self.tools = {t.name: ToolSpec(t.name, t.description or "", t.inputSchema, t.outputSchema,
                                       bool(t.annotations and t.annotations.readOnlyHint)) for t in result.tools}
        logger.info("run_id=%s mcp_discovery tools=%s duration_ms=%.1f", self.run_id, sorted(self.tools),
                    (time.perf_counter() - started) * 1000)
        return list(self.tools.values())

    def for_role(self, role: str) -> RoleToolbox:
        if role not in ROLE_TOOLS:
            raise KeyError(f"unknown role {role!r}; known: {sorted(ROLE_TOOLS)}")
        missing = ROLE_TOOLS[role] - set(self.tools)
        if missing:  # the allowlist and the server have drifted apart
            raise RuntimeError(f"role {role} allows tools the server does not provide: {sorted(missing)}")
        return RoleToolbox(self, role, ROLE_TOOLS[role])

    async def _call(self, role: str, name: str, arguments: dict[str, Any]) -> Evidence:
        span = self.tracer.tool(name, arguments, role=role, run_id=self.run_id)
        try:
            evidence = await self._invoke(role, name, arguments)
            span.finish({"evidence_id": evidence.evidence_id, "source": evidence.source, "row_count": evidence.row_count,
                         "amount_cents": evidence.amount_cents, "summary": evidence.summary[:300]})
            return evidence
        except ToolCallFailed as exc:
            span.finish(level="ERROR", message=exc.reason)
            raise
        finally:
            span.close()  # only does something when the call was cancelled before either branch finished it

    async def _invoke(self, role: str, name: str, arguments: dict[str, Any]) -> Evidence:
        started = time.perf_counter()
        self.calls_sent += 1
        try:
            result = await self.session.call_tool(name, arguments, read_timeout_seconds=timedelta(seconds=self.timeout_s))
            if result.isError:
                text = " ".join(getattr(c, "text", "") for c in result.content)
                raise ToolCallFailed(name, text or "tool reported an error")
            if result.structuredContent is None:
                raise ToolCallFailed(name, "tool returned no structured content")
            evidence = Evidence.model_validate(result.structuredContent)
        except ToolCallFailed as exc:
            self._log_failure(role, name, arguments, started, exc.reason)
            raise
        except ValidationError as exc:
            self._log_failure(role, name, arguments, started, "malformed evidence")
            raise ToolCallFailed(name, f"malformed evidence: {exc.error_count()} validation error(s)") from None
        except Exception as exc:  # protocol error, timeout or a dead server: one clear failure type
            self._log_failure(role, name, arguments, started, repr(exc))
            raise ToolCallFailed(name, repr(exc)) from exc
        logger.info("run_id=%s role=%s tool=%s args=%s outcome=ok evidence_id=%s duration_ms=%.1f", self.run_id, role,
                    name, arguments, evidence.evidence_id, (time.perf_counter() - started) * 1000)
        return evidence

    def _log_failure(self, role: str, name: str, arguments: dict[str, Any], started: float, reason: str) -> None:
        self.failed_calls[name] += 1
        logger.error("run_id=%s role=%s tool=%s args=%s outcome=failed reason=%s duration_ms=%.1f", self.run_id, role,
                     name, arguments, reason, (time.perf_counter() - started) * 1000)


@dataclass(frozen=True)
class RoleToolbox:
    """The view of the toolbox that one agent role is allowed to see and use."""

    toolbox: McpToolbox
    role: str
    allowed: frozenset[str]

    async def list_tools(self) -> list[ToolSpec]:
        specs = [s for n, s in sorted(self.toolbox.tools.items()) if n in self.allowed]
        logger.info("run_id=%s role=%s tools_visible=%s", self.toolbox.run_id, self.role, [s.name for s in specs])
        return specs

    def openai_tools(self) -> list[dict[str, Any]]:
        return [s.as_openai_tool() for n, s in sorted(self.toolbox.tools.items()) if n in self.allowed]

    async def call(self, name: str, **arguments: Any) -> Evidence:
        if name not in self.allowed:
            logger.warning("run_id=%s role=%s tool=%s outcome=denied", self.toolbox.run_id, self.role, name)
            self.toolbox.tracer.tool(name, arguments, role=self.role, run_id=self.toolbox.run_id).finish(
                level="WARNING", message=f"denied: role {self.role} may not use {name}")
            raise ToolAccessDenied(f"role {self.role!r} may not use tool {name!r}")
        return await self.toolbox._call(self.role, name, arguments)
