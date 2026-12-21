"""The source verification a user can require: an independent check of the order records by the Sales Analyst.

The requirement is enforced by code, not left to a model: the task is created even if the Lead does not delegate it,
the analyst's answer is refused until it cites order records it fetched itself, and a run in which the check is missing
is not a success. Which sales tool to use stays the analyst's choice (pure functions, no model).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from inquestswarm.mcp_tools.evidence import Evidence
from inquestswarm.workflow.state import Finding, Review, Task, current_findings, verdict_for

AGENT = "sales_analyst"
ORDER_CHECK_TOOLS = frozenset({"sales_record_review", "trace_order"})
TASK_TEXT = ("REQUIRED BY THE USER: independently check every order that differs between the two figures against the original "
             "sales records, report what sales shows for it, and cite the order evidence you fetched.")


@dataclass(frozen=True)
class SourceVerification:
    performed: bool
    detail: str
    finding_ids: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    claims: list[str] = field(default_factory=list)


def answer_problem(findings: Iterable, own_evidence: dict[str, Evidence]) -> str | None:
    """Why the analyst's answer is not a verification yet, or ``None``. ``own_evidence``: what this task fetched."""
    looked = {i for i, e in own_evidence.items() if e.tool in ORDER_CHECK_TOOLS}
    if any(looked & set(f.evidence_ids) for f in findings):
        return None
    return ("the user requires a check against the original order records: call sales_record_review or trace_order yourself "
            "and cite that evidence in a finding")


def check(tasks: list[Task], findings: dict[str, Finding], reviews: list[Review], registry: dict[str, Evidence],
          bridge: Evidence | None) -> SourceVerification:
    """Performed only if accepted findings of the verification task cite order records covering every differing order."""
    task_ids = {t.task_id for t in tasks if t.verification}
    accepted = [f for f in current_findings(findings)
                if f.finding_id.split(".")[0] in task_ids and f.agent == AGENT and not f.withdrawn
                and (v := verdict_for(reviews, f)) is not None and v.verdict == "accept"]
    cited = {i: registry[i] for f in accepted for i in f.evidence_ids
             if i in registry and registry[i].tool in ORDER_CHECK_TOOLS}
    if not cited:
        return SourceVerification(False, "no reviewed finding of the Sales Analyst cites any order record")
    if bridge is None:
        return SourceVerification(False, "the differing orders are unknown because the reconciliation bridge is unavailable")
    differing = {r.order_id for r in bridge.rows if r.order_id}
    checked = differing & {r.order_id for e in cited.values() for r in e.rows if r.order_id}
    if missing := differing - checked:
        return SourceVerification(False, f"only {len(checked)} of {len(differing)} differing orders were checked; "
                                         f"missing {', '.join(sorted(missing)[:6])}")
    used = [f for f in accepted if set(f.evidence_ids) & set(cited)]
    return SourceVerification(True, f"all {len(differing)} differing orders were checked against the sales records",
                              [f"{f.finding_id} v{f.version}" for f in used], sorted(cited), [f.claim for f in used])
