"""End-to-end workflow tests: real LangGraph, real MCP server (stdio), real ModelGateway and CallBudget.

Level: end-to-end with CONTROLLED MODEL RESPONSES (tests/scripted_agents.py): this proves the workflow's
coordination, tool use, delegation, concurrency, review, revision, failure and budget behaviour. It proves nothing
about how a real model behaves; that needs a live run, which has not been made.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path

import pytest
from conftest import FAKE_KEY
from scripted_agents import ScriptedAgents

from inquestswarm.evaluation.scorer import load_expected, score
from inquestswarm.llm import CallBudget, ModelGateway
from inquestswarm.mcp_tools.access import ROLE_TOOLS, TOOL_OBSERVATIONS
from inquestswarm.mcp_tools.client import McpToolbox
from inquestswarm.synthetic.generate import generate
from inquestswarm.workflow.config import WorkflowConfig
from inquestswarm.workflow.graph import InvestigationWorkflow
from inquestswarm.workflow.state import Finding, FindingVerdict, Referral, ReferralRecord, Review

REPO = Path(__file__).resolve().parent.parent
EXPECTED = load_expected(REPO / "eval" / "expected.json")
CASE = {sid: c.case_id for sid, c in EXPECTED.items()}

pytestmark = pytest.mark.anyio

_opened: list[str] = []
sys.addaudithook(lambda event, args: _opened.append(str(args[0])) if event == "open" and args and "expected.json" in str(args[0]) else None)


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
def db_path(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("wf") / "inquest.db"
    generate(path, path.with_suffix(".json"))
    return path


@pytest.fixture(scope="module")
async def toolbox(db_path):
    async with McpToolbox.open(db_path, run_id="wf-test") as tb:
        yield tb


async def investigate(toolbox, fake_provider, sid, agents=None, *, limit=80, config=None, run_id="run-1"):
    agents = agents or ScriptedAgents()
    provider = fake_provider(agents)
    budget = CallBudget(limit, run_id=run_id)
    gateway = ModelGateway(budget, model="fake/model", api_key=FAKE_KEY, base_url="http://fake.test/v1",
                           http_client=provider.sync_client(), async_http_client=provider.async_client(),
                           sleep=lambda _s: None, backoff_s=0)
    workflow = InvestigationWorkflow(gateway=gateway, toolbox=toolbox, run_id=run_id, config=config or WorkflowConfig())
    result = await workflow.run(CASE[sid])
    assert provider.count == budget.used, "a model request bypassed the shared budget"
    return result, agents, provider, budget


def judged(result, sid):
    return score(result.answer, EXPECTED[sid], result.evidence)


def kinds(result, kind):
    return [e for e in result.trace if e.kind == kind]


# --- the whole workflow solves every scenario -------------------------------------------------------

@pytest.mark.parametrize("sid", ["S1", "S2", "S3", "S4", "S5", "S6"])
async def test_every_scenario_is_investigated_and_passes_the_scorer(toolbox, fake_provider, sid):
    result, agents, provider, budget = await investigate(toolbox, fake_provider, sid)
    verdict = judged(result, sid)
    assert verdict.passed, verdict.failures
    assert result.status == "completed" and result.verification == []
    assert result.answer["outcome"] == EXPECTED[sid].outcome.value
    assert budget.used == len(agents.calls) == provider.count and budget.denied == 0
    assert {t.agent for t in result.tasks if t.wave == 1} <= {"sales_analyst", "finance_analyst", "bi_analyst"}


async def test_five_agents_each_act_with_their_own_tools_and_prompt(toolbox, fake_provider):
    plan = ["sales_analyst", "finance_analyst", "bi_analyst"]
    result, agents, provider, _ = await investigate(toolbox, fake_provider, "S4", ScriptedAgents(plan=plan))
    roles = {role for role, _ in agents.calls}
    assert roles == {"lead_investigator", "sales_analyst", "finance_analyst", "bi_analyst", "evidence_reviewer"}
    heads = {body["messages"][0]["content"].splitlines()[0] for body in provider.bodies}
    assert len(heads) >= 7  # lead x3 phases, reviewer, and one distinct prompt per analyst
    prompts = {h: next(b["messages"][0]["content"] for b in provider.bodies if b["messages"][0]["content"].startswith(h))
               for h in heads}
    assert len(set(prompts.values())) == len(prompts)
    for body in provider.bodies:  # each agent is offered only its own allowlisted tools
        role = body["messages"][0]["content"].split()[0].removeprefix("[agent=")
        if body.get("tools"):
            assert {t["function"]["name"] for t in body["tools"]} <= ROLE_TOOLS[role]
    assert judged(result, "S4").passed


async def test_agents_select_mcp_tools_and_arguments_themselves(toolbox, fake_provider):
    result, *_ = await investigate(toolbox, fake_provider, "S2")
    selections = kinds(result, "tool_selected")
    assert {e.agent for e in selections} >= {"lead_investigator", "finance_analyst", "sales_analyst"}
    assert all(e.detail["args"] == {"case_id": CASE["S2"]} for e in selections)
    chosen = {(e.agent, e.detail["tool"]) for e in selections}
    assert ("lead_investigator", "get_case") in chosen and ("finance_analyst", "ledger_refund_treatment") in chosen
    assert ("sales_analyst", "sales_record_review") in chosen and not any(a == "sales_analyst" and t.startswith("ledger_") for a, t in chosen)
    assert result.evidence and all(e.evidence_id.startswith("EV-") for e in result.evidence.values())


# --- concurrency ------------------------------------------------------------------------------------

async def test_independent_investigations_run_concurrently_with_timing_evidence(toolbox, fake_provider):
    result, *_ = await investigate(toolbox, fake_provider, "S4", ScriptedAgents(latency_s=0.08))
    first = result.concurrency[0]
    assert first.wave == 1 and len(first.tasks) >= 2 and first.overlapped
    assert first.wall_s < first.sum_s * 0.75, (first.wall_s, first.sum_s)
    wave1 = [t for t in result.timings if t.wave == 1]
    assert all(t.started_at < t.ended_at and t.end_s > t.start_s for t in wave1)
    starts, ends = [t.start_s for t in wave1], [t.end_s for t in wave1]
    assert max(starts) < min(ends)  # every task had started before the first one finished
    assert len(kinds(result, "task_start")) == len(kinds(result, "task_end")) == len(result.timings)


# --- discovery-based delegation ----------------------------------------------------------------------

async def test_a_finding_s_referral_is_resolved_from_the_registry_and_delegates_a_new_agent(toolbox, fake_provider):
    result, *_ = await investigate(toolbox, fake_provider, "S6", ScriptedAgents(plan=["sales_analyst", "bi_analyst"]))
    assert "finance_analyst" not in {t.agent for t in result.tasks if t.wave == 1}
    raised = next(e for e in kinds(result, "referral_raised") if e.agent == "sales_analyst")
    lookup = next(e for e in kinds(result, "referral_lookup") if e.detail["referral"] == raised.detail["referral"])
    delegation = next(e for e in kinds(result, "delegation") if e.detail.get("referral") == raised.detail["referral"])
    assert raised.detail["capability"] == lookup.detail["capability"] == "manual_journal_entries"
    assert lookup.detail["candidates"] == ["finance_analyst"] and delegation.detail["to"] == "finance_analyst"
    assert delegation.detail["trigger_evidence"] == raised.detail["trigger_evidence"] in result.evidence
    assert delegation.detail["resolved_from_registry"] is True
    trace = result.trace
    raised_at, delegated_at = trace.index(raised), trace.index(delegation)
    finance_start = next(i for i, e in enumerate(trace) if e.kind == "task_start" and e.agent == "finance_analyst")
    assert raised_at < delegated_at < finance_start  # the handoff happened because of the finding, not before it
    assert judged(result, "S6").passed


async def test_a_dismissal_that_rests_on_an_unverified_finding_is_overruled_and_the_referral_is_delegated(toolbox, fake_provider):
    result, *_ = await investigate(toolbox, fake_provider, "S1", ScriptedAgents(dismiss_referrals=True))
    overruled = kinds(result, "dismissal_overruled")
    assert overruled and all("accepted" in e.detail["why"] or "names no finding" in e.detail["why"] for e in overruled)
    assert not kinds(result, "referral_dismissed")
    sales_referrals = [r for r in result.referrals.values() if r.from_agent == "sales_analyst"]
    assert sales_referrals and all(r.status == "delegated" and r.task_id for r in sales_referrals)
    assert [t for t in result.tasks if t.origin == "referral"] and judged(result, "S1").passed


async def route_state(case_id, *, reviews):
    evidence_id = "EV-0000000000aa"
    covering = Finding(finding_id="T2.1", version=1, agent="finance_analyst", task_id="T2", cause="scope_filter", claim="c",
                       amount_cents=100, evidence_ids=[evidence_id])
    raised = Finding(finding_id="T1.1", version=1, agent="sales_analyst", task_id="T1", cause=None, claim="c",
                     evidence_ids=[evidence_id])
    referral = ReferralRecord(referral_id="R-T1.1v1", from_agent="sales_analyst", finding_key=raised.key,
                              referral=Referral(capability="ledger_coverage", reason="r", evidence_id=evidence_id))
    return {"case_id": case_id, "tasks": [], "pending": [], "evidence": {}, "findings": {covering.key: covering, raised.key: raised},
            "referrals": {referral.referral_id: referral}, "reviews": reviews, "failures": [], "referral_waves": 0,
            "budget_exhausted": False}


async def route_once(toolbox, fake_provider, agents, state):
    provider = fake_provider(agents)
    gateway = ModelGateway(CallBudget(10, run_id="route"), model="fake/model", api_key=FAKE_KEY, base_url="http://fake.test/v1",
                           http_client=provider.sync_client(), async_http_client=provider.async_client(),
                           sleep=lambda _s: None, backoff_s=0)
    workflow = InvestigationWorkflow(gateway=gateway, toolbox=toolbox, run_id="route")
    return await workflow._route(state, after_review=True), workflow


async def test_a_dismissal_citing_an_accepted_finding_of_the_same_capability_is_honoured(toolbox, fake_provider):
    accepted = Review(round=1, verdicts=[FindingVerdict(finding_id="T2.1", version=1, verdict="accept", reason="ok")])
    agents = ScriptedAgents(dismiss_referrals=True, dismiss_covered_by="T2.1")
    update, workflow = await route_once(toolbox, fake_provider, agents, await route_state(CASE["S1"], reviews=[accepted]))
    assert update["referrals"]["R-T1.1v1"].status == "dismissed" and not update["tasks"]
    assert [e.kind for e in workflow.emit.events if e.kind == "dismissal_overruled"] == []


async def test_the_same_dismissal_is_overruled_while_the_covering_finding_is_not_accepted(toolbox, fake_provider):
    agents = ScriptedAgents(dismiss_referrals=True, dismiss_covered_by="T2.1")
    update, workflow = await route_once(toolbox, fake_provider, agents, await route_state(CASE["S1"], reviews=[]))
    assert update["referrals"]["R-T1.1v1"].status == "delegated" and [t.agent for t in update["tasks"]] == ["finance_analyst"]
    assert any(e.kind == "dismissal_overruled" and "not accepted" in e.detail["why"] for e in workflow.emit.events)


async def test_a_referral_for_an_unknown_capability_stays_visible_and_unresolved(toolbox, fake_provider):
    result, *_ = await investigate(toolbox, fake_provider, "S1", ScriptedAgents(sales_capability="quantum_flux"))
    unresolved = kinds(result, "referral_unresolved")
    assert unresolved and unresolved[0].detail["capability"] == "quantum_flux"
    record = next(r for r in result.referrals.values() if r.from_agent == "sales_analyst")
    assert record.status == "unresolved" and record.candidates == [] and record.task_id is None
    assert judged(result, "S1").passed  # finance's own first-wave finding still explains the gap


async def test_the_reviewers_coverage_gap_delegates_the_agent_that_was_missing(toolbox, fake_provider):
    result, *_ = await investigate(toolbox, fake_provider, "S4", ScriptedAgents(plan=["finance_analyst", "sales_analyst"]))
    assert "bi_analyst" not in {t.agent for t in result.tasks if t.wave == 1}
    gap = next(e for e in kinds(result, "coverage_gap"))
    assert gap.detail["cause"] == "duplicate_load"
    delegated = next(t for t in result.tasks if t.agent == "bi_analyst")
    assert delegated.origin == "coverage" and delegated.trigger_evidence_id in result.evidence
    assert result.evidence[delegated.trigger_evidence_id].tool == "compute_bridge"
    assert judged(result, "S4").passed, judged(result, "S4").failures


# --- feedback and revision ---------------------------------------------------------------------------

async def test_the_reviewer_sends_a_wrong_amount_back_and_the_same_analyst_revises_it(toolbox, fake_provider):
    result, *_ = await investigate(toolbox, fake_provider, "S1", ScriptedAgents(finance_delta=100, no_referrals=True))
    versions = [(f.finding_id, f.version, f.amount_cents, f.agent) for f in result.findings if f.cause]
    assert versions == [("T2.1", 1, 296_750, "finance_analyst"), ("T2.1", 2, 296_650, "finance_analyst")]
    first, second = result.reviews[0], result.reviews[1]
    assert [(v.verdict, bool(v.deterministic_problems)) for v in first.verdicts if v.finding_id == "T2.1"] == [("revise", True)]
    reason = next(v.reason for v in first.verdicts if v.finding_id == "T2.1")
    assert "296650" in reason and "296750" in reason  # the feedback names both numbers
    assert [(v.finding_id, v.version, v.verdict) for v in second.verdicts] == [("T2.1", 2, "accept")]
    assert result.revision_rounds == 1
    revision = next(t for t in result.tasks if t.origin == "revision")
    assert revision.agent == "finance_analyst" and revision.prior_finding_key == "T2.1@v1" and revision.feedback
    assert not result.controlled_flaw and judged(result, "S1").passed


async def test_the_controlled_flaw_is_labelled_everywhere_and_gets_revised(toolbox, fake_provider, caplog):
    caplog.set_level(logging.INFO, logger="inquestswarm.workflow")
    result, *_ = await investigate(toolbox, fake_provider, "S1", ScriptedAgents(no_referrals=True),
                                   config=WorkflowConfig(controlled_flaw=True))
    v1 = next(f for f in result.findings if f.finding_id == "T2.1" and f.version == 1)
    v2 = next(f for f in result.findings if f.finding_id == "T2.1" and f.version == 2)
    assert v1.controlled_flaw and "CONTROLLED FLAW" in v1.flaw_note and v1.amount_cents == 296_650 + 1_000
    assert not v2.controlled_flaw and v2.amount_cents == 296_650
    assert result.controlled_flaw and kinds(result, "controlled_flaw")[0].detail["controlled_flaw"] is True
    assert any("controlled_flaw" in r.getMessage() and "run_id=run-1" in r.getMessage() for r in caplog.records)
    assert judged(result, "S1").passed


async def test_without_the_flag_nothing_is_flawed(toolbox, fake_provider):
    result, *_ = await investigate(toolbox, fake_provider, "S1")
    assert not result.controlled_flaw and not kinds(result, "controlled_flaw") and result.revision_rounds <= 1


async def test_a_qualitative_objection_by_the_reviewer_also_triggers_a_revision(toolbox, fake_provider):
    result, *_ = await investigate(toolbox, fake_provider, "S2",
                                   ScriptedAgents(reviewer_objects={"T2.1"}, no_referrals=True))
    first = next(v for v in result.reviews[0].verdicts if v.finding_id == "T2.1")
    assert first.verdict == "revise" and not first.deterministic_problems and "beyond the evidence" in first.llm_reason
    assert [f.version for f in result.findings if f.finding_id == "T2.1"] == [1, 2]
    assert judged(result, "S2").passed


async def test_revision_is_bounded_and_an_unresolved_finding_is_not_reported(toolbox, fake_provider):
    agents = ScriptedAgents(finance_delta=100, finance_always_wrong=True, no_referrals=True)
    result, _, _, budget = await investigate(toolbox, fake_provider, "S1", agents)
    assert [f.version for f in result.findings if f.finding_id == "T2.1"] == [1, 2, 3]
    assert result.revision_rounds == 2 and kinds(result, "finding_unresolved")
    assert result.status == "degraded" and result.answer["outcome"] == "insufficient_evidence"
    assert result.answer["causes"] == [] and "unresolved" in " ".join(result.limitations)
    assert len([t for t in result.tasks if t.agent == "finance_analyst"]) == 3  # the original task + 2 revisions
    assert budget.used < 40
    assert not judged(result, "S1").passed  # an honest failure is reported as one


# --- failures ---------------------------------------------------------------------------------------

async def test_a_denied_tool_is_reported_to_the_agent_and_the_run_continues(toolbox, fake_provider):
    before = toolbox.calls_sent
    result, *_ = await investigate(toolbox, fake_provider, "S2", ScriptedAgents(finance_tries="compute_bridge"))
    denied = kinds(result, "tool_denied")
    assert denied and denied[0].agent == "finance_analyst" and denied[0].detail["tool"] == "compute_bridge"
    assert any(f.kind == "tool" and "compute_bridge" in f.detail for f in result.failures)
    assert result.status == "degraded" and judged(result, "S2").passed
    assert toolbox.calls_sent > before


async def test_a_failing_tool_degrades_the_run_and_is_logged_with_the_run_id(db_path, fake_provider, caplog):
    caplog.set_level(logging.INFO)
    async with McpToolbox.open(db_path, run_id="fault-run", fault="ledger_recognition_shifts") as faulty:
        result, *_ = await investigate(faulty, fake_provider, "S1", run_id="fault-run")
    assert result.status == "degraded"
    failed = [f for f in result.failures if f.kind == "tool" and "ledger_recognition_shifts" in f.detail]
    assert failed and {f.agent for f in failed} == {"finance_analyst"}
    assert kinds(result, "tool_failed")
    assert result.answer["outcome"] != "explained" and not judged(result, "S1").passed
    assert result.verification, "the answer disagrees with the independent bridge and says so"
    assert any("run_id=fault-run" in r.getMessage() and "outcome=failed" in r.getMessage() for r in caplog.records)


async def test_a_malformed_lead_plan_falls_back_to_the_case_sources(toolbox, fake_provider):
    result, *_ = await investigate(toolbox, fake_provider, "S2", ScriptedAgents(bad_plan=True))
    fallback = kinds(result, "plan_fallback")
    assert fallback and set(fallback[0].detail["agents"]) == {"sales_analyst", "finance_analyst"}
    assert any(f.kind == "malformed_output" and f.agent == "lead_investigator" for f in result.failures)
    assert result.status == "degraded" and judged(result, "S2").passed


async def test_an_inconsistent_lead_report_is_sent_back_once_with_the_verification_problems(toolbox, fake_provider):
    result, agents, *_ = await investigate(toolbox, fake_provider, "S2", ScriptedAgents(first_report_wrong=True, no_referrals=True))
    assert kinds(result, "report_rejected") and agents.count("lead_investigator", "report") == 2
    assert result.verification == [] and judged(result, "S2").passed


async def test_a_lead_that_keeps_saying_explained_cannot_make_an_unexplained_gap_explained(toolbox, fake_provider):
    result, agents, *_ = await investigate(toolbox, fake_provider, "S2",
                                           ScriptedAgents(report_always_explained=True, no_referrals=True))
    assert agents.count("lead_investigator", "report") == 2 and len(kinds(result, "report_rejected")) == 2
    answer = result.answer
    assert answer["outcome"] == "insufficient_evidence" and answer["unexplained_cents"] != 0
    assert kinds(result, "outcome_corrected") and kinds(result, "report_ready")[0].detail["outcome"] == "insufficient_evidence"
    assert result.status == "degraded" and any("explained" in text for text in result.limitations)
    assert "corrected" in result.narrative.lower(), "the Lead's own text must not stand alone next to the corrected outcome"
    assert not judged(result, "S2").passed, "an honest abstention on an explainable case is still a failed task"


async def test_a_correct_timing_finding_is_accepted_because_the_reviewer_can_read_the_cited_dates(toolbox, fake_provider):
    """Run 5: the reviewer sent a correct timing_cutoff finding back twice because it saw evidence IDs and tool names, not rows."""
    result, agents, provider, _ = await investigate(toolbox, fake_provider, "S1", ScriptedAgents(reviewer_needs_rows=True))
    assert not kinds(result, "revision_requested"), [e.detail["feedback"] for e in kinds(result, "revision_requested")]
    assert judged(result, "S1").passed and result.status == "completed" and result.verification == []
    critiques = [b for b in provider.bodies if b["messages"][0]["content"].startswith("[agent=evidence_reviewer phase=critique")]
    assert critiques, "the reviewer ran"
    prompt = critiques[0]["messages"][1]["content"]
    cited = json.loads(re.search(r"^CITED_EVIDENCE_JSON: (.*)$", prompt, re.M).group(1))
    assert any(r["values"].get("recognition_date") and r["values"].get("order_date") for e in cited for r in e["sample_rows"])
    assert len(prompt) < 12_000, "the rows are bounded"


async def test_the_reviewer_still_sends_back_what_the_cited_rows_do_not_support(toolbox, fake_provider):
    """Showing rows must not turn the reviewer into a rubber stamp: a wrong amount is still caught, by the deterministic checks and
    by the reviewer's own objection."""
    result, *_ = await investigate(toolbox, fake_provider, "S1", ScriptedAgents(finance_delta=700, reviewer_needs_rows=True))
    assert kinds(result, "revision_requested")
    assert any(f.version == 2 for f in result.findings if f.agent == "finance_analyst"), "the finding was revised"
    assert judged(result, "S1").passed


async def test_the_reviewer_prompt_holds_only_cited_evidence_and_no_ground_truth(toolbox, fake_provider):
    result, _, provider, _ = await investigate(toolbox, fake_provider, "S4", ScriptedAgents(reviewer_needs_rows=True))
    prompts_ = [b["messages"][1]["content"] for b in provider.bodies if "phase=critique" in b["messages"][0]["content"]]
    assert prompts_
    for prompt in prompts_:
        findings = json.loads(re.search(r"^FINDINGS_JSON: (.*)$", prompt, re.M).group(1))
        cited_ids = {i for f in findings for i in f["evidence_ids"]}
        shown = json.loads(re.search(r"^CITED_EVIDENCE_JSON: (.*)$", prompt, re.M).group(1))
        assert {e["evidence_id"] for e in shown} <= cited_ids
        assert "expected" not in prompt.lower() and "scenario" not in prompt.lower()
    assert result.answer is not None


async def test_budget_exhaustion_stops_cleanly_with_a_clear_report(toolbox, fake_provider, caplog):
    caplog.set_level(logging.INFO)
    result, agents, provider, budget = await investigate(toolbox, fake_provider, "S1", limit=5, run_id="low-budget")
    assert result.status == "budget_exhausted" and result.answer is None
    assert budget.used == 5 == provider.count and budget.denied >= 1
    assert "budget of 5" in result.narrative and kinds(result, "budget_exhausted")
    assert any(f.kind == "budget" for f in result.failures)
    assert any("budget exhausted run_id=low-budget" in r.getMessage() for r in caplog.records)


# --- ground truth stays out of reach ------------------------------------------------------------------

async def test_agents_and_tools_never_touch_the_expected_answers(toolbox, fake_provider):
    _opened.clear()
    result, _, provider, _ = await investigate(toolbox, fake_provider, "S4")
    assert _opened == []
    sent = " ".join(m["content"] or "" for body in provider.bodies for m in body["messages"])
    assert "expected" not in sent.lower() and "scenario" not in sent.lower() and "S4" not in sent
    assert result.answer is not None


@pytest.mark.parametrize("limit", [1, 2, 3, 4, 6, 8, 10, 12, 14, 16, 20])
async def test_exhaustion_at_any_point_of_the_run_ends_cleanly(toolbox, fake_provider, limit):
    """Whichever call runs out of budget (plan, a specialist, routing, review or report), the run must stop
    without an exception, without a request beyond the limit and without claiming a conclusion."""
    result, _, provider, budget = await investigate(toolbox, fake_provider, "S2", limit=limit, run_id=f"sweep-{limit}")
    assert provider.count == budget.used <= limit
    if result.status == "budget_exhausted":
        assert result.answer is None and budget.used == limit and budget.denied >= 1
        assert "budget" in result.narrative.lower()
    else:
        assert result.answer is not None and budget.denied == 0


async def test_the_result_aggregates_token_usage_and_elapsed_time(toolbox, fake_provider):
    result, agents, _, budget = await investigate(toolbox, fake_provider, "S4", ScriptedAgents(latency_s=0.05))
    usage = result.usage
    assert usage.calls == budget.used == len(agents.calls)
    assert usage.total_tokens == 20 * usage.calls and usage.prompt_tokens + usage.completion_tokens == usage.total_tokens
    assert usage.truncated_replies == 0 and usage.model_seconds > 0
    assert set(result.usage_by_agent) == {"lead_investigator", "finance_analyst", "bi_analyst", "evidence_reviewer"} \
        | ({"sales_analyst"} if any(t.agent == "sales_analyst" for t in result.tasks) else set())
    assert sum(u.total_tokens for u in result.usage_by_agent.values()) == usage.total_tokens
    last_end = max(t.end_s for t in result.timings)
    assert result.elapsed_s >= last_end > 0
    assert usage.model_seconds > result.concurrency[0].wall_s  # overlapping calls add up to more than wall time


# --- reliability: the failures of the second live run -------------------------------------------------------

@pytest.mark.parametrize("sid", sorted(CASE))
async def test_declared_tool_observations_cover_what_every_tool_returns(toolbox, sid):
    for role, tools in ROLE_TOOLS.items():
        for tool in sorted(tools - {"trace_order"}):
            evidence = await toolbox.for_role(role).call(tool, case_id=CASE[sid])
            extra = {r.observation for r in evidence.rows} - TOOL_OBSERVATIONS[tool]
            assert not extra, f"{tool} returned undeclared observations {extra}"


async def test_the_default_output_allowance_is_1400_tokens_for_every_request_of_a_clean_run(toolbox, fake_provider):
    result, _, provider, budget = await investigate(toolbox, fake_provider, "S1")
    assert {b["max_tokens"] for b in provider.bodies} == {1400} and provider.count == budget.used == result.budget_used


async def test_a_claim_no_sales_tool_can_support_is_rejected_before_review_and_the_analyst_abstains(toolbox, fake_provider):
    agents = ScriptedAgents(sales_overclaims="scope_filter", no_referrals=True)
    result, *_ = await investigate(toolbox, fake_provider, "S1", agents)
    invalid = [e for e in kinds(result, "output_invalid") if e.agent == "sales_analyst"]
    assert invalid and "not_in_ledger" in invalid[0].detail["problem"] and "none of your tools" in invalid[0].detail["problem"]
    assert all(f.cause is None for f in result.findings if f.agent == "sales_analyst")
    assert not any(v.finding_id.startswith("T1") and v.verdict == "revise" for r in result.reviews for v in r.verdicts)
    assert judged(result, "S1").passed


async def test_a_stubborn_unsupported_claim_never_reaches_the_findings(toolbox, fake_provider):
    agents = ScriptedAgents(sales_overclaims="scope_filter", sales_stubborn=True, no_referrals=True)
    result, *_ = await investigate(toolbox, fake_provider, "S1", agents)
    assert [f for f in result.findings if f.agent == "sales_analyst"] == []  # the task failed, nothing was posted
    assert any(f.kind == "malformed_output" and f.agent == "sales_analyst" for f in result.failures)
    assert result.status == "degraded" and judged(result, "S1").passed  # finance's own finding still explains the gap


async def test_a_revision_can_withdraw_the_finding_instead_of_defending_it(toolbox, fake_provider):
    agents = ScriptedAgents(finance_delta=100, finance_withdraws=True, no_referrals=True)
    result, *_ = await investigate(toolbox, fake_provider, "S1", agents)
    versions = [f for f in result.findings if f.finding_id == "T2.1"]
    assert [f.version for f in versions] == [1, 2] and versions[1].withdrawn and versions[1].cause is None
    assert versions[1].withdrawal_reason == "my evidence does not support the amount"
    assert kinds(result, "finding_withdrawn")[0].detail["finding"] == "T2.1"
    reviewed = [(v.finding_id, v.version) for r in result.reviews for v in r.verdicts]
    assert ("T2.1", 2) not in reviewed  # a withdrawn finding is not reviewed again
    assert not any(e.detail.get("finding") == "T2.1" for e in kinds(result, "finding_unresolved"))
    assert all(c["amount_cents"] != 296_750 for c in (result.answer or {"causes": []})["causes"])  # the wrong number is gone


async def test_a_revision_that_defends_the_same_finding_unchanged_is_blocked(toolbox, fake_provider):
    agents = ScriptedAgents(finance_delta=100, finance_repeats=True, no_referrals=True)
    result, *_ = await investigate(toolbox, fake_provider, "S1", agents)
    blocked = [e for e in kinds(result, "output_invalid") if e.agent == "finance_analyst" and "repeats" in e.detail["problem"]]
    assert blocked and "withdraw" in blocked[0].detail["problem"]
    assert [f.version for f in result.findings if f.finding_id == "T2.1"] == [1]  # the repeat was never recorded
    assert any(f.kind == "malformed_output" and f.agent == "finance_analyst" for f in result.failures)
    assert result.status == "degraded" and all(c["amount_cents"] != 296_750 for c in result.answer["causes"])


# --- coordination: the failures of the third live run -------------------------------------------------------------

async def referral_state(case_id, records):
    """Shared state that holds only the given referrals (settled or pending), enough for one routing step."""
    evidence_id = "EV-617e653c862a"
    raised = Finding(finding_id="T1.1", version=1, agent="sales_analyst", task_id="T1", cause=None, claim="c",
                     evidence_ids=[evidence_id])
    return {"case_id": case_id, "tasks": [], "pending": [], "evidence": {}, "findings": {raised.key: raised},
            "referrals": {r.referral_id: r for r in records}, "reviews": [], "failures": [], "referral_waves": 0,
            "budget_exhausted": False}


def make_referral(rid, capability="ledger_coverage", evidence="EV-617e653c862a", status="pending"):
    return ReferralRecord(referral_id=rid, from_agent="sales_analyst", finding_key="T1.1@v1", status=status,
                          referral=Referral(capability=capability, reason="r", evidence_id=evidence))


async def test_a_referral_on_the_same_evidence_and_capability_as_an_earlier_one_is_not_delegated_again(toolbox, fake_provider):
    state = await referral_state(CASE["S1"], [make_referral("R-T1.1v1", status="delegated"), make_referral("R-T1.1v2")])
    agents = ScriptedAgents()
    update, workflow = await route_once(toolbox, fake_provider, agents, state)
    assert update["referrals"]["R-T1.1v2"].status == "skipped" and not update.get("tasks")
    assert "R-T1.1v1" in update["referrals"]["R-T1.1v2"].reason and "duplicate" in update["referrals"]["R-T1.1v2"].reason
    duplicate = next(e for e in workflow.emit.events if e.kind == "referral_duplicate")
    assert duplicate.detail["referral"] == "R-T1.1v2" and duplicate.detail["duplicate_of"] == "R-T1.1v1"
    assert agents.count("lead_investigator", "route") == 0  # nothing left to decide: no model call was spent on it


async def test_new_capability_or_new_evidence_is_still_delegated_next_to_a_repeat(toolbox, fake_provider):
    state = await referral_state(CASE["S1"], [
        make_referral("R1", status="delegated"), make_referral("R2"),  # repeat of R1
        make_referral("R3", capability="revenue_recognition_timing"),  # same evidence, other capability
        make_referral("R4", evidence="EV-4a01670d767f")])  # same capability, other evidence
    update, _ = await route_once(toolbox, fake_provider, ScriptedAgents(), state)
    assert {k: r.status for k, r in update["referrals"].items() if k != "R1"} == {"R2": "skipped", "R3": "delegated", "R4": "delegated"}
    assert len(update["tasks"]) == 2


async def test_a_reviewer_that_invents_evidence_ids_is_sent_back_and_the_ids_never_reach_an_analyst(toolbox, fake_provider):
    agents = ScriptedAgents(reviewer_invents=True, no_referrals=True)
    result, _, provider, _ = await investigate(toolbox, fake_provider, "S1", agents)
    critiques = [b["messages"][1]["content"] for b in provider.bodies if b["messages"][0]["content"].startswith("[agent=evidence_reviewer")]
    assert critiques and all("KNOWN_EVIDENCE_JSON" in text for text in critiques)  # the reviewer is shown the IDs that exist
    rejected = [e for e in kinds(result, "output_invalid") if e.agent == "evidence_reviewer"]
    assert rejected and "EV-REFUND-001" in rejected[0].detail["problem"] and "do not exist" in rejected[0].detail["problem"]
    texts = [t.feedback or "" for t in result.tasks] + [v.reason + " ".join(v.required_evidence) for r in result.reviews for v in r.verdicts]
    assert not any("EV-REFUND-001" in text for text in texts)
    assert judged(result, "S1").passed


async def test_a_reviewer_that_keeps_inventing_ids_loses_its_critique_and_only_the_deterministic_checks_decide(toolbox, fake_provider):
    agents = ScriptedAgents(reviewer_invents=True, reviewer_invents_stubborn=True, no_referrals=True)
    result, *_ = await investigate(toolbox, fake_provider, "S1", agents)
    assert result.reviews[0].llm_critique == "failed"
    assert any(f.kind == "malformed_output" and f.agent == "evidence_reviewer" for f in result.failures)
    assert not [t for t in result.tasks if t.origin == "revision"]  # nothing invented ever became a revision request
    assert result.status == "degraded" and judged(result, "S1").passed


async def test_a_finding_without_a_cause_is_accepted_with_the_reviewers_reservation_instead_of_a_revision(toolbox, fake_provider):
    agents = ScriptedAgents(reviewer_objects={"T1.1"}, no_referrals=True)
    result, *_ = await investigate(toolbox, fake_provider, "S1", agents)
    verdict = next(v for r in result.reviews for v in r.verdicts if v.finding_id == "T1.1")
    assert verdict.verdict == "accept" and "beyond the evidence" in verdict.reservation
    assert not [t for t in result.tasks if t.origin == "revision"] and result.revision_rounds == 0
    assert [f.version for f in result.findings if f.finding_id == "T1.1"] == [1]
    assert any("T1.1" in text and "beyond the evidence" in text for text in result.limitations)  # the limitation is kept
    accepted = next(e for e in kinds(result, "finding_accepted") if e.detail["finding"] == "T1.1")
    assert accepted.detail["observation_only"] is True and "beyond the evidence" in accepted.detail["reservation"]
    assert judged(result, "S1").passed


async def test_a_cause_claim_with_the_same_objection_is_still_revised(toolbox, fake_provider):
    """The relief is only for observations: a claim that goes beyond its evidence keeps its feedback-driven revision."""
    agents = ScriptedAgents(reviewer_objects={"T1.1", "T2.1"}, no_referrals=True)
    result, *_ = await investigate(toolbox, fake_provider, "S2", agents)
    revised = [t.prior_finding_key for t in result.tasks if t.origin == "revision"]
    assert revised == ["T2.1@v1"] and [f.version for f in result.findings if f.finding_id == "T2.1"] == [1, 2]
    assert judged(result, "S2").passed


async def test_the_pattern_of_the_third_live_run_now_ends_with_an_answer_inside_the_same_budget_of_30(toolbox, fake_provider):
    """Run 3: a sales observation without a cause, a self-referral, invented evidence IDs and a repeated referral used
    all 30 calls and ended without a conclusion. The same behaviours, scripted, must now finish within 30 calls."""
    agents = ScriptedAgents(sales_capability="sales_refunds", reviewer_invents=True)
    result, _, _, budget = await investigate(toolbox, fake_provider, "S1", agents, limit=30)
    assert result.status != "budget_exhausted" and result.answer is not None and budget.used < 30
    delegated = [(e.detail["capability"], e.detail["trigger_evidence"]) for e in kinds(result, "delegation") if e.detail.get("referral")]
    assert len(delegated) == len(set(delegated)), "the same capability was delegated twice on the same evidence"
    assert kinds(result, "referral_duplicate")
    assert judged(result, "S1").passed, judged(result, "S1").failures
