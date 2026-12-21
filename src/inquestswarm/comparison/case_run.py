"""The two-agent investigation both frameworks run: Finance Analyst, then an Evidence Reviewer.

Everything that decides something lives here, without model or tool calls and without a framework: the prompts, the semantic checks,
the registry lookup behind the handoff, the deterministic review, the revision rule and the conclusion. A framework
module only orchestrates these steps and runs the agent loop (model calls and tool calls), so a difference between
two comparison runs cannot come from two versions of the investigation logic.

The prompts, checks and verdict rules are the full application's (``workflow/``); what is new here is the two-agent
registry and the handoff instruction. Nothing in this module may read the expected answers.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any

from pydantic import BaseModel

from inquestswarm.mcp_tools.access import ROLE_TOOLS
from inquestswarm.mcp_tools.evidence import Evidence
from inquestswarm.observability import Tracer
from inquestswarm.workflow import prompts
from inquestswarm.workflow.answer import assemble_answer, default_outcome, settle_outcome, verify_answer
from inquestswarm.workflow.config import WorkflowConfig
from inquestswarm.workflow.registry import DEFAULT_CARDS, AgentCard, AgentRegistry
from inquestswarm.workflow.review import check_finding, invented_evidence_refs, observable_causes
from inquestswarm.workflow.runtime import RunRecord, cited_evidence, specialist_validator
from inquestswarm.workflow.state import (
    Finding,
    FindingVerdict,
    Review,
    ReviewerCritique,
    SpecialistOutput,
    StoredEvidence,
    Task,
    current_findings,
    evidence_registry,
    verdict_for,
)
from inquestswarm.workflow.trace import Emitter

logger = logging.getLogger("inquestswarm.comparison")

ANALYST = "finance_analyst"
REVIEWER = "evidence_reviewer"
REVIEW_CAPABILITY = "evidence_review"
BUDGET_PER_RUN = 12  # model-call attempts for one case in one framework, retries included
FLAW_DELTA_CENTS = 1_000


def comparison_config(*, controlled_flaw: bool = False) -> WorkflowConfig:
    """The limits both frameworks run under. One revision round, a fixed output limit (no doubling after a cut-off
    reply) and no per-reply tool cap, because CrewAI has no equivalent of either of the last two."""
    return WorkflowConfig(max_rounds=1, max_tool_calls_per_reply=8, max_tokens=1400, max_tokens_cap=1400,
                          controlled_flaw=controlled_flaw)


def comparison_registry() -> AgentRegistry:
    analyst = next(c for c in DEFAULT_CARDS if c.role == ANALYST)
    reviewer = AgentCard(REVIEWER, "Evidence Reviewer", ("evidence",), (), (REVIEW_CAPABILITY,),
                         "Verifies cause claims against their evidence and the independent bridge. Does not investigate.")
    return AgentRegistry((analyst, reviewer))


def handoff_instruction(registry: AgentRegistry) -> str:
    return ("HANDOFF: you do not conclude the case. A finding that claims a cause counts only after another registered agent has "
            "verified it, so `referral` is required on every finding whose cause is not null, whichever "
            "system its data comes from. Put it on that finding: a capability published by the agent that can verify it, why, and the "
            f"evidence_id that supports the claim.\nRegistered agents:\n{registry.describe()}")


@dataclass
class AgentRequest:
    """One agent task, as both frameworks receive it."""

    role: str
    phase: str
    task_id: str
    system: str
    user: str
    schema: type[BaseModel]
    tool_names: tuple[str, ...]
    validator: Callable[[Any, set[str]], None]
    known_ids: set[str]

    @property
    def component(self) -> str:
        return f"{self.role}:{self.phase}"


@dataclass(frozen=True)
class Handoff:
    from_agent: str
    to_agent: str
    capability: str
    reason: str
    evidence_id: str
    finding_key: str


@dataclass(frozen=True)
class Revision:
    prior: Finding
    feedback: str
    binding: bool  # the rejection rested on a deterministic check, not only on the critique


class CaseRun:
    """One investigation of one case. A fresh instance per run: nothing is shared between runs or frameworks."""

    def __init__(self, case_id: str, *, run_id: str = "-", controlled_flaw: bool = False,
                 registry: AgentRegistry | None = None, tracer: Tracer | None = None) -> None:
        self.case_id = case_id
        self.run_id = run_id
        self.tracer = tracer or Tracer()
        self.emitter = Emitter(run_id, tracer=self.tracer)  # handoffs and warnings, logged and traced alike in both frameworks
        self.config = comparison_config(controlled_flaw=controlled_flaw)
        self.registry = registry or comparison_registry()
        self.record = RunRecord()  # evidence and tool failures
        self.findings: dict[str, Finding] = {}
        self.reviews: list[Review] = []
        self.handoffs: list[Handoff] = []
        self.revision: Revision | None = None
        self.revisions = 0
        self.controlled_flaw_injected = False
        self.answer: dict[str, Any] | None = None
        self.problems: list[str] = []
        self._bridge: Evidence | None = None
        self._pending: tuple[list[Finding], dict[str, list[str]]] | None = None  # under review: findings, problems

    # --- shared helpers -------------------------------------------------------------------------------

    @contextlib.contextmanager
    def step(self, agent: str, name: str) -> Iterator[None]:
        """One agent step as one observation. Its model calls, tool calls and handoffs nest under it, and what the step
        added to the investigation becomes its output."""
        findings, reviews = set(self.findings), len(self.reviews)
        with self.tracer.agent(f"{agent}:{name}", agent=agent, task_id=name) as span:
            yield
            span.finish({
                "findings": [f"{k}:{f.cause}" for k, f in self.findings.items() if k not in findings],
                "verdicts": {f"{v.finding_id}@v{v.version}": v.verdict for r in self.reviews[reviews:] for v in r.verdicts}})

    def analysis_step(self) -> contextlib.AbstractContextManager[None]:
        return self.step(ANALYST, f"A{self.revisions + 1}")

    def review_step(self) -> contextlib.AbstractContextManager[None]:
        return self.step(REVIEWER, f"review-{len(self.reviews) + 1}")

    def evidence(self) -> dict[str, Evidence]:
        return evidence_registry(self.record.evidence)

    def current(self) -> list[Finding]:
        return current_findings(self.findings)

    def store(self, evidence: Evidence, *, agent: str) -> None:
        self.record.evidence.setdefault(evidence.evidence_id, StoredEvidence(
            evidence=evidence, agent=agent, task_id="code", at=datetime.now(UTC).isoformat(timespec="milliseconds")))

    def case_brief(self) -> Evidence | None:
        return next((e for e in self.evidence().values() if e.tool == "get_case" and e.args.get("case_id") == self.case_id), None)

    # --- Finance Analyst ------------------------------------------------------------------------------

    def analysis_request(self) -> AgentRequest:
        prior = self.revision.prior if self.revision else None
        task = Task(task_id=f"A{self.revisions + 1}", agent=ANALYST, wave=self.revisions + 1,
                    origin="revision" if self.revision else "plan",
                    question=(f"Revise finding {prior.finding_id} (version {prior.version})." if prior else
                              f"Investigate case {self.case_id} from your system's view: what explains the difference between the "
                              "two reported figures?"),
                    feedback=self.revision.feedback if self.revision else None,
                    binding=self.revision.binding if self.revision else False)
        known = (set(prior.evidence_ids) | ({prior.referral.evidence_id} if prior.referral else set())) if prior else set()
        check = partial(specialist_validator, allowed_causes=observable_causes(ANALYST), prior=prior, revising=prior is not None,
                        binding=self.revision.binding if self.revision else False)

        def validate(output: SpecialistOutput, seen: set[str]) -> None:
            for i, draft in enumerate(output.findings, 1):  # first: the shared check would suggest a null referral
                if draft.cause is not None and draft.referral is not None and draft.referral.evidence_id not in seen:
                    raise ValueError(f"finding {i}: referral.evidence_id {draft.referral.evidence_id!r} is not evidence you have "
                                     f"seen; cite one of: {', '.join(sorted(seen)) or 'none'}")
            check(output, seen)
            for i, draft in enumerate(output.findings, 1):
                if draft.cause is not None and (draft.referral is None or not self._receivers(draft.referral.capability)):
                    raise ValueError(f"finding {i} claims {draft.cause} but its referral does not reach another registered agent: "
                                     "a cause claim needs a referral whose capability is published by the agent that verifies it")

        return AgentRequest(
            role=ANALYST, phase="investigate", task_id=task.task_id,
            system=f"{prompts.specialist_system(ANALYST, self.registry, referral_required=True)}\n{handoff_instruction(self.registry)}",
            user=prompts.specialist_user(task, self.case_id, trigger=None, prior=prior),
            schema=SpecialistOutput, tool_names=tuple(sorted(ROLE_TOOLS[ANALYST])), validator=validate, known_ids=known)

    def _receivers(self, capability: str) -> list[str]:
        return [c.role for c in self.registry.lookup(capability) if c.role != ANALYST]

    def file_analysis(self, output: SpecialistOutput) -> Handoff | None:
        """Record the findings (a revision keeps its ID and raises the version) and resolve the handoff they ask for."""
        prior = self.revision.prior if self.revision else None
        self.revision = None
        withdrawn = {w.finding_id: w.reason for w in output.withdrawn}
        gives_up = prior is not None and prior.finding_id in withdrawn
        revised = None
        if prior is not None and output.findings and not gives_up:
            revised = next((i for i, d in enumerate(output.findings) if d.cause == prior.cause), 0)
        filed: list[Finding] = []
        used = {f.finding_id for f in self.findings.values()}
        for i, draft in enumerate(output.findings):
            if i == revised and prior is not None:
                finding_id, version = prior.finding_id, prior.version + 1
            else:
                finding_id = next(f"F{n}" for n in range(1, len(used) + 2) if f"F{n}" not in used)
                version = 1
            used.add(finding_id)
            filed.append(Finding(**draft.model_dump(), finding_id=finding_id, version=version, agent=ANALYST, task_id="analysis"))
        if prior is not None and gives_up:
            filed.append(prior.model_copy(update={
                "version": prior.version + 1, "cause": None, "amount_cents": None, "referral": None, "confidence": "low",
                "withdrawn": True, "withdrawal_reason": withdrawn[prior.finding_id], "controlled_flaw": False, "flaw_note": None}))
        for f in filed:
            self.findings[f.key] = f
            logger.info("run_id=%s finding=%s version=%d cause=%s amount_cents=%s referral=%s", self.run_id, f.finding_id,
                        f.version, f.cause, f.amount_cents, f.referral.capability if f.referral else None)
        for f in filed:
            if f.referral is not None and (receivers := self._receivers(f.referral.capability)):
                handoff = Handoff(ANALYST, receivers[0], f.referral.capability, f.referral.reason, f.referral.evidence_id, f.key)
                self.handoffs.append(handoff)
                self.emitter.emit("delegation", agent=ANALYST, task_id="analysis", to=handoff.to_agent,
                                  capability=handoff.capability, trigger_evidence=handoff.evidence_id, finding=handoff.finding_key,
                                  reason=handoff.reason[:200], resolved_from_registry=True)
                return handoff
        logger.warning("run_id=%s no handoff: no finding refers to another registered agent", self.run_id)
        return None

    # --- Evidence Reviewer ----------------------------------------------------------------------------

    @property
    def _final_round(self) -> bool:
        return self.revisions >= self.config.max_rounds

    def review_request(self, bridge: Evidence) -> AgentRequest:
        """Run the deterministic checks (and inject the labelled flaw, once), then describe the critique task."""
        self.store(bridge, agent=REVIEWER)
        self._bridge = bridge
        to_review = [f for f in self.current() if not f.withdrawn
                     if (v := verdict_for(self.reviews, f)) is None or v.verdict != "accept"]
        if self.config.controlled_flaw and not self.controlled_flaw_injected:
            target = next((f for f in to_review if f.version == 1 and f.cause and f.amount_cents is not None), None)
            if target is not None:
                bad = target.model_copy(update={
                    "amount_cents": target.amount_cents + FLAW_DELTA_CENTS, "controlled_flaw": True,
                    "flaw_note": f"CONTROLLED FLAW injected by the workflow: amount {target.amount_cents} -> "
                                 f"{target.amount_cents + FLAW_DELTA_CENTS}"})
                self.findings[bad.key] = bad
                self.controlled_flaw_injected = True
                to_review = [bad if f.key == bad.key else f for f in to_review]
                logger.warning("run_id=%s controlled_flaw=true finding=%s note=%s", self.run_id, bad.finding_id, bad.flaw_note)
        registry = self.evidence()
        problems = {f.finding_id: check_finding(f, registry, bridge) for f in to_review}
        self._pending = (to_review, problems)
        cited, not_shown = cited_evidence(to_review, registry, max_rows=self.config.sample_rows)

        def validate(out: ReviewerCritique, known: set[str]) -> None:
            unknown = [v.finding_id for v in out.verdicts if v.finding_id not in problems]
            if unknown:
                raise ValueError(f"verdicts for unknown findings {unknown}; findings under review: {sorted(problems)}")
            for v in out.verdicts:
                invented = invented_evidence_refs([v.reason, *v.required_evidence], known)
                if invented:
                    raise ValueError(
                        f"verdict for {v.finding_id} names evidence IDs that do not exist: {', '.join(invented)}. Existing IDs: "
                        f"{', '.join(sorted(known)[:12]) or 'none'}. Never invent an ID: cite an existing one, or describe the "
                        "missing evidence in words (which tool or kind of record)")

        return AgentRequest(
            role=REVIEWER, phase="critique", task_id=f"review-{len(self.reviews) + 1}", system=prompts.reviewer_system(),
            user=prompts.critique_user(self.case_id, to_review, problems, bridge.summary, self._final_round,
                                       {i: e.tool for i, e in sorted(registry.items())}, cited, not_shown),
            schema=ReviewerCritique, tool_names=("get_case", "trace_order"), validator=validate, known_ids=set(registry))

    def file_review(self, critique: ReviewerCritique | None) -> Revision | None:
        """Decide every verdict (``None``: the critique failed, the deterministic checks stand alone)."""
        assert self._pending is not None, "file_review needs a review_request first"
        to_review, problems = self._pending
        self._pending = None
        opinions = {v.finding_id: v for v in critique.verdicts} if critique else {}
        final = self._final_round
        verdicts: list[FindingVerdict] = []
        rejected: list[tuple[Finding, str, bool]] = []
        for f in to_review:
            found, opinion = problems[f.finding_id], opinions.get(f.finding_id)
            objects = opinion is not None and opinion.verdict == "revise"
            observation = f.cause is None and not found
            if found or (objects and not final and not observation):
                reasons = found + ([opinion.reason] if objects and opinion.reason else [])
                required = list(opinion.required_evidence) if opinion else []
                verdicts.append(FindingVerdict(
                    finding_id=f.finding_id, version=f.version, verdict="revise", reason="; ".join(reasons),
                    required_evidence=required, deterministic_problems=found, llm_reason=opinion.reason if opinion else ""))
                rejected.append((f, "; ".join(reasons) + (f". Required: {', '.join(required)}" if required else ""), bool(found)))
            else:
                verdicts.append(FindingVerdict(
                    finding_id=f.finding_id, version=f.version, verdict="accept", reason="all deterministic checks passed",
                    llm_reason=opinion.reason if opinion else "", reservation=opinion.reason if objects else ""))
        self.reviews.append(Review(round=len(self.reviews) + 1, verdicts=verdicts,
                                   llm_critique="ok" if critique else "failed",
                                   bridge_evidence_id=self._bridge.evidence_id if self._bridge else None))
        for v in verdicts:
            logger.info("run_id=%s verdict finding=%s version=%d verdict=%s reason=%s", self.run_id, v.finding_id, v.version,
                        v.verdict, v.reason[:200])
        if not rejected or final:
            return None
        finding, feedback, binding = rejected[0]  # one revision task; any other rejected finding stays unaccepted
        self.revisions += 1
        self.revision = Revision(prior=finding, feedback=feedback, binding=binding)
        self.emitter.emit("revision_requested", agent=REVIEWER, task_id=f"review-{len(self.reviews)}", to=ANALYST,
                          finding=finding.key, feedback=feedback[:300])
        return self.revision

    # --- conclusion -----------------------------------------------------------------------------------

    def conclude(self, case: Evidence) -> None:
        """Only accepted cause claims reach the answer; amounts are copied and checked by code, with no model call."""
        self.store(case, agent=REVIEWER)
        accepted = [f for f in self.current()
                    if f.cause and (v := verdict_for(self.reviews, f)) is not None and v.verdict == "accept"]
        answer, notes = assemble_answer(default_outcome(accepted, case), accepted, case, self._bridge)
        answer, correction = settle_outcome(answer)
        self.answer = answer
        self.problems = verify_answer(answer, case, self._bridge) + notes + ([correction] if correction else [])
        logger.info("run_id=%s concluded outcome=%s unexplained_cents=%d problems=%s", self.run_id, answer["outcome"],
                    answer["unexplained_cents"], self.problems)
