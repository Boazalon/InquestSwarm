"""What the prompts tell an agent must match what the validator enforces.

Level: unit. No model and no framework. Both contradictions were seen in the live comparison: the revision prompt forbade
a repeat that the validator accepts, and the comparison's system prompt allowed a null referral that it rejects.
"""

from __future__ import annotations

import pytest
from test_comparison_case_run import analysis, evidence, objection, started  # noqa: F401 (evidence is a fixture)

from inquestswarm.comparison.case_run import ANALYST
from inquestswarm.workflow import prompts
from inquestswarm.workflow.registry import AgentRegistry
from inquestswarm.workflow.state import ReviewerCritique, Task

FORBIDS = "Repeating the rejected finding unchanged is not allowed"
ALLOWS = "keep your previous finding unchanged"


def revision_prompt(evidence, *, binding: bool) -> str:  # noqa: F811
    prior = started(evidence)
    prior.file_analysis(analysis(evidence))
    task = Task(task_id="T9", agent=ANALYST, wave=2, origin="revision", question="Revise.", binding=binding)
    return prompts.specialist_user(task, "INV-1001", trigger=None, prior=prior.current()[0])


def test_the_revision_prompt_forbids_a_repeat_only_after_a_binding_rejection(evidence):  # noqa: F811
    binding, qualitative = revision_prompt(evidence, binding=True), revision_prompt(evidence, binding=False)

    assert FORBIDS in binding and ALLOWS not in binding
    assert ALLOWS in qualitative and FORBIDS not in qualitative


def test_the_system_prompt_does_not_forbid_every_repeat():
    text = prompts.specialist_system("finance_analyst", AgentRegistry())

    assert "A claim rejected by a deterministic check is not defended by repeating it" in text


def test_a_correct_finding_survives_a_qualitative_objection_in_the_comparison(evidence):  # noqa: F811
    run = started(evidence)
    run.file_analysis(analysis(evidence))
    run.review_request(evidence["bridge"])
    assert run.file_review(objection("F1")) is not None

    request = run.analysis_request()
    assert ALLOWS in request.user and FORBIDS not in request.user
    request.validator(analysis(evidence), {evidence["shifts"].evidence_id})  # the unchanged finding: does not raise


def test_a_binding_rejection_still_forbids_the_repeat_in_the_comparison(evidence):  # noqa: F811
    run = started(evidence, controlled_flaw=True)
    run.file_analysis(analysis(evidence))
    run.review_request(evidence["bridge"])
    assert run.file_review(ReviewerCritique()) is not None

    request = run.analysis_request()
    flawed = analysis(evidence, amount=evidence["shifts"].amount_cents + 1_000)
    assert FORBIDS in request.user
    with pytest.raises(ValueError, match="repeats F1 unchanged"):
        request.validator(flawed, {evidence["shifts"].evidence_id})


def test_the_comparison_system_prompt_states_the_referral_the_validator_requires(evidence):  # noqa: F811
    system = started(evidence).analysis_request().system

    assert '"referral": null |' not in system and "or referral is null" not in system
    assert "required when cause is not null" in system


def test_the_application_keeps_the_optional_referral():
    text = prompts.specialist_system("finance_analyst", AgentRegistry())

    assert '"referral": null |' in text and "required when cause is not null" not in text


def test_an_unknown_referral_evidence_is_not_answered_with_set_it_to_null(evidence):  # noqa: F811
    request = started(evidence).analysis_request()
    output = analysis(evidence)
    output.findings[0].referral.evidence_id = "EV-000000000000"

    with pytest.raises(ValueError) as error:
        request.validator(output, {evidence["shifts"].evidence_id})
    assert "set referral to null" not in str(error.value) and evidence["shifts"].evidence_id in str(error.value)
