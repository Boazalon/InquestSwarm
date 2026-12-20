"""Assemble and verify the final investigation answer (deterministic, no model).

The Lead Investigator decides the outcome and which accepted findings to include. Amounts and
evidence IDs are copied from those findings and the case brief, so the numbers are never a model's
arithmetic. ``verify_answer`` then cross-checks the result against the reviewer's independent bridge.
"""

from __future__ import annotations

from typing import Any

from inquestswarm.mcp_tools.evidence import Evidence
from inquestswarm.policy import MATERIALITY_CENTS
from inquestswarm.workflow.state import Finding


def assemble_answer(outcome: str, findings: list[Finding], case: Evidence,
                    bridge: Evidence | None) -> tuple[dict[str, Any], list[str]]:
    """Build the answer dict (the scorer's input shape) and notes about findings that were left out."""
    notes: list[str] = []
    causes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for f in sorted(findings, key=lambda f: f.finding_id):
        if f.cause is None or f.amount_cents is None:
            continue
        if f.cause in seen:
            notes.append(f"finding {f.finding_id} dropped: cause {f.cause} is already claimed (no double counting)")
            continue
        seen.add(f.cause)
        causes.append({"cause": f.cause, "amount_cents": f.amount_cents, "evidence_ids": list(f.evidence_ids)})
    gap = case.gap_cents or 0
    evidence_ids = [case.evidence_id] + ([bridge.evidence_id] if bridge is not None else [])
    return ({"outcome": outcome, "gap_cents": gap, "unexplained_cents": gap - sum(c["amount_cents"] for c in causes),
             "causes": causes, "evidence_ids": evidence_ids}, notes)


def default_outcome(findings: list[Finding], case: Evidence) -> str:
    """Rule-based outcome, used only when the Lead Investigator cannot produce a valid report."""
    gap = case.gap_cents or 0
    explained = sum(f.amount_cents or 0 for f in findings if f.cause and f.amount_cents is not None)
    if abs(gap) <= MATERIALITY_CENTS and not findings:
        return "no_discrepancy"
    return "explained" if findings and gap - explained == 0 else "insufficient_evidence"


def settle_outcome(answer: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Never let an answer call an unexplained discrepancy explained.

    ``explained`` is a claim the numbers can contradict: it needs at least one cause and nothing left over. The Lead may propose it, but
    when the answer assembled from its own findings says otherwise (run 4: ``explained`` with the whole gap unexplained), the outcome is
    replaced by the one the numbers support. Returns a corrected copy and a note, or the answer itself and ``None``.
    """
    if answer["outcome"] != "explained" or (answer["causes"] and answer["unexplained_cents"] == 0):
        return answer, None
    corrected = "no_discrepancy" if not answer["causes"] and abs(answer["gap_cents"]) <= MATERIALITY_CENTS else "insufficient_evidence"
    note = (f"the Lead proposed 'explained', but {answer['unexplained_cents']} of the {answer['gap_cents']} cents remain unexplained "
            f"with {len(answer['causes'])} cause(s); the outcome was corrected to '{corrected}' by rule")
    return {**answer, "outcome": corrected}, note


def verify_answer(answer: dict[str, Any], case: Evidence, bridge: Evidence | None) -> list[str]:
    """Consistency of the answer with the case brief, the policy and the independent bridge."""
    problems: list[str] = []
    outcome, gap, unexplained = answer["outcome"], answer["gap_cents"], answer["unexplained_cents"]
    material = abs(gap) > MATERIALITY_CENTS
    if gap != case.gap_cents:
        problems.append(f"gap {gap} differs from the case brief {case.gap_cents}")
    if outcome == "no_discrepancy" and (material or answer["causes"]):
        problems.append(f"no_discrepancy needs an immaterial gap (<= {MATERIALITY_CENTS}) and no causes; "
                        f"gap is {gap} with {len(answer['causes'])} cause(s)")
    if outcome == "explained" and (unexplained != 0 or not answer["causes"]):
        problems.append(f"explained needs at least one cause and nothing left over; {unexplained} cents unexplained")
    if outcome == "insufficient_evidence" and abs(unexplained) <= MATERIALITY_CENTS:
        problems.append(f"insufficient_evidence needs a material unexplained amount; only {unexplained} cents unexplained")
    if bridge is not None and bridge.residual_cents is not None and unexplained != bridge.residual_cents:
        problems.append(f"the bridge residual is {bridge.residual_cents} cents but the answer leaves {unexplained} unexplained")
    return problems
