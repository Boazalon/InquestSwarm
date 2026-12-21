"""Unit tests of the framework-neutral two-agent investigation: handoff, review, revision and conclusion.

Level: unit. No framework, no model, no MCP server: the evidence comes straight from the reconciliation functions
over a freshly generated synthetic database, and the agents' answers are written by hand.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from inquestswarm.comparison.case_run import ANALYST, REVIEWER, CaseRun, comparison_registry
from inquestswarm.mcp_tools import reconcile
from inquestswarm.synthetic.generate import generate
from inquestswarm.workflow.registry import AgentCard, AgentRegistry
from inquestswarm.workflow.state import LlmVerdict, ReviewerCritique, SpecialistOutput


@pytest.fixture(scope="module")
def evidence(tmp_path_factory: pytest.TempPathFactory):
    root: Path = tmp_path_factory.mktemp("db")
    generate(root / "db.sqlite", root / "expected.json")
    conn = reconcile.open_readonly(root / "db.sqlite")
    try:
        yield {"case": reconcile.case_evidence(conn, "INV-1001"),
               "bridge": reconcile.bridge_evidence(conn, "INV-1001"),
               "shifts": reconcile.detect(conn, "INV-1001", "recognition_shift", tool="ledger_recognition_shifts",
                                          source="finance", tables=["ledger_entries"], what="shifted")}
    finally:
        conn.close()


def analysis(evidence, *, capability: str | None = "evidence_review", amount: int | None = None) -> SpecialistOutput:
    shifts = evidence["shifts"]
    referral = None if capability is None else {
        "capability": capability, "reason": "verify the cut-off claim", "evidence_id": shifts.evidence_id}
    return SpecialistOutput.model_validate({"summary": "s", "findings": [{
        "cause": "timing_cutoff", "claim": "recognized in another month",
        "amount_cents": shifts.amount_cents if amount is None else amount,
        "evidence_ids": [shifts.evidence_id], "referral": referral}]})


def started(evidence, **kwargs) -> CaseRun:
    run = CaseRun("INV-1001", **kwargs)
    run.store(evidence["shifts"], agent=ANALYST)
    return run


def objection(finding_id: str) -> ReviewerCritique:
    return ReviewerCritique(verdicts=[LlmVerdict(finding_id=finding_id, verdict="revise", reason="too broad")])


def test_the_handoff_target_is_resolved_from_the_finding_and_the_registry(evidence):
    handoff = started(evidence).file_analysis(analysis(evidence))

    assert handoff is not None
    assert (handoff.from_agent, handoff.to_agent, handoff.capability) == (ANALYST, REVIEWER, "evidence_review")
    assert handoff.evidence_id == evidence["shifts"].evidence_id


def test_the_handoff_follows_whoever_publishes_the_capability(evidence):
    cards = tuple(comparison_registry().cards.values())[:1]
    other = AgentCard("second_opinion", "Second Opinion", ("evidence",), (), ("evidence_review",), "Verifies claims.")
    run = started(evidence, registry=AgentRegistry((*cards, other)))

    assert run.file_analysis(analysis(evidence)).to_agent == "second_opinion"


@pytest.mark.parametrize("capability", [None, "quantum_audit", "revenue_recognition_timing"])
def test_without_a_referral_to_another_agent_there_is_no_handoff(evidence, capability):
    assert started(evidence).file_analysis(analysis(evidence, capability=capability)) is None


@pytest.mark.parametrize("capability", [None, "revenue_recognition_timing"])
def test_the_analyst_must_refer_a_cause_claim_to_another_agent(evidence, capability):
    request = started(evidence).analysis_request()

    with pytest.raises(ValueError, match="referral"):
        request.validator(analysis(evidence, capability=capability), {evidence["shifts"].evidence_id})


def test_the_analyst_request_lists_the_registry_and_accepts_a_referred_claim(evidence):
    request = started(evidence).analysis_request()

    assert REVIEWER in request.system and "evidence_review" in request.system
    assert request.role == ANALYST and "ledger_recognition_shifts" in request.tool_names
    request.validator(analysis(evidence), {evidence["shifts"].evidence_id})  # does not raise


def test_a_clean_finding_is_accepted_and_concludes_the_case(evidence):
    run = started(evidence)
    run.file_analysis(analysis(evidence))
    run.review_request(evidence["bridge"])

    assert run.file_review(ReviewerCritique()) is None
    run.conclude(evidence["case"])

    assert run.answer["outcome"] == "explained"
    assert run.answer["causes"] == [{"cause": "timing_cutoff", "amount_cents": evidence["shifts"].amount_cents,
                                     "evidence_ids": [evidence["shifts"].evidence_id]}]


def test_the_controlled_flaw_forces_a_labelled_revision_of_version_two(evidence):
    run = started(evidence, controlled_flaw=True)
    run.file_analysis(analysis(evidence))
    run.review_request(evidence["bridge"])

    revision = run.file_review(ReviewerCritique())  # the critique sees nothing wrong: the deterministic check does

    assert revision is not None and revision.binding and revision.prior.controlled_flaw
    assert revision.prior.amount_cents == evidence["shifts"].amount_cents + 1_000
    assert "REVIEWER_FEEDBACK" in run.analysis_request().user

    handoff = run.file_analysis(analysis(evidence))
    run.review_request(evidence["bridge"])

    assert handoff is not None and run.file_review(ReviewerCritique()) is None
    assert [(f.finding_id, f.version) for f in run.current()] == [("F1", 2)]
    assert run.revisions == 1 and run.controlled_flaw_injected


def test_the_last_round_records_a_qualitative_objection_instead_of_looping(evidence):
    run = started(evidence)
    run.file_analysis(analysis(evidence))
    run.review_request(evidence["bridge"])
    assert run.file_review(objection("F1")) is not None

    run.file_analysis(analysis(evidence))
    run.review_request(evidence["bridge"])

    assert run.file_review(objection("F1")) is None
    assert run.reviews[-1].verdicts[0].verdict == "accept" and run.reviews[-1].verdicts[0].reservation == "too broad"


def test_an_unreviewed_claim_never_reaches_the_answer(evidence):
    run = started(evidence)
    run.file_analysis(analysis(evidence, capability=None))

    run.conclude(evidence["case"])

    assert run.answer["causes"] == [] and run.answer["outcome"] == "insufficient_evidence"
