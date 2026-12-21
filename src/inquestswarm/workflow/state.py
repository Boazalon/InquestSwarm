"""Shared, structured investigation state (blackboard) and the schemas agents must answer with.

Agents share typed findings and evidence, not free-form conversation. Parallel branches write
only through the reducers below, so concurrent tasks cannot overwrite each other.
"""

from __future__ import annotations

import operator
from collections.abc import Mapping
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from inquestswarm.mcp_tools.evidence import Evidence

CauseName = Literal["timing_cutoff", "refund_netting", "fx_conversion", "duplicate_load", "scope_filter"]
Confidence = Literal["low", "medium", "high"]
OutcomeName = Literal["explained", "no_discrepancy", "insufficient_evidence"]
TaskOrigin = Literal["plan", "referral", "revision", "coverage"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- what a specialist answers with -----------------------------------------------------------------

class Referral(_Model):
    """A finding points outside the agent's own domain: which capability is needed, why, and on what evidence."""

    capability: str
    reason: str
    evidence_id: str


class FindingDraft(_Model):
    cause: CauseName | None = Field(description="null when no cause is established from this agent's evidence")
    claim: str
    amount_cents: StrictInt | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    confidence: Confidence = "medium"
    referral: Referral | None = None


class Withdrawal(_Model):
    """A revision may give up the finding it was asked to defend, instead of repeating a claim it cannot support."""

    finding_id: str
    reason: str


class SpecialistOutput(_Model):
    summary: str = ""
    findings: list[FindingDraft] = Field(default_factory=list)
    withdrawn: list[Withdrawal] = Field(default_factory=list, description="revision only: the previous finding, withdrawn")
    unavailable: list[str] = Field(default_factory=list, description="evidence that could not be obtained")


class Finding(FindingDraft):
    """A versioned finding. A revision keeps ``finding_id`` and raises ``version``."""

    finding_id: str
    version: int = 1
    agent: str
    task_id: str
    controlled_flaw: bool = False
    flaw_note: str | None = None
    withdrawn: bool = False  # the agent gave this finding up in a revision; it claims nothing and is not reviewed again
    withdrawal_reason: str | None = None

    @property
    def key(self) -> str:
        return f"{self.finding_id}@v{self.version}"


# --- lead investigator schemas ----------------------------------------------------------------------

class Delegation(_Model):
    agent: str
    question: str


class LeadPlan(_Model):
    hypotheses: list[str] = Field(default_factory=list)
    delegations: list[Delegation]


class RouteDecision(_Model):
    referral_id: str
    action: Literal["delegate", "dismiss"]
    agent: str | None = None
    question: str | None = None
    reason: str
    covered_by: str | None = Field(default=None, description="dismiss only: the ACCEPTED finding that already answers it")


class LeadRoute(_Model):
    decisions: list[RouteDecision]


class LeadReport(_Model):
    outcome: OutcomeName
    include_findings: list[str] = Field(default_factory=list)
    narrative: str
    limitations: list[str] = Field(default_factory=list)


# --- reviewer schemas -------------------------------------------------------------------------------

class LlmVerdict(_Model):
    finding_id: str
    verdict: Literal["accept", "revise"]
    reason: str = ""
    required_evidence: list[str] = Field(default_factory=list)


class ReviewerCritique(_Model):
    verdicts: list[LlmVerdict] = Field(default_factory=list)
    notes: str = ""


# --- records kept in the shared state ---------------------------------------------------------------

class Task(BaseModel):
    task_id: str
    agent: str
    question: str
    origin: TaskOrigin
    wave: int
    trigger_evidence_id: str | None = None
    referral_id: str | None = None
    prior_finding_key: str | None = None
    feedback: str | None = None
    binding: bool = False  # revision only: the rejection rested on a deterministic check, not only on the critique
    verification: bool = False  # the source verification the user required (workflow/source_check.py)


class TaskTiming(BaseModel):
    task_id: str
    agent: str
    wave: int
    started_at: str  # UTC ISO timestamp
    ended_at: str
    start_s: float  # seconds since the run started (monotonic clock)
    end_s: float
    outcome: Literal["done", "failed", "budget_exhausted"]

    @property
    def duration_s(self) -> float:
        return self.end_s - self.start_s


class StoredEvidence(BaseModel):
    evidence: Evidence
    agent: str
    task_id: str
    at: str


class ReferralRecord(BaseModel):
    referral_id: str
    from_agent: str
    finding_key: str | None  # None for coverage gaps raised by the reviewer
    referral: Referral
    candidates: list[str] = Field(default_factory=list)
    status: Literal["pending", "delegated", "dismissed", "unresolved", "skipped"] = "pending"
    task_id: str | None = None
    reason: str = ""


class FindingVerdict(BaseModel):
    finding_id: str
    version: int
    verdict: Literal["accept", "revise"]
    reason: str
    required_evidence: list[str] = Field(default_factory=list)
    deterministic_problems: list[str] = Field(default_factory=list)
    llm_reason: str = ""
    reservation: str = ""  # the critique's objection to an observation without a cause claim: recorded, never a revision


class CoverageGap(BaseModel):
    observation: str
    cause: str
    amount_cents: int
    capability: str
    bridge_evidence_id: str


class Review(BaseModel):
    round: int
    verdicts: list[FindingVerdict]
    gaps: list[CoverageGap] = Field(default_factory=list)
    llm_critique: Literal["ok", "failed", "skipped"] = "ok"
    bridge_evidence_id: str | None = None
    notes: str = ""


class Failure(BaseModel):
    kind: Literal["tool", "model", "malformed_output", "budget"]
    agent: str
    task_id: str
    detail: str


# --- the LangGraph state ----------------------------------------------------------------------------

def merge_dicts(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    return {**(left or {}), **(right or {})}


class InvestigationState(TypedDict, total=False):
    run_id: str
    case_id: str
    tasks: Annotated[list[Task], operator.add]
    pending: list[Task]  # the next wave; written only by planner, router and reviewer, never by parallel branches
    evidence: Annotated[dict[str, StoredEvidence], merge_dicts]
    findings: Annotated[dict[str, Finding], merge_dicts]  # keyed "<finding_id>@v<version>"
    referrals: Annotated[dict[str, ReferralRecord], merge_dicts]
    reviews: Annotated[list[Review], operator.add]
    timings: Annotated[list[TaskTiming], operator.add]
    failures: Annotated[list[Failure], operator.add]
    revision_round: int
    referral_waves: int
    budget_exhausted: Annotated[bool, operator.or_]
    status: str
    answer: dict[str, Any] | None
    narrative: str
    limitations: list[str]
    verification: list[str]
    notes: list[str]


def current_findings(findings: Mapping[str, Finding]) -> list[Finding]:
    """Latest version of every finding, ordered by finding ID."""
    latest: dict[str, Finding] = {}
    for f in findings.values():
        if f.finding_id not in latest or f.version > latest[f.finding_id].version:
            latest[f.finding_id] = f
    return sorted(latest.values(), key=lambda f: _natural(f.finding_id))


def _natural(text: str) -> list[Any]:
    import re

    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", text)]


def verdict_for(reviews: list[Review], finding: Finding) -> FindingVerdict | None:
    """The most recent verdict about exactly this version of a finding."""
    for review in reversed(reviews):
        for v in review.verdicts:
            if v.finding_id == finding.finding_id and v.version == finding.version:
                return v
    return None


def evidence_registry(stored: Mapping[str, StoredEvidence]) -> dict[str, Evidence]:
    return {k: v.evidence for k, v in stored.items()}
