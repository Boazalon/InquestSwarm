"""Unit tests for the pure, deterministic rules of the workflow (no model, no MCP, no network)."""

from __future__ import annotations

import pytest

from inquestswarm.evaluation.scorer import SUPPORTING_OBSERVATIONS
from inquestswarm.mcp_tools.evidence import EvidenceRow, make_evidence
from inquestswarm.workflow.answer import assemble_answer, verify_answer
from inquestswarm.workflow.review import (
    CAUSE_FOR_OBSERVATION,
    OBSERVATIONS_FOR_CAUSE,
    check_finding,
    coverage_gaps,
)
from inquestswarm.workflow.state import Finding, current_findings


def row(obs, rid, amount):
    return EvidenceRow(observation=obs, record_id=rid, order_id=rid, amount_cents=amount)


CASE = make_evidence(tool="get_case", source="case", tables=[], args={"case_id": "INV-1"}, summary="gap",
                     rows=[row("reported_figure", "M1", 1000)], gap_cents=300)
SHIFTS = make_evidence(tool="ledger_recognition_shifts", source="finance", tables=[], args={"case_id": "INV-1"},
                       summary="shifts", rows=[row("recognition_shift", "ORD-1", 100), row("recognition_shift", "ORD-2", 200)])
BRIDGE = make_evidence(tool="compute_bridge", source="x", tables=[], args={"case_id": "INV-1"}, summary="bridge",
                       rows=[row("recognition_shift", "ORD-1", 100), row("recognition_shift", "ORD-2", 200)],
                       gap_cents=300, residual_cents=0)
REGISTRY = {e.evidence_id: e for e in (CASE, SHIFTS, BRIDGE)}


def finding(**kw):
    base = dict(finding_id="T1.1", version=1, agent="finance_analyst", task_id="T1", cause="timing_cutoff",
                claim="c", amount_cents=300, evidence_ids=[SHIFTS.evidence_id])
    return Finding(**{**base, **kw})


def test_observation_tables_agree_with_the_scorer():
    # The workflow keeps its own copy (it must not import the scorer); the copies must never drift apart.
    assert {c: set(o) for c, o in OBSERVATIONS_FOR_CAUSE.items() if c != "fx_conversion"} == \
           {c.value: set(o) for c, o in SUPPORTING_OBSERVATIONS.items() if c.value != "fx_conversion"}
    assert CAUSE_FOR_OBSERVATION["recognition_shift"] == "timing_cutoff"


def test_a_finding_that_matches_its_evidence_and_the_bridge_has_no_problems():
    assert check_finding(finding(), REGISTRY, BRIDGE) == []


def test_wrong_amount_is_reported_with_both_numbers():
    problems = check_finding(finding(amount_cents=310), REGISTRY, BRIDGE)
    assert any("300" in p and "310" in p for p in problems)


def test_unknown_evidence_id_is_reported():
    problems = check_finding(finding(evidence_ids=["EV-nope"]), REGISTRY, BRIDGE)
    assert any("EV-nope" in p for p in problems)


def test_evidence_of_the_wrong_kind_is_reported():
    problems = check_finding(finding(cause="refund_netting"), REGISTRY, BRIDGE)
    assert any("refund_not_netted" in p for p in problems)


def test_evidence_that_misses_records_the_bridge_attributes_to_the_cause_is_reported():
    partial = make_evidence(tool="ledger_recognition_shifts", source="finance", tables=[], args={"x": 1},
                            summary="s", rows=[row("recognition_shift", "ORD-1", 100)])
    registry = {**REGISTRY, partial.evidence_id: partial}
    problems = check_finding(finding(amount_cents=100, evidence_ids=[partial.evidence_id]), registry, BRIDGE)
    assert any("ORD-2" in p and "bridge" in p for p in problems)


def test_without_a_bridge_only_the_evidence_itself_is_checked():
    assert check_finding(finding(), REGISTRY, None) == []
    assert check_finding(finding(amount_cents=1), REGISTRY, None) != []


def test_a_finding_without_a_cause_needs_only_existing_evidence():
    ok = finding(cause=None, amount_cents=None, evidence_ids=[CASE.evidence_id])
    assert check_finding(ok, REGISTRY, BRIDGE) == []
    assert check_finding(ok.model_copy(update={"evidence_ids": ["EV-x"]}), REGISTRY, BRIDGE) != []


def test_a_cause_finding_must_state_an_amount():
    assert any("amount" in p for p in check_finding(finding(amount_cents=None), REGISTRY, BRIDGE))


def test_coverage_gap_when_the_bridge_attributes_records_no_finding_covers():
    gaps = coverage_gaps([finding(cause=None, amount_cents=None)], BRIDGE)
    assert [(g.observation, g.cause, g.amount_cents, g.capability) for g in gaps] == [
        ("recognition_shift", "timing_cutoff", 300, "revenue_recognition_timing")]
    assert gaps[0].bridge_evidence_id == BRIDGE.evidence_id
    assert coverage_gaps([finding()], BRIDGE) == []


def test_current_findings_keeps_the_latest_version_only():
    v1, v2 = finding(), finding(version=2, amount_cents=300)
    other = finding(finding_id="T2.1", task_id="T2")
    latest = current_findings({v1.key: v1, v2.key: v2, other.key: other})
    assert [(f.finding_id, f.version) for f in latest] == [("T1.1", 2), ("T2.1", 1)]


# --- final answer -------------------------------------------------------------------------------

def test_answer_is_assembled_from_findings_and_never_from_model_arithmetic():
    answer, notes = assemble_answer("explained", [finding()], CASE, BRIDGE)
    assert answer == {"outcome": "explained", "gap_cents": 300, "unexplained_cents": 0,
                      "causes": [{"cause": "timing_cutoff", "amount_cents": 300, "evidence_ids": [SHIFTS.evidence_id]}],
                      "evidence_ids": [CASE.evidence_id, BRIDGE.evidence_id]}
    assert notes == []


def test_a_cause_claimed_twice_is_kept_once():
    twin = finding(finding_id="T2.1", task_id="T2")
    answer, notes = assemble_answer("explained", [finding(), twin], CASE, BRIDGE)
    assert len(answer["causes"]) == 1 and any("T2.1" in n for n in notes)


def test_verification_agrees_with_a_consistent_answer():
    answer, _ = assemble_answer("explained", [finding()], CASE, BRIDGE)
    assert verify_answer(answer, CASE, BRIDGE) == []


@pytest.mark.parametrize(("outcome", "findings", "fragment"), [
    ("no_discrepancy", [], "material"),        # gap 300 is below materiality, so this one is fine -> see below
])
def test_no_discrepancy_requires_an_immaterial_gap(outcome, findings, fragment):
    big = make_evidence(tool="get_case", source="case", tables=[], args={}, summary="", rows=[], gap_cents=90_000)
    answer, _ = assemble_answer(outcome, findings, big, None)
    assert any(fragment in p for p in verify_answer(answer, big, None))
    small_answer, _ = assemble_answer("no_discrepancy", [], CASE, None)
    assert verify_answer(small_answer, CASE, None) == []


def test_explained_requires_nothing_left_over_and_agreement_with_the_bridge():
    answer, _ = assemble_answer("explained", [], CASE, BRIDGE)
    problems = verify_answer(answer, CASE, BRIDGE)
    assert any("explained" in p for p in problems) and any("residual" in p for p in problems)


def test_insufficient_evidence_requires_a_material_unexplained_amount():
    answer, _ = assemble_answer("insufficient_evidence", [finding()], CASE, BRIDGE)
    assert any("insufficient_evidence" in p for p in verify_answer(answer, CASE, BRIDGE))
