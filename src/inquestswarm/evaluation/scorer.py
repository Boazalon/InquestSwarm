"""Deterministic scorer: no model calls, no randomness, no network.

An investigation answer passes only if all five checks pass:

``outcome``              the verdict (explained / no_discrepancy / insufficient_evidence) is right.
``causes``               the claimed cause set equals the expected set.
``amounts``              gap, per-cause amounts and unexplained residual match, and the arithmetic
                         ``sum(causes) + unexplained == gap`` holds.
``evidence_refs``        every cited evidence id exists in the run's evidence registry, and every
                         claim (or, for abstentions, the answer itself) cites at least one.
``no_unsupported_claims`` no invented cause, no cause claimed twice (double counting), and the cited
                         evidence actually supports each claim (see below).

Support is more than "the order exists". For a claimed cause, the cited evidence must contain rows of an
observation that can show that cause (``SUPPORTING_OBSERVATIONS``), those rows must cover every order that
makes up the expected amount, and their signed amounts, counted once per record, must add up to the claimed
amount. The claimed gap must be backed by cited evidence that established that gap, and a claimed unexplained
residual by a cited bridge that computed it. Evidence about an order that merely exists proves nothing.

Correct abstention is a success: for ``insufficient_evidence`` the expected unexplained residual is
part of the ground truth, so an answer is never required to explain a gap the data cannot explain.

The scorer is the only consumer of eval/expected.json. Agents and MCP tools must not read it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError


class Outcome(StrEnum):
    EXPLAINED = "explained"
    NO_DISCREPANCY = "no_discrepancy"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


class Cause(StrEnum):
    TIMING_CUTOFF = "timing_cutoff"
    REFUND_NETTING = "refund_netting"
    FX_CONVERSION = "fx_conversion"
    DUPLICATE_LOAD = "duplicate_load"
    SCOPE_FILTER = "scope_filter"


CHECK_NAMES = ("outcome", "causes", "amounts", "evidence_refs", "no_unsupported_claims")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- ground truth (loaded from eval/expected.json) -------------------------------------------

class ExpectedCause(_Strict):
    cause: Cause
    amount_cents: StrictInt
    order_ids: list[str]  # every order that makes up this cause's amount


class ExpectedCase(_Strict):
    scenario_id: str
    case_id: str
    outcome: Outcome
    gap_cents: StrictInt
    unexplained_cents: StrictInt
    tolerance_cents: StrictInt
    causes: list[ExpectedCause]


def load_expected(path: Path) -> dict[str, ExpectedCase]:
    raw = json.loads(Path(path).read_text())
    return {key: ExpectedCase.model_validate(value) for key, value in raw["scenarios"].items()}


# --- the answer an investigation produces -----------------------------------------------------

class CauseClaim(_Strict):
    cause: Cause
    amount_cents: StrictInt
    evidence_ids: list[str] = Field(default_factory=list)


class InvestigationAnswer(_Strict):
    outcome: Outcome
    gap_cents: StrictInt
    unexplained_cents: StrictInt
    causes: list[CauseClaim] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)  # support for the gap / abstention


# --- result -----------------------------------------------------------------------------------

@dataclass
class CheckResult:
    passed: bool = True
    problems: list[str] = field(default_factory=list)

    def fail(self, message: str) -> None:
        self.passed = False
        self.problems.append(message)


@dataclass
class ScoreResult:
    checks: dict[str, CheckResult]
    malformed: str | None = None

    @property
    def passed(self) -> bool:
        return self.malformed is None and all(c.passed for c in self.checks.values())

    @property
    def failures(self) -> list[str]:
        out = [f"malformed answer: {self.malformed}"] if self.malformed else []
        return out + [f"{name}: {p}" for name, c in self.checks.items() for p in c.problems]


# --- the evidence a run collected ---------------------------------------------------------------

# Which observations can show which cause. Observations are facts about records reported by the
# tools; mapping them to a cause is the investigator's inference, checked here.
SUPPORTING_OBSERVATIONS: dict[Cause, frozenset[str]] = {
    Cause.TIMING_CUTOFF: frozenset({"recognition_shift"}),
    Cause.REFUND_NETTING: frozenset({"refund_not_netted"}),
    Cause.SCOPE_FILTER: frozenset({"not_in_ledger"}),
    Cause.DUPLICATE_LOAD: frozenset({"duplicate_rows"}),
    Cause.FX_CONVERSION: frozenset({"fx_difference"}),
}


class EvidenceRowFact(BaseModel):
    model_config = ConfigDict(extra="ignore")  # tool evidence carries more fields than the scorer needs
    observation: str
    record_id: str
    order_id: str | None = None
    amount_cents: StrictInt | None = None


class EvidenceFact(BaseModel):
    """The part of a tool's ``Evidence`` the scorer reads (same field names, extras ignored)."""

    model_config = ConfigDict(extra="ignore")
    rows: list[EvidenceRowFact] = Field(default_factory=list)
    gap_cents: StrictInt | None = None
    residual_cents: StrictInt | None = None


# Evidence registry of one run: evidence id -> EvidenceFact, a pydantic model with those fields, or a dict.
EvidenceRegistry = Mapping[str, Any]


def _facts(evidence: EvidenceRegistry) -> dict[str, EvidenceFact]:
    def convert(value: Any) -> EvidenceFact:
        if isinstance(value, EvidenceFact):
            return value
        # Another pydantic model (the tools' Evidence) is read through its dict form; no import needed.
        return EvidenceFact.model_validate(value.model_dump() if isinstance(value, BaseModel) else value)

    return {k: convert(v) for k, v in evidence.items()}


def score(raw_answer: Any, expected: ExpectedCase, evidence: EvidenceRegistry) -> ScoreResult:
    """Score one answer (a dict, a JSON string or an ``InvestigationAnswer``) for one scenario."""
    try:
        if isinstance(raw_answer, InvestigationAnswer):
            answer = raw_answer
        elif isinstance(raw_answer, (str, bytes)):
            answer = InvestigationAnswer.model_validate_json(raw_answer)
        else:
            answer = InvestigationAnswer.model_validate(raw_answer)
    except ValidationError as exc:
        reasons = "; ".join(f"{'.'.join(map(str, e['loc'])) or '<root>'}: {e['msg']}" for e in exc.errors())
        failed = {name: CheckResult(False, ["answer could not be scored"]) for name in CHECK_NAMES}
        return ScoreResult(failed, malformed=reasons)

    checks = {name: CheckResult() for name in CHECK_NAMES}
    tol = expected.tolerance_cents
    evidence = _facts(evidence)

    def close(actual: int, wanted: int) -> bool:
        return abs(actual - wanted) <= tol

    # outcome
    if answer.outcome != expected.outcome:
        checks["outcome"].fail(f"expected {expected.outcome.value}, got {answer.outcome.value}")

    # causes (set comparison; repeated claims are reported under no_unsupported_claims)
    claimed = {c.cause for c in answer.causes}
    wanted = {c.cause for c in expected.causes}
    for cause in sorted(wanted - claimed):
        checks["causes"].fail(f"missing cause {cause.value}")
    for cause in sorted(claimed - wanted):
        checks["causes"].fail(f"unexpected cause {cause.value}")

    # amounts
    if not close(answer.gap_cents, expected.gap_cents):
        checks["amounts"].fail(f"gap {answer.gap_cents} != expected {expected.gap_cents}")
    if not close(answer.unexplained_cents, expected.unexplained_cents):
        checks["amounts"].fail(f"unexplained {answer.unexplained_cents} != expected {expected.unexplained_cents}")
    for exp in expected.causes:
        total = sum(c.amount_cents for c in answer.causes if c.cause == exp.cause)
        if exp.cause in claimed and not close(total, exp.amount_cents):
            checks["amounts"].fail(f"{exp.cause.value} amount {total} != expected {exp.amount_cents}")
    explained = sum(c.amount_cents for c in answer.causes)
    if not close(explained + answer.unexplained_cents, answer.gap_cents):
        checks["amounts"].fail(
            f"explained {explained} + unexplained {answer.unexplained_cents} != gap {answer.gap_cents}")

    # evidence references: existence and presence
    cited = list(answer.evidence_ids) + [e for c in answer.causes for e in c.evidence_ids]
    for evidence_id in sorted({e for e in cited if e not in evidence}):
        checks["evidence_refs"].fail(f"unknown evidence id {evidence_id!r}")
    for claim in answer.causes:
        if not claim.evidence_ids:
            checks["evidence_refs"].fail(f"{claim.cause.value} cites no evidence")
    if not answer.causes and not answer.evidence_ids:
        checks["evidence_refs"].fail(f"{answer.outcome.value} answer cites no evidence")

    # unsupported claims: invented, double counted, or not backed by the cited evidence
    check = checks["no_unsupported_claims"]
    seen: set[Cause] = set()
    expected_by_cause = {c.cause: c for c in expected.causes}
    for claim in answer.causes:
        if claim.cause in seen:
            check.fail(f"{claim.cause.value} claimed more than once (double counting)")
            continue
        seen.add(claim.cause)
        exp = expected_by_cause.get(claim.cause)
        if exp is None:
            check.fail(f"{claim.cause.value} is not supported by the data")
            continue
        # Rows of a fitting observation, once per (observation, record) even if cited twice.
        rows = {(r.observation, r.record_id): r for e in claim.evidence_ids if e in evidence
                for r in evidence[e].rows if r.observation in SUPPORTING_OBSERVATIONS[claim.cause]}
        if not rows:
            check.fail(f"{claim.cause.value}: cited evidence has no row that can show it "
                       f"(needs {sorted(SUPPORTING_OBSERVATIONS[claim.cause])})")
            continue
        missing = sorted(set(exp.order_ids) - {r.order_id for r in rows.values()})
        if missing:
            check.fail(f"{claim.cause.value}: cited evidence misses {len(missing)} of {len(exp.order_ids)} "
                       f"records (e.g. {missing[0]})")
        if any(r.amount_cents is None for r in rows.values()):
            check.fail(f"{claim.cause.value}: a supporting row carries no amount")
        elif not close(sum(r.amount_cents for r in rows.values()), claim.amount_cents):
            check.fail(f"{claim.cause.value}: cited evidence adds up to "
                       f"{sum(r.amount_cents for r in rows.values())}, claim says {claim.amount_cents}")

    known = [evidence[e] for e in cited if e in evidence]
    if not any(f.gap_cents is not None and close(f.gap_cents, answer.gap_cents) for f in known):
        check.fail(f"claimed gap {answer.gap_cents} is not established by any cited evidence")
    if abs(answer.unexplained_cents) > tol and not any(
            f.residual_cents is not None and close(f.residual_cents, answer.unexplained_cents) for f in known):
        check.fail(f"claimed unexplained {answer.unexplained_cents} is not computed by any cited evidence")

    return ScoreResult(checks)
