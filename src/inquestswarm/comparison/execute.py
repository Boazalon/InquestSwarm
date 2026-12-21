"""Run one comparison case in one framework and record the same facts for both.

The framework module supplies ``investigate(run, gateway=..., toolbox=...)``; everything measured (status, calls,
tokens, wall time) is taken here, identically. A run that fails is a result, not an exception: it is recorded with
its status so that a measured comparison never silently loses a failed attempt.
"""

from __future__ import annotations

import importlib
import logging
import time
from dataclasses import dataclass
from typing import Any

from inquestswarm.comparison.case_run import CaseRun, Handoff
from inquestswarm.llm import BudgetExhausted, ModelCallFailed, ModelGateway, UsageTotals
from inquestswarm.mcp_tools.client import McpToolbox, ToolCallFailed
from inquestswarm.mcp_tools.evidence import Evidence
from inquestswarm.workflow.runtime import AgentFailed
from inquestswarm.workflow.state import Finding, Review

logger = logging.getLogger("inquestswarm.comparison")

FRAMEWORK_MODULES = {"langgraph": "inquestswarm.comparison.langgraph_flow", "crewai": "inquestswarm.comparison.crewai_flow"}


@dataclass(frozen=True)
class Case:
    scenario: str
    case_id: str
    controlled_flaw: bool  # the same case is flawed in both frameworks, to show a revision


CASES = (Case("S1", "INV-1001", True), Case("S2", "INV-1002", False), Case("S3", "INV-1003", False))


@dataclass
class ComparisonResult:
    framework: str
    case_id: str
    run_id: str
    status: str  # completed | failed | budget_exhausted | crashed
    error: str
    answer: dict[str, Any] | None
    evidence: dict[str, Evidence]
    findings: list[Finding]
    reviews: list[Review]
    handoffs: list[Handoff]
    revisions: int
    controlled_flaw: bool
    problems: list[str]
    tool_failures: list[str]
    calls: int  # attempts that reserved budget, retries included
    denied: int
    usage: UsageTotals  # successful calls only
    usage_by_agent: dict[str, UsageTotals]
    elapsed_s: float


async def execute(framework: str, case_id: str, *, gateway: ModelGateway, toolbox: McpToolbox, run_id: str,
                  controlled_flaw: bool) -> ComparisonResult:
    """One case, one framework, one fresh state. ``gateway`` must be new for this run: its budget and usage are the run's."""
    investigate = importlib.import_module(FRAMEWORK_MODULES[framework]).investigate  # crewai is imported only if asked for
    run = CaseRun(case_id, run_id=run_id, controlled_flaw=controlled_flaw)
    status, error = "completed", ""
    logger.info("run_id=%s framework=%s case=%s model=%s budget=%d controlled_flaw=%s start", run_id, framework, case_id,
                gateway.model, gateway.budget.limit, controlled_flaw)
    started = time.perf_counter()
    try:
        await investigate(run, gateway=gateway, toolbox=toolbox)
    except BudgetExhausted as exc:
        status, error = "budget_exhausted", str(exc)
    except (AgentFailed, ModelCallFailed, ToolCallFailed) as exc:
        status, error = "failed", f"{type(exc).__name__}: {exc}"[:300]
    except Exception as exc:  # a framework that breaks is a comparison result too, with its traceback in the log
        status, error = "crashed", f"{type(exc).__name__}: {exc}"[:300]
        logger.exception("run_id=%s framework=%s case=%s crashed", run_id, framework, case_id)
    elapsed = time.perf_counter() - started
    logger.info("run_id=%s framework=%s case=%s end status=%s calls=%d elapsed_s=%.1f %s", run_id, framework, case_id, status,
                gateway.budget.used, elapsed, error)
    return ComparisonResult(
        framework=framework, case_id=case_id, run_id=run_id, status=status, error=error,
        answer=run.answer if status == "completed" else None, evidence=run.evidence(),
        findings=sorted(run.findings.values(), key=lambda f: (f.finding_id, f.version)), reviews=run.reviews,
        handoffs=run.handoffs, revisions=run.revisions, controlled_flaw=run.controlled_flaw_injected, problems=run.problems,
        tool_failures=[f.detail for f in run.record.failures], calls=gateway.budget.used, denied=gateway.budget.denied,
        usage=gateway.usage.total, usage_by_agent=gateway.usage.by_agent(), elapsed_s=elapsed)
