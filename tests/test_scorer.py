"""Offline unit tests of the deterministic scorer, including wrong answers and abstention."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from inquestswarm.evaluation.scorer import (
    CHECK_NAMES, SUPPORTING_OBSERVATIONS, Cause, EvidenceFact, ExpectedCase, InvestigationAnswer, Outcome,
    load_expected, score)

EXPECTED_PATH = Path(__file__).resolve().parent.parent / "eval" / "expected.json"
CASES = load_expected(EXPECTED_PATH)


def rows_for(cause: str, order_ids: list[str], total: int, observation: str | None = None) -> list[dict]:
    """One row per order whose signed amounts add up to ``total`` (the first order takes the remainder)."""
    obs = observation or sorted(SUPPORTING_OBSERVATIONS[Cause(cause)])[0]
    share = total // len(order_ids)
    amounts = [share] * len(order_ids)
    amounts[0] += total - share * len(order_ids)
    return [{"observation": obs, "record_id": o, "order_id": o, "amount_cents": a} for o, a in zip(order_ids, amounts)]


def perfect(case: ExpectedCase) -> tuple[dict, dict[str, EvidenceFact]]:
    """A fully correct answer plus the evidence registry that backs it."""
    evidence = {f"EV-{c.cause.value}": EvidenceFact(rows=rows_for(c.cause.value, c.order_ids, c.amount_cents))
                for c in case.causes}
    # The case brief establishes the gap; the bridge computes the residual.
    evidence["EV-gap"] = EvidenceFact(gap_cents=case.gap_cents, residual_cents=case.unexplained_cents)
    answer = {
        "outcome": case.outcome.value,
        "gap_cents": case.gap_cents,
        "unexplained_cents": case.unexplained_cents,
        "causes": [{"cause": c.cause.value, "amount_cents": c.amount_cents, "evidence_ids": [f"EV-{c.cause.value}"]}
                   for c in case.causes],
        "evidence_ids": ["EV-gap"],
    }
    return answer, evidence


def failed_checks(result) -> set[str]:
    return {name for name, check in result.checks.items() if not check.passed}


@pytest.mark.parametrize("sid", sorted(CASES))
def test_correct_answer_passes_every_scenario(sid):
    answer, evidence = perfect(CASES[sid])
    result = score(answer, CASES[sid], evidence)
    assert result.passed, result.failures
    assert set(result.checks) == set(CHECK_NAMES)


def test_expected_file_loads_all_six_scenarios():
    assert sorted(CASES) == ["S1", "S2", "S3", "S4", "S5", "S6"]


def test_json_string_and_model_instances_are_accepted():
    answer, evidence = perfect(CASES["S1"])
    assert score(json.dumps(answer), CASES["S1"], evidence).passed
    assert score(InvestigationAnswer.model_validate(answer), CASES["S1"], evidence).passed


# --- incorrect answers -------------------------------------------------------------------------

def test_wrong_outcome_is_rejected():
    answer, evidence = perfect(CASES["S1"])
    answer["outcome"] = Outcome.NO_DISCREPANCY.value
    assert "outcome" in failed_checks(score(answer, CASES["S1"], evidence))


def test_wrong_cause_is_rejected():
    answer, evidence = perfect(CASES["S2"])
    answer["causes"][0]["cause"] = "timing_cutoff"
    result = score(answer, CASES["S2"], evidence)
    assert {"causes", "no_unsupported_claims"} <= failed_checks(result)


def test_missing_second_cause_in_two_cause_scenario_is_rejected():
    answer, evidence = perfect(CASES["S4"])
    answer["causes"] = answer["causes"][:1]
    answer["unexplained_cents"] = CASES["S4"].gap_cents - answer["causes"][0]["amount_cents"]
    result = score(answer, CASES["S4"], evidence)
    assert {"causes", "amounts"} <= failed_checks(result)


def test_one_cent_error_fails_with_zero_tolerance():
    answer, evidence = perfect(CASES["S1"])
    answer["causes"][0]["amount_cents"] += 1
    answer["gap_cents"] += 1
    assert "amounts" in failed_checks(score(answer, CASES["S1"], evidence))


def test_tolerance_boundary():
    case = CASES["S1"].model_copy(update={"tolerance_cents": 100})
    answer, evidence = perfect(case)
    answer["causes"][0]["amount_cents"] += 100
    answer["gap_cents"] += 100
    assert score(answer, case, evidence).passed
    answer["causes"][0]["amount_cents"] += 1
    answer["gap_cents"] += 1
    assert "amounts" in failed_checks(score(answer, case, evidence))


def test_sign_error_is_rejected():
    answer, evidence = perfect(CASES["S2"])
    answer["causes"][0]["amount_cents"] *= -1
    answer["gap_cents"] *= -1
    assert "amounts" in failed_checks(score(answer, CASES["S2"], evidence))


def test_arithmetic_that_does_not_add_up_is_rejected():
    answer, evidence = perfect(CASES["S4"])
    answer["unexplained_cents"] = 5_000  # gap and causes are right, residual is not
    assert "amounts" in failed_checks(score(answer, CASES["S4"], evidence))


# --- double counting ---------------------------------------------------------------------------

def test_same_cause_claimed_twice_is_double_counting():
    answer, evidence = perfect(CASES["S4"])
    answer["causes"].append(copy.deepcopy(answer["causes"][1]))
    result = score(answer, CASES["S4"], evidence)
    assert {"amounts", "no_unsupported_claims"} <= failed_checks(result)
    assert any("double counting" in f for f in result.failures)


def test_explaining_more_than_the_gap_is_rejected():
    answer, evidence = perfect(CASES["S1"])
    answer["causes"][0]["amount_cents"] *= 2  # same records counted again
    result = score(answer, CASES["S1"], evidence)
    assert "amounts" in failed_checks(result)


def test_overlapping_causes_that_double_count_one_set_of_records_fail():
    answer, evidence = perfect(CASES["S4"])
    timing_amount = answer["causes"][0]["amount_cents"]
    answer["causes"][1]["amount_cents"] = timing_amount  # dup-load claim reuses the timing amount
    result = score(answer, CASES["S4"], evidence)
    assert "amounts" in failed_checks(result)


# --- no discrepancy and insufficient evidence ---------------------------------------------------

def test_inventing_a_cause_for_a_clean_month_is_rejected():
    answer, evidence = perfect(CASES["S5"])
    answer["outcome"] = "explained"
    answer["causes"] = [{"cause": "timing_cutoff", "amount_cents": 0, "evidence_ids": ["EV-gap"]}]
    result = score(answer, CASES["S5"], evidence)
    assert {"outcome", "causes", "no_unsupported_claims"} <= failed_checks(result)


def test_correct_abstention_is_accepted_without_explaining_the_gap():
    answer, evidence = perfect(CASES["S6"])
    assert answer["causes"] == [] and answer["unexplained_cents"] == CASES["S6"].gap_cents != 0
    assert score(answer, CASES["S6"], evidence).passed


def test_inventing_a_cause_instead_of_abstaining_is_rejected():
    answer, evidence = perfect(CASES["S6"])
    gap = CASES["S6"].gap_cents
    evidence["EV-made-up"] = EvidenceFact(rows=rows_for("timing_cutoff", ["ORD-202511-0001"], gap))
    answer.update(outcome="explained", unexplained_cents=0,
                  causes=[{"cause": "timing_cutoff", "amount_cents": gap, "evidence_ids": ["EV-made-up"]}])
    result = score(answer, CASES["S6"], evidence)
    assert {"outcome", "causes", "amounts", "no_unsupported_claims"} <= failed_checks(result)


def test_declaring_no_discrepancy_when_a_gap_is_unexplained_is_rejected():
    answer, evidence = perfect(CASES["S6"])
    answer.update(outcome="no_discrepancy", gap_cents=0, unexplained_cents=0)
    assert {"outcome", "amounts"} <= failed_checks(score(answer, CASES["S6"], evidence))


def test_abstention_must_still_cite_evidence():
    answer, evidence = perfect(CASES["S6"])
    answer["evidence_ids"] = []
    assert "evidence_refs" in failed_checks(score(answer, CASES["S6"], evidence))


def test_partial_explanation_is_accepted_when_the_residual_is_the_expected_one():
    base = CASES["S1"]
    case = base.model_copy(update={
        "outcome": Outcome.INSUFFICIENT_EVIDENCE,
        "gap_cents": base.gap_cents + 10_000,
        "unexplained_cents": 10_000,
    })
    answer, evidence = perfect(case)
    assert score(answer, case, evidence).passed
    answer["unexplained_cents"] = 0  # pretending to know everything is wrong
    answer["causes"][0]["amount_cents"] += 10_000
    assert not score(answer, case, evidence).passed


# --- evidence references ------------------------------------------------------------------------

def test_unknown_evidence_id_is_rejected():
    answer, evidence = perfect(CASES["S1"])
    answer["causes"][0]["evidence_ids"] = ["EV-does-not-exist"]
    result = score(answer, CASES["S1"], evidence)
    assert "evidence_refs" in failed_checks(result)
    assert any("EV-does-not-exist" in f for f in result.failures)


def test_claim_without_evidence_is_rejected():
    answer, evidence = perfect(CASES["S1"])
    answer["causes"][0]["evidence_ids"] = []
    assert {"evidence_refs", "no_unsupported_claims"} <= failed_checks(score(answer, CASES["S1"], evidence))


def test_evidence_that_covers_only_some_records_does_not_support_the_amount():
    answer, evidence = perfect(CASES["S1"])
    evidence["EV-timing_cutoff"].rows = evidence["EV-timing_cutoff"].rows[:1]
    result = score(answer, CASES["S1"], evidence)
    assert failed_checks(result) == {"no_unsupported_claims"}


def test_evidence_about_unrelated_records_does_not_support_the_claim():
    answer, evidence = perfect(CASES["S1"])
    evidence["EV-timing_cutoff"] = EvidenceFact(rows=rows_for(
        "timing_cutoff", ["ORD-202501-0001"], CASES["S1"].causes[0].amount_cents))
    assert failed_checks(score(answer, CASES["S1"], evidence)) == {"no_unsupported_claims"}


def test_two_pieces_of_evidence_can_jointly_cover_the_records():
    answer, evidence = perfect(CASES["S1"])
    rows = evidence["EV-timing_cutoff"].rows
    evidence["EV-a"], evidence["EV-b"] = EvidenceFact(rows=rows[:2]), EvidenceFact(rows=rows[2:])
    answer["causes"][0]["evidence_ids"] = ["EV-a", "EV-b"]
    assert score(answer, CASES["S1"], evidence).passed


# --- evidence must support the claim, not merely mention the order --------------------------------

def test_evidence_that_only_shows_the_orders_exist_does_not_support_the_claim():
    answer, evidence = perfect(CASES["S1"])
    case = CASES["S1"].causes[0]
    evidence["EV-timing_cutoff"] = EvidenceFact(rows=rows_for("timing_cutoff", case.order_ids, case.amount_cents,
                                                              observation="order_record"))
    result = score(answer, CASES["S1"], evidence)
    assert failed_checks(result) == {"no_unsupported_claims"}
    assert any("no row that can show it" in f for f in result.failures)


def test_evidence_of_a_different_kind_does_not_support_the_claimed_cause():
    answer, evidence = perfect(CASES["S1"])
    case = CASES["S1"].causes[0]
    evidence["EV-timing_cutoff"] = EvidenceFact(rows=rows_for("timing_cutoff", case.order_ids, case.amount_cents,
                                                              observation="duplicate_rows"))
    assert failed_checks(score(answer, CASES["S1"], evidence)) == {"no_unsupported_claims"}


def test_claim_amount_must_match_what_the_evidence_adds_up_to():
    answer, evidence = perfect(CASES["S1"])
    case = CASES["S1"].causes[0]
    evidence["EV-timing_cutoff"] = EvidenceFact(rows=rows_for("timing_cutoff", case.order_ids, case.amount_cents - 500))
    result = score(answer, CASES["S1"], evidence)
    assert failed_checks(result) == {"no_unsupported_claims"}
    assert any("adds up to" in f for f in result.failures)


def test_rows_without_amounts_cannot_support_an_amount():
    answer, evidence = perfect(CASES["S1"])
    for row in evidence["EV-timing_cutoff"].rows:
        row.amount_cents = None
    assert failed_checks(score(answer, CASES["S1"], evidence)) == {"no_unsupported_claims"}


def test_citing_the_same_evidence_twice_does_not_double_the_support():
    answer, evidence = perfect(CASES["S1"])
    answer["causes"][0]["evidence_ids"] = ["EV-timing_cutoff", "EV-timing_cutoff"]
    assert score(answer, CASES["S1"], evidence).passed


def test_overlapping_evidence_covering_the_same_records_is_counted_once():
    answer, evidence = perfect(CASES["S1"])
    evidence["EV-bridge"] = EvidenceFact(rows=list(evidence["EV-timing_cutoff"].rows), gap_cents=CASES["S1"].gap_cents)
    answer["causes"][0]["evidence_ids"] = ["EV-timing_cutoff", "EV-bridge"]
    assert score(answer, CASES["S1"], evidence).passed


def test_gap_must_be_established_by_cited_evidence():
    answer, evidence = perfect(CASES["S1"])
    evidence["EV-gap"] = EvidenceFact(gap_cents=CASES["S1"].gap_cents + 1)
    assert failed_checks(score(answer, CASES["S1"], evidence)) == {"no_unsupported_claims"}


def test_claimed_residual_must_be_computed_by_cited_evidence():
    answer, evidence = perfect(CASES["S6"])
    evidence["EV-gap"] = EvidenceFact(gap_cents=CASES["S6"].gap_cents, residual_cents=0)
    assert failed_checks(score(answer, CASES["S6"], evidence)) == {"no_unsupported_claims"}


def test_registry_accepts_the_dict_form_of_tool_evidence():
    answer, evidence = perfect(CASES["S4"])
    as_dicts = {k: {**v.model_dump(), "tool": "x", "summary": "extra fields are ignored"} for k, v in evidence.items()}
    assert score(answer, CASES["S4"], as_dicts).passed


# --- malformed model output --------------------------------------------------------------------

@pytest.mark.parametrize("raw", [
    None, "", "not json", "[]", "{}", [], 42,
    '{"outcome": "explained"}',
    {"outcome": "mostly_explained", "gap_cents": 1, "unexplained_cents": 0},
    {"outcome": "explained", "gap_cents": 1.5, "unexplained_cents": 0},
    {"outcome": "explained", "gap_cents": "296650", "unexplained_cents": 0},
    {"outcome": "explained", "gap_cents": True, "unexplained_cents": 0},
    {"outcome": "explained", "gap_cents": 1, "unexplained_cents": 0, "causes": [{"cause": "gremlins", "amount_cents": 1}]},
    {"outcome": "explained", "gap_cents": 1, "unexplained_cents": 0, "surprise": "extra field"},
])
def test_malformed_answers_fail_cleanly_instead_of_raising(raw):
    result = score(raw, CASES["S1"], {})
    assert not result.passed
    assert result.malformed
    assert failed_checks(result) == set(CHECK_NAMES)
