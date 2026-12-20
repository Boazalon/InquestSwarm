"""Deterministic evidence checks used by the Evidence Reviewer (no model, no I/O).

A finding is checked against the evidence it cites and against the independent bridge:
1. every cited evidence ID exists;
2. the cited evidence contains rows of an observation that can show the claimed cause;
3. the claimed amount equals the signed sum of those rows;
4. the bridge attributes exactly the same records to that observation (nothing missing, nothing extra).

The cause<->observation table below deliberately duplicates the scorer's: the workflow must not
import anything that can reach the ground truth. A test asserts the two tables agree.
"""

from __future__ import annotations

from collections.abc import Mapping

from inquestswarm.mcp_tools.access import ROLE_TOOLS, TOOL_OBSERVATIONS
from inquestswarm.mcp_tools.evidence import Evidence, EvidenceRow
from inquestswarm.workflow.state import CoverageGap, Finding, Review, verdict_for

OBSERVATIONS_FOR_CAUSE: dict[str, frozenset[str]] = {
    "timing_cutoff": frozenset({"recognition_shift"}),
    "refund_netting": frozenset({"refund_not_netted"}),
    "scope_filter": frozenset({"not_in_ledger"}),
    "duplicate_load": frozenset({"duplicate_rows"}),
    "fx_conversion": frozenset({"fx_difference"}),
}
CAUSE_FOR_OBSERVATION: dict[str, str] = {o: c for c, obs in OBSERVATIONS_FOR_CAUSE.items() for o in obs}

# Which registered capability can examine the records behind an observation.
CAPABILITY_FOR_OBSERVATION: dict[str, str] = {
    "recognition_shift": "revenue_recognition_timing",
    "refund_not_netted": "refund_ledger_treatment",
    "not_in_ledger": "ledger_coverage",
    "duplicate_rows": "etl_duplicate_loads",
}


CAUSE_CAPABILITY: dict[str, str] = {
    cause: CAPABILITY_FOR_OBSERVATION[obs] for cause, observations in OBSERVATIONS_FOR_CAUSE.items()
    for obs in observations if obs in CAPABILITY_FOR_OBSERVATION}


def observable_causes(role: str) -> frozenset[str]:
    """Causes a role may claim: those whose supporting rows at least one of the role's tools can produce."""
    seen = {o for tool in ROLE_TOOLS.get(role, ()) for o in TOOL_OBSERVATIONS.get(tool, ())}
    return frozenset(cause for cause, observations in OBSERVATIONS_FOR_CAUSE.items() if observations & seen)


def dismissal_problem(covered_by: str | None, capability: str, findings: list[Finding], reviews: list[Review]) -> str | None:
    """Why a referral may not be dismissed, or None when an accepted finding of the same capability covers it.

    A finding the reviewer has not accepted is a claim, not a fact: a referral that exists to test it cannot be
    dropped on its strength.
    """
    if not covered_by:
        return "the dismissal names no finding that covers the referral (covered_by)"
    target = next((f for f in findings if f.finding_id == covered_by), None)
    if target is None:
        return f"the dismissal cites an unknown finding {covered_by!r}"
    verdict = verdict_for(reviews, target)
    if verdict is None or verdict.verdict != "accept":
        return f"finding {covered_by} is not accepted by the reviewer (still unverified), so it cannot replace the referral"
    if target.cause is None:
        return f"finding {covered_by} claims no cause, so it does not answer the referral"
    if CAUSE_CAPABILITY.get(target.cause) != capability:
        return (f"finding {covered_by} ({target.cause}) answers a different capability "
                f"({CAUSE_CAPABILITY.get(target.cause)}) than the referral needs ({capability})")
    return None


def _supporting_rows(cause: str, evidence: list[Evidence]) -> dict[tuple[str, str], EvidenceRow]:
    wanted = OBSERVATIONS_FOR_CAUSE[cause]
    return {(r.observation, r.record_id): r for e in evidence for r in e.rows if r.observation in wanted}


def check_finding(finding: Finding, registry: Mapping[str, Evidence], bridge: Evidence | None) -> list[str]:
    """Problems with one finding; an empty list means every deterministic check passed."""
    problems: list[str] = []
    missing = [e for e in finding.evidence_ids if e not in registry]
    if missing:
        problems.append(f"cited evidence does not exist: {', '.join(missing)}")
    if finding.cause is None:
        return problems
    if finding.amount_cents is None:
        problems.append("a cause claim must state amount_cents (copy the amount_cents of the cited evidence)")
    cited = [registry[e] for e in finding.evidence_ids if e in registry]
    rows = _supporting_rows(finding.cause, cited)
    kinds = sorted(OBSERVATIONS_FOR_CAUSE[finding.cause])
    if not rows:
        problems.append(f"cited evidence has no rows of kind {', '.join(kinds)}, which is what can show {finding.cause}")
        return problems
    total = sum(r.amount_cents or 0 for r in rows.values())
    if finding.amount_cents is not None and total != finding.amount_cents:
        problems.append(f"cited evidence adds up to {total} cents but the finding claims {finding.amount_cents}")
    if bridge is not None:
        attributed = {r.record_id: r for r in bridge.rows if r.observation in OBSERVATIONS_FOR_CAUSE[finding.cause]}
        cited_records = {rid for _, rid in rows}
        absent = sorted(set(attributed) - cited_records)
        extra = sorted(cited_records - set(attributed))
        if absent:
            problems.append(
                f"the bridge attributes {len(attributed)} record(s) ({sum(r.amount_cents or 0 for r in attributed.values())} "
                f"cents) to {', '.join(kinds)}; the cited evidence misses {len(absent)} of them (e.g. {absent[0]})")
        if extra:
            problems.append(f"the bridge does not attribute {len(extra)} cited record(s) to {', '.join(kinds)} "
                            f"(e.g. {extra[0]})")
    return problems


def coverage_gaps(findings: list[Finding], bridge: Evidence) -> list[CoverageGap]:
    """Observations the bridge attributes records to that no finding claims the cause of."""
    claimed = {f.cause for f in findings if f.cause}
    gaps = []
    for observation, cause in CAUSE_FOR_OBSERVATION.items():
        rows = [r for r in bridge.rows if r.observation == observation]
        if rows and cause not in claimed and observation in CAPABILITY_FOR_OBSERVATION:
            gaps.append(CoverageGap(observation=observation, cause=cause,
                                    amount_cents=sum(r.amount_cents or 0 for r in rows),
                                    capability=CAPABILITY_FOR_OBSERVATION[observation],
                                    bridge_evidence_id=bridge.evidence_id))
    return gaps
