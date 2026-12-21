r"""The five-agent LangGraph workflow.

    START -> plan -(Send per task)-> specialist* -> route_referrals -(Send)-> specialist* ...
                                                         |
                                                       review -(revision Send)-> specialist* -> route_referrals -> review ...
                                                         |  \-> route_gaps -(Send)-> specialist* ...
                                                       report -> END

* ``plan``       Lead Investigator reads the case (model-selected ``get_case``) and delegates >= 2 independent tasks.
* ``specialist`` Sales / Finance / BI Analyst: a tool-selection loop that ends in versioned findings (parallel via ``Send``).
* ``route_*``    Lead resolves referrals (an agent's finding, or a coverage gap found by the reviewer) against the
                 registry at runtime and decides to delegate or dismiss: handoffs follow discoveries, not fixed edges.
* ``review``     Evidence Reviewer: deterministic checks and the independent bridge first, then an LLM critique.
                 ``revise`` sends the finding back to its own analyst (bounded rounds).
* ``report``     Lead picks the outcome and findings; amounts are copied and verified deterministically.

Failure policy: a failed tool or task degrades the run; ``BudgetExhausted`` ends it cleanly with a clear status.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import partial
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from inquestswarm.llm import BudgetExhausted, ModelCallFailed, ModelGateway, UsageTotals
from inquestswarm.mcp_tools.access import ROLE_TOOLS
from inquestswarm.mcp_tools.client import McpToolbox, ToolCallFailed
from inquestswarm.mcp_tools.evidence import Evidence
from inquestswarm.mcp_tools.reconcile import requires_source_verification
from inquestswarm.observability import Tracer
from inquestswarm.policy import MATERIALITY_CENTS
from inquestswarm.workflow import prompts, source_check
from inquestswarm.workflow.answer import assemble_answer, default_outcome, settle_outcome, verify_answer
from inquestswarm.workflow.config import WorkflowConfig
from inquestswarm.workflow.node_tracing import traced
from inquestswarm.workflow.registry import AgentRegistry
from inquestswarm.workflow.review import (
    check_finding,
    coverage_gaps,
    dismissal_problem,
    duplicate_referrals,
    invented_evidence_refs,
    observable_causes,
)
from inquestswarm.workflow.runtime import AgentFailed, AgentRuntime, RunRecord, cited_evidence, render_evidence, specialist_validator
from inquestswarm.workflow.state import (
    Failure,
    Finding,
    FindingVerdict,
    InvestigationState,
    LeadPlan,
    LeadReport,
    LeadRoute,
    Referral,
    ReferralRecord,
    Review,
    ReviewerCritique,
    SpecialistOutput,
    StoredEvidence,
    Task,
    TaskTiming,
    current_findings,
    evidence_registry,
    verdict_for,
)
from inquestswarm.workflow.trace import Emitter, TraceEvent

logger = logging.getLogger("inquestswarm.workflow")

FLAW_DELTA_CENTS = 1_000  # the size of the deliberately wrong amount in the controlled flaw
SOURCE_AGENT = {"sales": "sales_analyst", "finance": "finance_analyst", "bi": "bi_analyst"}
_RUN_LEVEL = {"failed": "ERROR", "degraded": "WARNING", "budget_exhausted": "WARNING"}  # status -> Langfuse level of the root


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass
class WaveTiming:
    wave: int
    tasks: list[str]
    wall_s: float
    sum_s: float
    overlapped: bool


def concurrency_summary(timings: list[TaskTiming]) -> list[WaveTiming]:
    """Per wave: do the task intervals overlap, and is the wall time below the sum of the durations?"""
    waves: dict[int, list[TaskTiming]] = {}
    for t in timings:
        waves.setdefault(t.wave, []).append(t)
    out = []
    for wave, items in sorted(waves.items()):
        overlapped = any(a.start_s < b.end_s and b.start_s < a.end_s
                         for i, a in enumerate(items) for b in items[i + 1:])
        out.append(WaveTiming(wave, [t.task_id for t in items], max(t.end_s for t in items) - min(t.start_s for t in items),
                              sum(t.duration_s for t in items), overlapped))
    return out


@dataclass
class InvestigationResult:
    run_id: str
    case_id: str
    status: str  # completed | degraded | budget_exhausted | failed
    answer: dict[str, Any] | None
    narrative: str
    limitations: list[str]
    verification: list[str]
    findings: list[Finding]
    reviews: list[Review]
    referrals: dict[str, ReferralRecord]
    tasks: list[Task]
    timings: list[TaskTiming]
    failures: list[Failure]
    trace: list[TraceEvent]
    evidence: dict[str, Evidence]
    budget_used: int
    budget_limit: int
    budget_denied: int
    revision_rounds: int
    controlled_flaw: bool
    usage: UsageTotals = field(default_factory=UsageTotals)  # successful model calls only
    usage_by_agent: dict[str, UsageTotals] = field(default_factory=dict)
    elapsed_s: float = 0.0  # wall time of the run
    notes: list[str] = field(default_factory=list)
    tool_errors: dict[str, int] = field(default_factory=dict)  # failed MCP calls per discovered tool (0 for a healthy tool)
    source_verification: source_check.SourceVerification | None = None  # set only when the user required the check

    @property
    def concurrency(self) -> list[WaveTiming]:
        return concurrency_summary(self.timings)


class InvestigationWorkflow:
    def __init__(self, *, gateway: ModelGateway, toolbox: McpToolbox, run_id: str, registry: AgentRegistry | None = None,
                 config: WorkflowConfig | None = None, progress: Callable[[TraceEvent], None] | None = None,
                 tracer: Tracer | None = None, trace_info: dict[str, Any] | None = None) -> None:
        self.gateway = gateway
        self.run_id = run_id
        self.registry = registry or AgentRegistry()
        self.config = config or WorkflowConfig()
        self.tracer = tracer or Tracer()
        self.trace_info = trace_info or {}  # extra facts about the run for the root observation (for example the injected fault)
        self.toolbox = toolbox
        self.discovered_tools = sorted(toolbox.tools)
        self.emit = Emitter(run_id, progress, self.tracer)
        self.runtime = AgentRuntime(gateway, self.emit, self.config)
        self.roles = {role: toolbox.for_role(role) for role in ROLE_TOOLS}
        self.graph = self._build()

    # --- graph ----------------------------------------------------------------------------------------

    def _build(self):
        g = StateGraph(InvestigationState)
        for name, fn in (("plan", self.plan), ("specialist", self.specialist),
                         ("route_referrals", self.route_referrals), ("review", self.review),
                         ("route_gaps", self.route_gaps), ("report", self.report)):
            g.add_node(name, traced(self.tracer, name, fn))
        g.add_edge(START, "plan")
        g.add_conditional_edges("plan", lambda s: self._dispatch(s, "report"))
        g.add_edge("specialist", "route_referrals")
        g.add_conditional_edges("route_referrals", lambda s: self._dispatch(s, "review"))
        g.add_conditional_edges("review", self._after_review)
        g.add_conditional_edges("route_gaps", lambda s: self._dispatch(s, "report"))
        g.add_edge("report", END)
        return g.compile()

    async def run(self, case_id: str) -> InvestigationResult:
        info = {"case_id": case_id, "model": self.gateway.model, "budget_limit": self.gateway.budget.limit,
                "max_tokens": self.config.max_tokens, "controlled_flaw": self.config.controlled_flaw, **self.trace_info}
        with self.tracer.run(self.run_id, **info) as trace:
            self.tracer.event("mcp_discovery", tools=self.discovered_tools)
            self.emit.emit("run_start", case_id=case_id, model=self.gateway.model, budget_limit=self.gateway.budget.limit)
            initial: InvestigationState = {
                "run_id": self.run_id, "case_id": case_id, "tasks": [], "pending": [], "evidence": {}, "findings": {},
                "referrals": {}, "reviews": [], "timings": [], "failures": [], "revision_round": 0, "referral_waves": 0,
                "budget_exhausted": False, "status": "running", "answer": None, "narrative": "", "verification": []}
            final = await self.graph.ainvoke(initial, {"recursion_limit": 80})
            findings = sorted(final["findings"].values(), key=lambda f: (f.finding_id, f.version))
            status, limitations = final["status"], final.get("limitations", [])
            verification = self._source_verification(case_id, final)
            if verification is not None and not verification.performed and status != "budget_exhausted":
                status = "failed"  # a run that skipped what the user required did not complete successfully
                limitations = [*limitations, f"the requested source verification was not performed: {verification.detail}"]
            budget = self.gateway.budget
            result = InvestigationResult(
                run_id=self.run_id, case_id=case_id, status=status, answer=final["answer"],
                source_verification=verification,
                narrative=final["narrative"], limitations=limitations, verification=final["verification"],
                findings=findings, reviews=final["reviews"], referrals=final["referrals"], tasks=final["tasks"],
                timings=final["timings"], failures=final["failures"], trace=self.emit.events,
                evidence=evidence_registry(final["evidence"]), budget_used=budget.used, budget_limit=budget.limit,
                budget_denied=budget.denied, revision_rounds=final["revision_round"],
                controlled_flaw=any(f.controlled_flaw for f in findings), usage=self.gateway.usage.total,
                usage_by_agent=self.gateway.usage.by_agent(), elapsed_s=self.emit.now(), notes=final.get("notes", []),
                tool_errors={name: self.toolbox.failed_calls[name] for name in sorted(self.toolbox.tools)})
            self.emit.emit("run_end", status=result.status, model_calls=budget.used, outcome=(result.answer or {}).get("outcome"),
                           total_tokens=result.usage.total_tokens, elapsed_s=round(result.elapsed_s, 1))
            trace.finish(self._run_summary(result), level=_RUN_LEVEL.get(result.status), message=result.status)
            return result

    def _source_verification(self, case_id: str, final: InvestigationState) -> source_check.SourceVerification | None:
        if not requires_source_verification(case_id):
            return None
        review = final["reviews"][-1] if final["reviews"] else None
        registry = evidence_registry(final["evidence"])
        bridge = registry.get(review.bridge_evidence_id) if review and review.bridge_evidence_id else None
        result = source_check.check(final["tasks"], final["findings"], final["reviews"], registry, bridge)
        self.emit.emit("source_verification", agent=source_check.AGENT, performed=result.performed, detail=result.detail,
                       findings=result.finding_ids, evidence=result.evidence_ids)
        return result

    @staticmethod
    def _run_summary(result: InvestigationResult) -> dict[str, Any]:
        u = result.usage
        return {"status": result.status, "outcome": (result.answer or {}).get("outcome"),
                "unexplained_cents": (result.answer or {}).get("unexplained_cents"), "model_calls": result.budget_used,
                "budget_limit": result.budget_limit, "budget_denied": result.budget_denied, "tasks": len(result.tasks),
                "failures": len(result.failures), "revision_rounds": result.revision_rounds, "elapsed_s": round(result.elapsed_s, 2),
                "tokens": {"prompt": u.prompt_tokens, "completion": u.completion_tokens, "reasoning": u.reasoning_tokens,
                           "total": u.total_tokens, "truncated_replies": u.truncated_replies, "model_seconds": round(u.model_seconds, 2)},
                "by_agent": {a: {"calls": t.calls, "total_tokens": t.total_tokens} for a, t in result.usage_by_agent.items()}}

    def _payload(self, state: InvestigationState, task: Task) -> dict[str, Any]:
        prior = state["findings"].get(task.prior_finding_key) if task.prior_finding_key else None
        known: set[str] = set()
        trigger = None
        stored = state["evidence"].get(task.trigger_evidence_id or "")
        if stored is not None:
            trigger = render_evidence(stored.evidence, self.config.sample_rows)
            known.add(stored.evidence.evidence_id)
        if prior is not None:
            known |= set(prior.evidence_ids) | ({prior.referral.evidence_id} if prior.referral else set())
        return {"task": task, "case_id": state["case_id"], "prior": prior, "trigger": trigger, "known_ids": sorted(known)}

    def _dispatch(self, state: InvestigationState, otherwise: str):
        if state.get("budget_exhausted"):
            return "report"
        sends = [Send("specialist", self._payload(state, t)) for t in state.get("pending", [])]
        return sends or otherwise

    def _after_review(self, state: InvestigationState):
        if state.get("budget_exhausted"):
            return "report"
        if state.get("pending"):
            return self._dispatch(state, "report")
        if any(r.status == "pending" for r in state["referrals"].values()):
            return "route_gaps"
        return "report"

    # --- helpers --------------------------------------------------------------------------------------

    def _exhausted(self, agent: str, task_id: str) -> Failure:
        self.emit.emit("budget_exhausted", agent=agent, task_id=task_id, used=self.gateway.budget.used,
                       limit=self.gateway.budget.limit)
        return Failure(kind="budget", agent=agent, task_id=task_id, detail="the shared model-call budget is used up")

    @staticmethod
    def _case_evidence(registry: dict[str, Evidence], case_id: str) -> Evidence | None:
        return next((e for e in registry.values() if e.tool == "get_case" and e.args.get("case_id") == case_id), None)

    def _next_task_ids(self, state: InvestigationState, count: int) -> list[str]:
        start = len(state["tasks"]) + 1
        return [f"T{start + i}" for i in range(count)]

    def _next_wave(self, state: InvestigationState) -> int:
        return max((t.wave for t in state["tasks"]), default=0) + 1

    # --- Lead: plan -----------------------------------------------------------------------------------

    async def plan(self, state: InvestigationState) -> dict[str, Any]:
        case_id, lead = state["case_id"], self.roles["lead_investigator"]
        record = RunRecord()
        plan: LeadPlan | None = None
        failures: list[Failure] = []

        def validate(out: LeadPlan, _known: set[str]) -> None:
            agents = [d.agent for d in out.delegations]
            unknown = [a for a in agents if a not in {c.role for c in self.registry.delegable()}]
            if unknown:
                raise ValueError(f"cannot delegate to {unknown}; delegable agents: "
                                 f"{[c.role for c in self.registry.delegable()]}")
            if len(set(agents)) < 2:
                raise ValueError("delegate at least two independent investigations to two different agents")

        try:
            plan = await self.runtime.run(agent="lead_investigator", task_id="plan", phase="plan",
                                          system=prompts.lead_plan_system(self.registry), user=prompts.lead_plan_user(case_id),
                                          schema=LeadPlan, record=record, role=lead, tool_names=("get_case",),
                                          validator=validate)
        except BudgetExhausted:
            failures.append(self._exhausted("lead_investigator", "plan"))
            return {"evidence": record.evidence, "failures": record.failures + failures, "budget_exhausted": True,
                    "pending": [], "status": "budget_exhausted"}
        except (ModelCallFailed, AgentFailed) as exc:
            failures.append(Failure(kind="model" if isinstance(exc, ModelCallFailed) else "malformed_output",
                                    agent="lead_investigator", task_id="plan", detail=str(exc)[:200]))

        registry = evidence_registry(record.evidence)
        case_ev = self._case_evidence(registry, case_id)
        if case_ev is None:  # the lead never read the case brief: do it for it, visibly
            self.emit.emit("bootstrap_case", agent="lead_investigator", task_id="plan")
            try:
                case_ev = await lead.call("get_case", case_id=case_id)
                record.evidence[case_ev.evidence_id] = StoredEvidence(evidence=case_ev, agent="lead_investigator",
                                                                      task_id="plan", at=_now())
            except ToolCallFailed as exc:
                failures.append(Failure(kind="tool", agent="lead_investigator", task_id="plan", detail=f"get_case: {exc.reason}"))
                self.emit.emit("tool_failed", agent="lead_investigator", task_id="plan", tool="get_case", reason=exc.reason[:200])
                return {"evidence": record.evidence, "failures": record.failures + failures, "pending": [], "status": "failed",
                        "narrative": "The case brief could not be read; nothing was investigated."}
        if plan is None:
            sources = [r.values.get("source") for r in case_ev.rows if r.observation == "reported_figure"]
            agents = list(dict.fromkeys(SOURCE_AGENT[s] for s in sources if s in SOURCE_AGENT))
            if len(agents) < 2:
                agents = ["finance_analyst", "bi_analyst"] if "finance_analyst" not in agents else agents + ["bi_analyst"]
            self.emit.emit("plan_fallback", agent="lead_investigator", task_id="plan", agents=agents)
            delegations = [(a, f"Investigate case {case_id} from the point of view of your own data.") for a in agents]
        else:
            self.emit.emit("plan_ready", agent="lead_investigator", task_id="plan", hypotheses=plan.hypotheses)
            delegations = [(d.agent, d.question) for d in plan.delegations]
        tasks: list[Task] = []
        by_agent = dict(delegations)  # one task per agent
        required = requires_source_verification(case_id)
        if required:  # the user's requirement does not depend on the Lead remembering it
            if source_check.AGENT not in by_agent:
                self.emit.emit("required_delegation", agent="lead_investigator", to=source_check.AGENT)
            by_agent[source_check.AGENT] = f"{source_check.TASK_TEXT} {by_agent.get(source_check.AGENT, '')}".strip()
        for agent, question in by_agent.items():
            task = Task(task_id=f"T{len(tasks) + 1}", agent=agent, question=question, origin="plan", wave=1,
                        verification=required and agent == source_check.AGENT)
            tasks.append(task)
            self.emit.emit("delegation", agent="lead_investigator", task_id=task.task_id, to=agent, origin="plan",
                           question=question)
        return {"tasks": tasks, "pending": tasks, "evidence": record.evidence, "failures": record.failures + failures,
                "status": "running"}

    # --- specialists ----------------------------------------------------------------------------------

    async def specialist(self, payload: dict[str, Any]) -> dict[str, Any]:
        task: Task = payload["task"]
        record = RunRecord()
        start_s, started_at = self.emit.now(), _now()
        self.emit.emit("task_start", agent=task.agent, task_id=task.task_id, origin=task.origin, wave=task.wave,
                       question=task.question)
        outcome = "done"
        findings: dict[str, Finding] = {}
        referrals: dict[str, ReferralRecord] = {}
        failures: list[Failure] = []
        exhausted = False
        check_answer = partial(specialist_validator, allowed_causes=observable_causes(task.agent), prior=payload["prior"],
                               revising=payload["prior"] is not None, binding=task.binding)

        def validator(output: SpecialistOutput, known: set[str]) -> None:
            check_answer(output, known)
            if task.verification:
                own = {i: s.evidence for i, s in record.evidence.items()}
                if problem := source_check.answer_problem(output.findings, own):
                    raise ValueError(problem)

        try:
            out = await self.runtime.run(
                agent=task.agent, task_id=task.task_id, phase="investigate",
                system=prompts.specialist_system(task.agent, self.registry),
                user=prompts.specialist_user(task, payload["case_id"], trigger=payload["trigger"], prior=payload["prior"]),
                schema=SpecialistOutput, record=record, role=self.roles[task.agent],
                tool_names=tuple(sorted(ROLE_TOOLS[task.agent])),
                validator=validator,
                known_ids=set(payload["known_ids"]))
            findings, referrals = self._build_findings(task, out, payload["prior"])
        except BudgetExhausted:
            outcome, exhausted = "budget_exhausted", True
            failures.append(self._exhausted(task.agent, task.task_id))
        except (ModelCallFailed, AgentFailed) as exc:
            outcome = "failed"
            failures.append(Failure(kind="model" if isinstance(exc, ModelCallFailed) else "malformed_output",
                                    agent=task.agent, task_id=task.task_id, detail=str(exc)[:200]))
            self.emit.emit("task_failed", agent=task.agent, task_id=task.task_id, reason=str(exc)[:200])
        end_s = self.emit.now()
        self.emit.emit("task_end", agent=task.agent, task_id=task.task_id, outcome=outcome, duration_s=round(end_s - start_s, 3))
        timing = TaskTiming(task_id=task.task_id, agent=task.agent, wave=task.wave, started_at=started_at,
                            ended_at=_now(), start_s=start_s, end_s=end_s, outcome=outcome)  # type: ignore[arg-type]
        return {"evidence": record.evidence, "findings": findings, "referrals": referrals,
                "failures": record.failures + failures, "timings": [timing], "budget_exhausted": exhausted}

    def _build_findings(self, task: Task, out: SpecialistOutput, prior: Finding | None):
        findings: dict[str, Finding] = {}
        referrals: dict[str, ReferralRecord] = {}
        revised_index = None
        withdrawn = {w.finding_id: w.reason for w in out.withdrawn}
        gives_up = prior is not None and prior.finding_id in withdrawn
        if prior is not None and out.findings and not gives_up:
            revised_index = next((i for i, d in enumerate(out.findings) if d.cause == prior.cause), 0)
        for i, draft in enumerate(out.findings):
            if i == revised_index and prior is not None:
                finding_id, version = prior.finding_id, prior.version + 1
            else:
                finding_id, version = f"{task.task_id}.{i + 1}", 1
            finding = Finding(**draft.model_dump(), finding_id=finding_id, version=version, agent=task.agent,
                              task_id=task.task_id)
            findings[finding.key] = finding
            self.emit.emit("finding", agent=task.agent, task_id=task.task_id, finding=finding.finding_id,
                           version=version, cause=finding.cause, amount_cents=finding.amount_cents,
                           evidence=finding.evidence_ids, referral=finding.referral.capability if finding.referral else None)
            if finding.referral is not None:
                rid = f"R-{finding.finding_id}v{version}"
                referrals[rid] = ReferralRecord(referral_id=rid, from_agent=task.agent, finding_key=finding.key,
                                                referral=finding.referral)
                self.emit.emit("referral_raised", agent=task.agent, task_id=task.task_id, referral=rid,
                               capability=finding.referral.capability, reason=finding.referral.reason[:160],
                               trigger_evidence=finding.referral.evidence_id)
        if prior is not None and gives_up:
            # The analyst gives the claim up: a new version that claims nothing, kept for the record and never reviewed again.
            reason = withdrawn[prior.finding_id]
            gone = prior.model_copy(update={"version": prior.version + 1, "cause": None, "amount_cents": None, "referral": None,
                                            "confidence": "low", "withdrawn": True, "withdrawal_reason": reason,
                                            "task_id": task.task_id, "controlled_flaw": False, "flaw_note": None})
            findings[gone.key] = gone
            self.emit.emit("finding_withdrawn", agent=task.agent, task_id=task.task_id, finding=gone.finding_id,
                           version=gone.version, reason=reason[:160])
        return findings, referrals

    # --- Lead: routing referrals ---------------------------------------------------------------------

    async def route_referrals(self, state: InvestigationState) -> dict[str, Any]:
        return await self._route(state, after_review=False)

    async def route_gaps(self, state: InvestigationState) -> dict[str, Any]:
        return await self._route(state, after_review=True)

    async def _route(self, state: InvestigationState, *, after_review: bool) -> dict[str, Any]:
        records = {k: r for k, r in state["referrals"].items() if r.status == "pending"}
        if not records or state.get("budget_exhausted"):
            return {"pending": []}
        updated: dict[str, ReferralRecord] = {}
        settled = {k: r for k, r in state["referrals"].items() if r.status != "pending"}
        for k, original in duplicate_referrals(records, settled).items():
            # The same capability asked about the same evidence cannot yield anything new: no lookup, no routing call, no task.
            r = records.pop(k)
            updated[k] = r.model_copy(update={"status": "skipped", "reason": f"duplicate of {original}: same capability and trigger evidence"})
            self.emit.emit("referral_duplicate", agent="lead_investigator", referral=k, duplicate_of=original,
                           capability=r.referral.capability, trigger_evidence=r.referral.evidence_id)
        if not records:
            return {"referrals": updated, "pending": []}
        if not after_review and state["referral_waves"] >= self.config.max_referral_waves:
            for k, r in records.items():
                updated[k] = r.model_copy(update={"status": "skipped", "reason": "referral wave limit reached"})
                self.emit.emit("referral_skipped", agent="lead_investigator", referral=k, reason="wave limit")
            return {"referrals": updated, "pending": []}

        offered: list[dict[str, Any]] = []
        for k, r in records.items():
            candidates = [c.role for c in self.registry.lookup(r.referral.capability)]
            self.emit.emit("referral_lookup", agent="lead_investigator", referral=k, capability=r.referral.capability,
                           from_agent=r.from_agent, candidates=candidates, trigger_evidence=r.referral.evidence_id)
            if not candidates:
                updated[k] = r.model_copy(update={"status": "unresolved", "reason": "no registered agent has this capability"})
                self.emit.emit("referral_unresolved", agent="lead_investigator", referral=k, capability=r.referral.capability)
                continue
            updated[k] = r.model_copy(update={"candidates": candidates})
            offered.append({"referral_id": k, "from_agent": r.from_agent, "capability": r.referral.capability,
                            "reason": r.referral.reason, "evidence_id": r.referral.evidence_id, "candidates": candidates})
        if not offered:
            return {"referrals": updated, "pending": []}

        failures: list[Failure] = []
        decisions: dict[str, tuple[str, str | None, str, str, str | None]] = {}  # id -> (action, agent, question, reason, covered_by)
        current = [f for f in current_findings(state["findings"]) if not f.withdrawn]
        verified = [f.finding_id for f in current if (v := verdict_for(state["reviews"], f)) and v.verdict == "accept"]
        capacity = self.config.max_tasks - len(state["tasks"])
        record = RunRecord()
        delegable = {c.role for c in self.registry.delegable()}

        def validate(out: LeadRoute, _known: set[str]) -> None:
            ids = {o["referral_id"] for o in offered}
            for d in out.decisions:
                if d.referral_id not in ids:
                    raise ValueError(f"unknown referral_id {d.referral_id!r}; offered: {sorted(ids)}")
                if d.action == "delegate" and d.agent not in delegable:
                    raise ValueError(f"cannot delegate to {d.agent!r}; delegable agents: {sorted(delegable)}")

        try:
            out = await self.runtime.run(agent="lead_investigator", task_id="route", phase="route",
                                         system=prompts.lead_route_system(self.registry),
                                         user=prompts.route_user(offered, current, len(state["tasks"]),
                                                                 self.config.max_tasks, verified),
                                         schema=LeadRoute, record=record, validator=validate)
            for d in out.decisions:
                decisions[d.referral_id] = (d.action, d.agent, d.question or "", d.reason, d.covered_by)
        except BudgetExhausted:
            failures.append(self._exhausted("lead_investigator", "route"))
            return {"referrals": updated, "failures": failures, "budget_exhausted": True, "pending": []}
        except (ModelCallFailed, AgentFailed) as exc:
            failures.append(Failure(kind="model" if isinstance(exc, ModelCallFailed) else "malformed_output",
                                    agent="lead_investigator", task_id="route", detail=str(exc)[:200]))
            self.emit.emit("route_fallback", agent="lead_investigator", reason=str(exc)[:160])
            for o in offered:  # deterministic fallback: the first resolved candidate takes each referral
                decisions[o["referral_id"]] = ("delegate", o["candidates"][0],
                                               f"Follow up on evidence {o['evidence_id']}: {o['reason']}", "route fallback", None)

        new_tasks: list[Task] = []
        ids = self._next_task_ids(state, len(offered))
        wave = self._next_wave(state)
        for o in offered:
            k = o["referral_id"]
            action, agent, question, reason, covered_by = decisions.get(k, ("dismiss", None, "", "no decision was made", None))
            r = updated[k]
            if action == "dismiss":
                # A dismissal must rest on a finding the reviewer accepted. Otherwise a claim that was never verified
                # (and may be rejected a moment later) would silently remove the very check that could test it.
                problem = dismissal_problem(covered_by, o["capability"], current, state["reviews"])
                if problem is not None:
                    self.emit.emit("dismissal_overruled", agent="lead_investigator", referral=k, why=problem,
                                   lead_reason=reason[:160])
                    action, agent, question = "delegate", o["candidates"][0], ""
                    reason = f"dismissal overruled: {problem}"[:300]
            if action == "delegate" and agent and len(new_tasks) < capacity:
                task = Task(task_id=ids[len(new_tasks)], agent=agent,
                            question=question or f"Follow up on evidence {o['evidence_id']}: {o['reason']}",
                            origin="coverage" if r.finding_key is None else "referral", wave=wave,
                            trigger_evidence_id=o["evidence_id"], referral_id=k)
                new_tasks.append(task)
                updated[k] = r.model_copy(update={"status": "delegated", "task_id": task.task_id, "reason": reason})
                self.emit.emit("delegation", agent="lead_investigator", task_id=task.task_id, to=agent, origin=task.origin,
                               referral=k, trigger_evidence=o["evidence_id"], capability=o["capability"], reason=reason[:160],
                               resolved_from_registry=agent in o["candidates"])
            else:
                why = reason if action == "dismiss" else "task limit reached"
                updated[k] = r.model_copy(update={"status": "dismissed" if action == "dismiss" else "skipped", "reason": why})
                self.emit.emit("referral_dismissed", agent="lead_investigator", referral=k, reason=why[:160])
        return {"referrals": updated, "tasks": new_tasks, "pending": new_tasks, "failures": failures,
                "referral_waves": state["referral_waves"] + (0 if after_review else 1)}

    # --- Evidence Reviewer ----------------------------------------------------------------------------

    async def review(self, state: InvestigationState) -> dict[str, Any]:
        rnd, case_id = state["revision_round"], state["case_id"]
        if state.get("budget_exhausted"):
            return {"pending": []}
        reviewer = self.roles["evidence_reviewer"]
        task_id = f"review-{rnd + 1}"
        record = RunRecord()
        failures: list[Failure] = []
        bridge: Evidence | None = None
        try:  # deterministic reconciliation, chosen by code and not by the model
            bridge = await reviewer.call("compute_bridge", case_id=case_id)
            record.evidence[bridge.evidence_id] = StoredEvidence(evidence=bridge, agent="evidence_reviewer",
                                                                 task_id=task_id, at=_now())
            self.emit.emit("tool_result", agent="evidence_reviewer", task_id=task_id, tool="compute_bridge",
                           evidence_id=bridge.evidence_id, rows=bridge.row_count, residual_cents=bridge.residual_cents)
        except ToolCallFailed as exc:
            failures.append(Failure(kind="tool", agent="evidence_reviewer", task_id=task_id, detail=f"compute_bridge: {exc.reason}"))
            self.emit.emit("tool_failed", agent="evidence_reviewer", task_id=task_id, tool="compute_bridge", reason=exc.reason[:200])

        reviews_so_far = state["reviews"]
        current = current_findings(state["findings"])
        to_review = [f for f in current if not f.withdrawn
                     if (v := verdict_for(reviews_so_far, f)) is None or v.verdict != "accept"]
        flawed: dict[str, Finding] = {}
        if self.config.controlled_flaw and not any(f.controlled_flaw for f in state["findings"].values()):
            target = next((f for f in to_review if f.version == 1 and f.cause and f.amount_cents is not None), None)
            if target is not None:
                bad = target.model_copy(update={
                    "amount_cents": target.amount_cents + FLAW_DELTA_CENTS, "controlled_flaw": True,
                    "flaw_note": f"CONTROLLED FLAW injected by the workflow: amount {target.amount_cents} -> "
                                 f"{target.amount_cents + FLAW_DELTA_CENTS}"})
                flawed[bad.key] = bad
                to_review = [bad if f.key == bad.key else f for f in to_review]
                current = [bad if f.key == bad.key else f for f in current]
                self.emit.emit("controlled_flaw", agent="evidence_reviewer", task_id=task_id, finding=bad.finding_id,
                               controlled_flaw=True, note=bad.flaw_note)

        all_registry = {**evidence_registry(state["evidence"]), **evidence_registry(record.evidence)}
        det = {f.finding_id: check_finding(f, all_registry, bridge) for f in to_review}
        final_round = rnd >= self.config.max_rounds
        llm: dict[str, Any] = {}
        critique_status = "skipped"
        notes = ""
        if to_review:
            bridge_summary = bridge.summary if bridge else "bridge unavailable"
            cited, not_shown = cited_evidence(to_review, all_registry, max_rows=self.config.sample_rows)

            def validate(out: ReviewerCritique, known: set[str]) -> None:
                unknown = [v.finding_id for v in out.verdicts if v.finding_id not in det]
                if unknown:
                    raise ValueError(f"verdicts for unknown findings {unknown}; findings under review: {sorted(det)}")
                for v in out.verdicts:  # feedback may only name evidence that exists; an analyst cannot fetch an invented ID
                    invented = invented_evidence_refs([v.reason, *v.required_evidence], known)
                    if invented:
                        raise ValueError(
                            f"verdict for {v.finding_id} names evidence IDs that do not exist: {', '.join(invented)}. Existing IDs: "
                            f"{', '.join(sorted(known)[:12]) or 'none'}. Never invent an ID: cite an existing one, or describe the "
                            "missing evidence in words (which tool or kind of record)")

            try:
                out = await self.runtime.run(
                    agent="evidence_reviewer", task_id=task_id, phase="critique", system=prompts.reviewer_system(),
                    user=prompts.critique_user(case_id, to_review, det, bridge_summary, final_round,
                                                {i: e.tool for i, e in sorted(all_registry.items())}, cited, not_shown),
                    schema=ReviewerCritique, record=record, role=reviewer, tool_names=("get_case", "trace_order"),
                    validator=validate, known_ids=set(all_registry))
                llm = {v.finding_id: v for v in out.verdicts}
                critique_status, notes = "ok", out.notes
            except BudgetExhausted:
                failures.append(self._exhausted("evidence_reviewer", task_id))
                return {"evidence": record.evidence, "failures": record.failures + failures, "findings": flawed,
                        "budget_exhausted": True, "pending": []}
            except (ModelCallFailed, AgentFailed) as exc:
                critique_status = "failed"
                failures.append(Failure(kind="model" if isinstance(exc, ModelCallFailed) else "malformed_output",
                                        agent="evidence_reviewer", task_id=task_id, detail=str(exc)[:200]))
                self.emit.emit("task_failed", agent="evidence_reviewer", task_id=task_id,
                               reason="LLM critique failed; deterministic verdicts only")

        verdicts: list[FindingVerdict] = []
        revision_tasks: list[Task] = []
        ids = self._next_task_ids(state, len(to_review))
        wave = self._next_wave(state)
        for f in to_review:
            problems, opinion = det[f.finding_id], llm.get(f.finding_id)
            wants_revision = opinion is not None and opinion.verdict == "revise"
            # An observation (no cause claimed) has nothing to defend: the critique's objection is kept as a reservation
            # and a limitation, but it never sends the finding around another revision cycle. Only a binding problem does.
            observation = f.cause is None and not problems
            if problems or (wants_revision and not final_round and not observation):
                reasons = problems + ([opinion.reason] if wants_revision and opinion.reason else [])
                required = list(opinion.required_evidence) if opinion else []
                verdict = FindingVerdict(finding_id=f.finding_id, version=f.version, verdict="revise",
                                         reason="; ".join(reasons), required_evidence=required,
                                         deterministic_problems=problems, llm_reason=opinion.reason if opinion else "")
                if not final_round:
                    feedback = "; ".join(reasons) + (f". Required: {', '.join(required)}" if required else "")
                    revision_tasks.append(Task(task_id=ids[len(revision_tasks)], agent=f.agent, origin="revision", wave=wave,
                                               question=f"Revise finding {f.finding_id} (version {f.version}).",
                                               prior_finding_key=f.key, feedback=feedback, binding=bool(problems)))
                    self.emit.emit("revision_requested", agent="evidence_reviewer", task_id=task_id, finding=f.finding_id,
                                   version=f.version, to=f.agent, feedback=feedback[:300], controlled_flaw=f.controlled_flaw)
                else:
                    self.emit.emit("finding_unresolved", agent="evidence_reviewer", task_id=task_id, finding=f.finding_id,
                                   reason="; ".join(reasons)[:300])
            else:
                if wants_revision and observation:
                    kept, note = opinion.reason or "the critique objected without a reason", " (observation without a cause claim; reservation recorded, no revision)"
                elif wants_revision:
                    kept, note = "", f" (reservation noted, no revision rounds left: {opinion.reason})"
                else:
                    kept, note = "", ""
                verdict = FindingVerdict(finding_id=f.finding_id, version=f.version, verdict="accept",
                                         reason="all deterministic checks passed" + note,
                                         llm_reason=opinion.reason if opinion else "", reservation=kept)
                self.emit.emit("finding_accepted", agent="evidence_reviewer", task_id=task_id, finding=f.finding_id,
                               version=f.version, observation_only=observation, reservation=kept[:160])
            verdicts.append(verdict)

        gaps = coverage_gaps(current, bridge) if bridge is not None else []
        gap_records: dict[str, ReferralRecord] = {}
        for gap in gaps:
            gid = f"G-{gap.observation}"
            self.emit.emit("coverage_gap", agent="evidence_reviewer", task_id=task_id, observation=gap.observation,
                           cause=gap.cause, amount_cents=gap.amount_cents)
            if gid not in state["referrals"] and not final_round:
                gap_records[gid] = ReferralRecord(
                    referral_id=gid, from_agent="evidence_reviewer", finding_key=None,
                    referral=Referral(capability=gap.capability, evidence_id=gap.bridge_evidence_id,
                                      reason=f"the independent bridge attributes {gap.amount_cents} cents to records observed as "
                                             f"{gap.observation}, but no finding claims {gap.cause}"))
        review = Review(round=rnd + 1, verdicts=verdicts, gaps=gaps, llm_critique=critique_status,  # type: ignore[arg-type]
                        bridge_evidence_id=bridge.evidence_id if bridge else None, notes=notes)
        spawned = bool(revision_tasks or gap_records)
        return {"reviews": [review], "evidence": record.evidence, "findings": flawed, "referrals": gap_records,
                "failures": record.failures + failures, "tasks": revision_tasks, "pending": revision_tasks,
                "revision_round": rnd + 1 if spawned else rnd}

    # --- Lead: report ---------------------------------------------------------------------------------

    async def report(self, state: InvestigationState) -> dict[str, Any]:
        case_id = state["case_id"]
        if state.get("budget_exhausted"):
            return {"status": "budget_exhausted", "answer": None, "limitations": [],
                    "narrative": f"Stopped: the shared model-call budget of {self.gateway.budget.limit} calls was used up before "
                                 "the investigation finished. No conclusion is reported.",
                    "verification": []}
        if state.get("status") == "failed":
            return {"answer": None, "verification": []}
        registry = evidence_registry(state["evidence"])
        case_ev = self._case_evidence(registry, case_id)
        assert case_ev is not None
        last_review = state["reviews"][-1] if state["reviews"] else None
        bridge = registry.get(last_review.bridge_evidence_id) if last_review and last_review.bridge_evidence_id else None
        current = [f for f in current_findings(state["findings"]) if f.cause]
        accepted = [f for f in current if (v := verdict_for(state["reviews"], f)) and v.verdict == "accept"]
        unresolved = [f for f in current if f not in accepted]
        failures_text = [f"{f.kind}: {f.agent} {f.detail}" for f in state["failures"]]
        bridge_json = ({"residual_cents": bridge.residual_cents, "summary": bridge.summary} if bridge else None)
        accepted_by_id = {f.finding_id: f for f in accepted}

        def validate(out: LeadReport, _known: set[str]) -> None:
            bad = [i for i in out.include_findings if i not in accepted_by_id]
            if bad:
                raise ValueError(f"findings {bad} are not accepted; accepted: {sorted(accepted_by_id)}")

        problems: list[str] = []
        report: LeadReport | None = None
        answer: dict[str, Any] = {}
        notes: list[str] = []
        lead_failure: Failure | None = None
        try:
            for attempt in (1, 2):
                report = await self.runtime.run(
                    agent="lead_investigator", task_id="report", phase="report", system=prompts.lead_report_system(),
                    user=prompts.report_user(case_id, case_ev.gap_cents or 0, accepted, unresolved, bridge_json, failures_text, problems),
                    schema=LeadReport, record=RunRecord(), validator=validate)
                answer, notes = assemble_answer(report.outcome, [accepted_by_id[i] for i in report.include_findings],
                                                case_ev, bridge)
                problems = verify_answer(answer, case_ev, bridge)
                if not problems:
                    break
                self.emit.emit("report_rejected", agent="lead_investigator", task_id="report", attempt=attempt, problems=problems)
        except BudgetExhausted:
            return {"status": "budget_exhausted", "answer": None, "verification": [], "limitations": [],
                    "failures": [self._exhausted("lead_investigator", "report")],
                    "narrative": "Stopped while writing the report: the shared model-call budget was used up. "
                                 "No conclusion is reported.", "budget_exhausted": True}
        except (ModelCallFailed, AgentFailed) as exc:
            lead_failure = Failure(kind="model" if isinstance(exc, ModelCallFailed) else "malformed_output",
                                   agent="lead_investigator", task_id="report", detail=str(exc)[:200])
            outcome = default_outcome(accepted, case_ev)
            answer, notes = assemble_answer(outcome, accepted, case_ev, bridge)
            problems = verify_answer(answer, case_ev, bridge)
            report = LeadReport(outcome=outcome, include_findings=[f.finding_id for f in accepted],  # type: ignore[arg-type]
                                narrative="The Lead Investigator could not write the report; the outcome was derived by rule "
                                          "from the accepted findings.", limitations=["lead report fallback"])
            self.emit.emit("report_fallback", agent="lead_investigator", task_id="report", reason=str(exc)[:160])
        assert report is not None
        answer, correction = settle_outcome(answer)  # the last word on `explained` belongs to the numbers, not to the model
        narrative = report.narrative
        if correction is not None:
            problems = verify_answer(answer, case_ev, bridge)
            notes = [*notes, correction]
            narrative = (f"OUTCOME CORRECTED: {correction}. The Lead's text below was written for the rejected outcome "
                         f"and is kept for the record.\n\n{narrative}")
            self.emit.emit("outcome_corrected", agent="lead_investigator", task_id="report", reason=correction)
        all_failures = state["failures"] + ([lead_failure] if lead_failure else [])
        degraded = bool(all_failures or problems or unresolved or correction)
        limitations = list(report.limitations) + notes
        for f in current_findings(state["findings"]):  # an observation's reservation is not a cause claim, but it is a limitation
            verdict = verdict_for(state["reviews"], f)
            if f.cause is None and not f.withdrawn and verdict is not None and verdict.verdict == "accept" and verdict.reservation:
                limitations.append(f"{f.finding_id} (observation without a cause claim), reviewer reservation: {verdict.reservation}")
        if unresolved:
            limitations.append("unresolved findings: " + ", ".join(f.finding_id for f in unresolved))
        self.emit.emit("report_ready", agent="lead_investigator", task_id="report", outcome=answer["outcome"],
                       unexplained_cents=answer["unexplained_cents"], verification_problems=problems)
        return {"status": "degraded" if degraded else "completed", "answer": answer, "narrative": narrative,
                "limitations": limitations, "verification": problems, "notes": notes,
                "failures": [lead_failure] if lead_failure else []}
