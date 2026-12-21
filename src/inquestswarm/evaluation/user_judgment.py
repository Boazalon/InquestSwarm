"""Task-success judgment of a user-defined investigation: explicit criteria, judged and recorded by the user.

There is no ground truth for a month and source pair the user picks, and none is invented. The criteria are printed
before the run; afterwards the user says whether the report meets them. The judgment is written to disk and logged
before anything is reported, and only an explicit yes counts as success.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from inquestswarm.evaluation.judge import Judgment, without_answer
from inquestswarm.workflow.graph import InvestigationResult

logger = logging.getLogger("inquestswarm.judgment")

CRITERIA = (
    "The report answers the question: it states the gap between the two figures and whether it is material.",
    "Every claimed cause cites evidence, and the amounts plus the unexplained remainder add up to the gap.",
    "The outcome is honest: 'explained' only if nothing is left over, otherwise the report says what is unknown.",
    "The explanation is clear enough to act on.",
)


def render_criteria() -> str:
    return "Success criteria (you judge the report against them after the run):\n" + "\n".join(
        f"  {i}. {c}" for i, c in enumerate(CRITERIA, 1))


def judge_by_user(result: InvestigationResult, *, say: Callable[[str], None], input_fn: Callable[[str], str],
                  record_dir: Path) -> Judgment:
    judgment = without_answer(result)
    judged_by = "system"
    if judgment is None:
        say("\n" + render_criteria())
        if result.verification:
            say("Note: the report lists verification problems above.")
        try:
            reply = input_fn("Does the report meet all the criteria? [y/n]: ").strip().lower()
        except EOFError:
            reply = ""
        if reply in {"y", "yes"}:
            judgment, judged_by = Judgment("passed", reason="the user judged that all criteria are met"), "user"
        elif reply in {"n", "no"}:
            judgment, judged_by = Judgment("failed", reason="the user judged that the criteria are not met"), "user"
        else:
            judgment = Judgment("not_judged", reason="no judgment was given")
    record = {"run_id": result.run_id, "case_id": result.case_id, "verdict": judgment.verdict, "judged_by": judged_by,
              "reason": judgment.reason, "criteria": list(CRITERIA), "answer": result.answer, "status": result.status,
              "source_verification": asdict(result.source_verification) if result.source_verification else None,
              "judged_at": datetime.now(UTC).isoformat(timespec="seconds")}
    path = record_dir / f"{result.run_id}.judgment.json"
    path.write_text(json.dumps(record, indent=2) + "\n")
    logger.info("run_id=%s event=user_judgment case_id=%s verdict=%s judged_by=%s", result.run_id, result.case_id,
                judgment.verdict, judged_by)
    say(f"Judgment recorded: {path}")
    return judgment
