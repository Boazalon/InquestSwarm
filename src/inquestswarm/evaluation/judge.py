"""Task-success judgment of a finished investigation run.

This is the only bridge between a run and the ground truth: it is called after the workflow has returned,
never inside it, and it reads ``eval/expected.json`` itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from inquestswarm.evaluation.scorer import load_expected, score
from inquestswarm.workflow.graph import InvestigationResult

DEFAULT_EXPECTED = Path(__file__).resolve().parents[3] / "eval" / "expected.json"


@dataclass
class Judgment:
    verdict: str  # passed | failed | not_judged
    checks: dict[str, tuple[bool, list[str]]] = field(default_factory=dict)
    reason: str = ""


def without_answer(result: InvestigationResult) -> Judgment | None:
    """The verdict of a run that has nothing to judge, whoever the judge is; ``None`` when there is an answer."""
    if result.status == "budget_exhausted":
        return Judgment("not_judged", reason="the run was cut off by the budget before reaching a conclusion")
    if result.answer is None:
        return Judgment("failed", reason="the run produced no answer")
    check = getattr(result, "source_verification", None)  # comparison results have no user requirements
    if check is not None and not check.performed:
        return Judgment("failed", reason=f"the requested source verification was not performed: {check.detail}")
    return None


def judge(result: InvestigationResult, expected_path: Path = DEFAULT_EXPECTED) -> Judgment:
    if (verdict := without_answer(result)) is not None:
        return verdict
    expected = next((c for c in load_expected(expected_path).values() if c.case_id == result.case_id), None)
    if expected is None:
        return Judgment("not_judged", reason=f"no ground truth exists for {result.case_id}")
    scored = score(result.answer, expected, result.evidence)
    checks = {name: (c.passed, c.problems) for name, c in scored.checks.items()}
    return Judgment("passed" if scored.passed else "failed", checks,
                    "; ".join(scored.failures) if not scored.passed else "all five checks passed")
