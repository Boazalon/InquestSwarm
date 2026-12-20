"""End-to-end workflow tests: real LangGraph, real MCP server (stdio), real ModelGateway and CallBudget.

Level: end-to-end with CONTROLLED MODEL RESPONSES (tests/scripted_agents.py): this proves the workflow's
coordination, tool use, delegation, concurrency, review, revision, failure and budget behaviour. It proves nothing
about how a real model behaves; that needs a live run, which has not been made.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest
from conftest import FAKE_KEY
from scripted_agents import ScriptedAgents

from inquestswarm.evaluation.scorer import load_expected, score
from inquestswarm.llm import CallBudget, ModelGateway
from inquestswarm.mcp_tools.access import ROLE_TOOLS
from inquestswarm.mcp_tools.client import McpToolbox
from inquestswarm.synthetic.generate import generate
from inquestswarm.workflow.config import WorkflowConfig
from inquestswarm.workflow.graph import InvestigationWorkflow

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


async def test_the_lead_may_dismiss_a_referral_and_says_why(toolbox, fake_provider):
    result, *_ = await investigate(toolbox, fake_provider, "S1", ScriptedAgents(dismiss_referrals=True))
    dismissed = kinds(result, "referral_dismissed")
    assert dismissed and all(e.detail["reason"] for e in dismissed)
    assert all(r.status == "dismissed" for r in result.referrals.values() if r.from_agent == "sales_analyst")
    assert len([t for t in result.tasks if t.origin == "referral"]) == 0 and judged(result, "S1").passed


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
    result, *_ = await investigate(toolbox, fake_provider, "S1", ScriptedAgents(finance_delta=100, dismiss_referrals=True))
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
    result, *_ = await investigate(toolbox, fake_provider, "S1", ScriptedAgents(dismiss_referrals=True),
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
                                   ScriptedAgents(reviewer_objects={"T2.1"}, dismiss_referrals=True))
    first = next(v for v in result.reviews[0].verdicts if v.finding_id == "T2.1")
    assert first.verdict == "revise" and not first.deterministic_problems and "beyond the evidence" in first.llm_reason
    assert [f.version for f in result.findings if f.finding_id == "T2.1"] == [1, 2]
    assert judged(result, "S2").passed


async def test_revision_is_bounded_and_an_unresolved_finding_is_not_reported(toolbox, fake_provider):
    agents = ScriptedAgents(finance_delta=100, finance_always_wrong=True, dismiss_referrals=True)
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
    result, agents, *_ = await investigate(toolbox, fake_provider, "S2", ScriptedAgents(first_report_wrong=True, dismiss_referrals=True))
    assert kinds(result, "report_rejected") and agents.count("lead_investigator", "report") == 2
    assert result.verification == [] and judged(result, "S2").passed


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
