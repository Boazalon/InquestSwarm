"""Tracing of the graph nodes: one agent observation per node execution, named after the agent and the task.

Kept apart from ``graph.py`` so the workflow code does not change shape when the tracing does. ``traced`` wraps a node function; the
wrapper opens the observation, runs the node, then records a small summary of what the node returned (never the whole state).
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import Any

from inquestswarm.observability import Tracer

NodeFn = Callable[[Any], Awaitable[dict[str, Any]]]


def node_label(node: str, arg: Any) -> tuple[str, dict[str, Any]]:
    """Observation name and metadata for a node execution. ``arg`` is the shared state, or the payload of a specialist task."""
    if node == "specialist":
        task = arg["task"]
        return f"{task.agent}:{task.task_id}", {
            "agent": task.agent, "task_id": task.task_id, "origin": task.origin, "wave": task.wave, "question": task.question,
            "referral_id": task.referral_id, "trigger_evidence": task.trigger_evidence_id, "revises": task.prior_finding_key}
    lead = {"agent": "lead_investigator"}
    if node == "plan":
        return "lead_investigator:plan", {**lead, "case_id": arg["case_id"]}
    if node in ("route_referrals", "route_gaps"):
        pending = sum(1 for r in arg["referrals"].values() if r.status == "pending")
        return "lead_investigator:route", {**lead, "after_review": node == "route_gaps", "pending_referrals": pending}
    if node == "review":
        return f"evidence_reviewer:review-{arg['revision_round'] + 1}", {"agent": "evidence_reviewer", "round": arg["revision_round"] + 1}
    return "lead_investigator:report", lead


def node_summary(node: str, update: dict[str, Any]) -> tuple[dict[str, Any], str | None, str | None]:
    """What a node did, as (output, level, status message)."""
    out: dict[str, Any] = {}
    level = message = None
    if node == "specialist":
        timing = update["timings"][0]
        out = {"outcome": timing.outcome, "findings": [f"{f.finding_id}@v{f.version}:{f.cause}" for f in update["findings"].values()],
               "referrals": list(update["referrals"]), "evidence": list(update["evidence"]),
               "failures": [f"{f.kind}: {f.detail}" for f in update["failures"]]}
        if timing.outcome != "done":
            level, message = "WARNING", f"task {timing.outcome}"
    elif node == "review":
        review = update["reviews"][0] if update.get("reviews") else None
        if review is not None:
            out = {"round": review.round, "llm_critique": review.llm_critique,
                   "verdicts": {f"{v.finding_id}@v{v.version}": v.verdict for v in review.verdicts},
                   "coverage_gaps": [g.observation for g in review.gaps], "revision_tasks": [t.task_id for t in update["tasks"]]}
            if review.llm_critique == "failed":
                level, message = "WARNING", "critique failed; deterministic verdicts only"
    elif node in ("route_referrals", "route_gaps"):
        out = {"referrals": {k: r.status for k, r in update.get("referrals", {}).items()},
               "tasks": [f"{t.task_id}->{t.agent}" for t in update.get("tasks", [])]}
    elif node == "plan":
        out = {"tasks": [f"{t.task_id}->{t.agent}" for t in update.get("tasks", [])], "status": update.get("status")}
        if update.get("status") == "failed":
            level, message = "ERROR", "the case brief could not be read"
    else:  # report
        answer = update.get("answer") or {}
        out = {"status": update.get("status"), "outcome": answer.get("outcome"), "unexplained_cents": answer.get("unexplained_cents"),
               "verification_problems": update.get("verification", []), "limitations": len(update.get("limitations", []))}
        if update.get("status") in ("degraded", "budget_exhausted"):
            level, message = "WARNING", str(update.get("status"))
    if update.get("failures") and level is None:
        level, message = "WARNING", f"{len(update['failures'])} failure(s) during this step"
    if update.get("budget_exhausted"):
        level, message = "WARNING", "budget exhausted"
    return out, level, message


def traced(tracer: Tracer, node: str, fn: NodeFn) -> NodeFn:
    """``fn`` wrapped so that every execution is an agent observation. ``functools.wraps`` keeps the signature LangGraph inspects."""

    @functools.wraps(fn)
    async def wrapper(arg: Any) -> dict[str, Any]:
        name, metadata = node_label(node, arg)
        with tracer.agent(name, **metadata) as span:
            update = await fn(arg)
            output, level, message = node_summary(node, update)
            span.finish(output, level=level, message=message)
            return update

    return wrapper
