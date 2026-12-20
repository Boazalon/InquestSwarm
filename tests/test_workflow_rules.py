"""Unit tests for the pure, deterministic rules of the workflow (no model, no MCP, no network)."""

from __future__ import annotations

import pytest

from inquestswarm.evaluation.scorer import SUPPORTING_OBSERVATIONS
from inquestswarm.mcp_tools.evidence import EvidenceRow, make_evidence
from inquestswarm.workflow.answer import assemble_answer, settle_outcome, verify_answer
from inquestswarm.mcp_tools.access import ROLE_TOOLS, TOOL_OBSERVATIONS
from inquestswarm.workflow import prompts
from inquestswarm.workflow.config import WorkflowConfig
from inquestswarm.workflow.registry import AgentRegistry
from inquestswarm.workflow.review import (
    CAUSE_FOR_OBSERVATION,
    OBSERVATIONS_FOR_CAUSE,
    check_finding,
    coverage_gaps,
    dismissal_problem,
    duplicate_referrals,
    invented_evidence_refs,
    observable_causes,
)
from inquestswarm.workflow.state import Finding, FindingVerdict, Referral, ReferralRecord, Review, current_findings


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


def test_an_unexplained_discrepancy_is_never_reported_as_explained():
    """Run 4: the Lead said `explained`, the answer itself left the whole (material) gap unexplained."""
    run4 = make_evidence(tool="get_case", source="case", tables=[], args={}, summary="", rows=[], gap_cents=296_650)
    answer, _ = assemble_answer("explained", [], run4, BRIDGE)
    assert answer["unexplained_cents"] == 296_650
    settled, note = settle_outcome(answer)
    assert settled["outcome"] == "insufficient_evidence" and settled["unexplained_cents"] == 296_650
    assert note and "explained" in note and "296650" in note
    assert answer["outcome"] == "explained", "the input is not modified"


def test_a_partly_explained_gap_is_not_explained_either():
    big = make_evidence(tool="get_case", source="case", tables=[], args={}, summary="", rows=[], gap_cents=90_000)
    answer, _ = assemble_answer("explained", [finding()], big, None)  # one cause of 300 cents
    settled, note = settle_outcome(answer)
    assert settled["outcome"] == "insufficient_evidence" and settled["causes"] == answer["causes"] and note


def test_explained_without_any_cause_is_corrected_even_when_the_gap_is_immaterial():
    zero = make_evidence(tool="get_case", source="case", tables=[], args={}, summary="", rows=[], gap_cents=0)
    answer, _ = assemble_answer("explained", [], zero, None)
    settled, note = settle_outcome(answer)
    assert settled["outcome"] == "no_discrepancy" and note


def test_a_consistent_answer_is_left_alone():
    explained, _ = assemble_answer("explained", [finding()], CASE, BRIDGE)
    assert settle_outcome(explained) == (explained, None)
    abstained, _ = assemble_answer("insufficient_evidence", [], make_evidence(
        tool="get_case", source="case", tables=[], args={}, summary="", rows=[], gap_cents=90_000), None)
    assert settle_outcome(abstained)[1] is None


# --- reliability rules learned from the second live run -----------------------------------------------

def test_the_initial_output_allowance_is_1400_tokens_and_a_retry_is_capped():
    config = WorkflowConfig()
    assert config.max_tokens == 1400 and config.max_tokens_cap == 2048 and config.max_repairs == 1


def test_every_tool_of_every_role_has_a_declared_observation_set():
    assert {t for tools in ROLE_TOOLS.values() for t in tools} <= set(TOOL_OBSERVATIONS)


def test_a_role_may_claim_only_causes_that_its_tools_can_show():
    assert observable_causes("sales_analyst") == frozenset()  # sales_record_review is descriptive: it shows no cause
    assert observable_causes("finance_analyst") == {"timing_cutoff", "refund_netting", "scope_filter"}
    assert observable_causes("bi_analyst") == {"duplicate_load"}
    assert all("fx_conversion" not in observable_causes(r) for r in ROLE_TOOLS)  # no tool can show it


def test_specialist_prompts_list_only_the_causes_the_role_can_claim():
    registry = AgentRegistry()
    sales, finance = (prompts.specialist_system(r, registry) for r in ("sales_analyst", "finance_analyst"))
    assert "scope_filter  " in finance and "timing_cutoff" in finance
    assert "scope_filter  " not in sales and "timing_cutoff  " not in sales
    assert "cannot claim any cause" in sales and "cause: null" in sales
    assert "withdrawn" in sales  # the revision format offers the withdrawal


def test_every_system_prompt_asks_for_a_concise_structured_reply():
    registry = AgentRegistry()
    texts = [prompts.specialist_system(r, registry) for r in ("sales_analyst", "finance_analyst", "bi_analyst")]
    texts += [prompts.lead_plan_system(registry), prompts.lead_route_system(registry), prompts.lead_report_system(),
              prompts.reviewer_system()]
    for text in texts:
        assert prompts.CONCISE in text, text[:60]
    assert "at most" in prompts.CONCISE and "no commentary" in prompts.CONCISE


def accepted_review(finding_id="T9.1", version=1):
    verdict = FindingVerdict(finding_id=finding_id, version=version, verdict="accept", reason="ok")
    return Review(round=1, verdicts=[verdict])


def test_a_dismissal_needs_an_accepted_finding_that_answers_the_same_capability():
    covering = finding(finding_id="T9.1", cause="scope_filter")  # scope_filter <-> ledger_coverage
    reviews = [accepted_review()]
    assert dismissal_problem("T9.1", "ledger_coverage", [covering], reviews) is None
    assert "names no finding" in dismissal_problem(None, "ledger_coverage", [covering], reviews)
    assert "unknown finding" in dismissal_problem("T7.7", "ledger_coverage", [covering], reviews)
    assert "not accepted" in dismissal_problem("T9.1", "ledger_coverage", [covering], [])  # unreviewed = unverified
    assert "not accepted" in dismissal_problem("T9.1", "ledger_coverage", [covering], [Review(round=1, verdicts=[
        FindingVerdict(finding_id="T9.1", version=1, verdict="revise", reason="no")])])
    assert "different capability" in dismissal_problem("T9.1", "revenue_recognition_timing", [covering], reviews)
    assert "claims no cause" in dismissal_problem("T9.2", "ledger_coverage", [finding(finding_id="T9.2", cause=None, amount_cents=None)],
                                                  [accepted_review("T9.2")])


def test_a_withdrawn_finding_is_never_a_cause_claim():
    withdrawn = finding(cause=None, amount_cents=None, withdrawn=True, withdrawal_reason="not supported")
    assert withdrawn.withdrawn and check_finding(withdrawn, REGISTRY, BRIDGE) == []
    assert [g.observation for g in coverage_gaps([withdrawn], BRIDGE)] == ["recognition_shift"]  # the gap re-opens


# --- hallucinated evidence references in reviewer feedback (run 3) --------------------------------------------

REAL_ID = "EV-4a01670d767f"


def test_invented_evidence_ids_are_found_in_every_text_of_a_verdict():
    texts = ["missing EV-REFUND-001 in the claim", "EV-EXCLUDED-001", REAL_ID, "a ledger check of refunds"]
    assert invented_evidence_refs(texts, {REAL_ID}) == ["EV-REFUND-001", "EV-EXCLUDED-001"]


def test_real_evidence_ids_and_plain_words_are_not_flagged():
    assert invented_evidence_refs([f"cite {REAL_ID}", "EVidence of refunds", "pre-EV words", ""], {REAL_ID}) == []


def test_each_invented_id_is_reported_once_in_order_of_appearance():
    assert invented_evidence_refs(["EV-A-1 and EV-B-2", "EV-A-1"], set()) == ["EV-A-1", "EV-B-2"]


# --- repeated referrals on the same evidence and capability (run 3) --------------------------------------------

def referral_record(rid, capability="sales_refunds", evidence="EV-617e653c862a", status="pending"):
    return ReferralRecord(referral_id=rid, from_agent="sales_analyst", finding_key=None, status=status,
                          referral=Referral(capability=capability, reason="r", evidence_id=evidence))


def test_a_referral_repeating_a_settled_one_is_a_duplicate_of_it():
    settled = {"R-T1.1v2": referral_record("R-T1.1v2", status="delegated")}
    pending = {"R-T1.1v3": referral_record("R-T1.1v3")}
    assert duplicate_referrals(pending, settled) == {"R-T1.1v3": "R-T1.1v2"}


def test_the_same_capability_on_other_evidence_or_other_capability_on_the_same_evidence_is_new():
    settled = {"R1": referral_record("R1", status="delegated")}
    pending = {"R2": referral_record("R2", evidence="EV-other00000000"), "R3": referral_record("R3", capability="ledger_coverage")}
    assert duplicate_referrals(pending, settled) == {}


def test_within_one_batch_the_first_referral_is_kept_and_the_repeats_are_duplicates():
    pending = {rid: referral_record(rid) for rid in ("R-T5.1v2", "R-T1.1v3", "R-T1.1v4")}
    assert duplicate_referrals(pending, {}) == {"R-T5.1v2": "R-T1.1v3", "R-T1.1v4": "R-T1.1v3"}  # sorted by id: T1.1v3 first


def test_a_referral_that_was_dismissed_or_unresolved_before_also_counts_as_settled():
    for status in ("dismissed", "unresolved", "skipped"):
        assert duplicate_referrals({"R2": referral_record("R2")}, {"R1": referral_record("R1", status=status)}) == {"R2": "R1"}
