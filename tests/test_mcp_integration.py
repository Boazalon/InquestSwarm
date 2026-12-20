"""Integration tests over a real MCP connection: the server runs as a stdio subprocess.

Level: integration (component contracts). No model, no network, no API key. The solver below is
test-only code: it builds an answer purely from what the tools return, and the scorer then checks it
against the ground truth, which only the scorer side reads.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from inquestswarm.evaluation.scorer import SUPPORTING_OBSERVATIONS, Cause, load_expected, score
from inquestswarm.mcp_tools.client import McpToolbox, ToolAccessDenied, ToolCallFailed
from inquestswarm.mcp_tools.evidence import Evidence
from inquestswarm.policy import MATERIALITY_CENTS
from inquestswarm.synthetic.generate import generate

REPO = Path(__file__).resolve().parent.parent
EXPECTED = load_expected(REPO / "eval" / "expected.json")
CASE_ID = {sid: case.case_id for sid, case in EXPECTED.items()}
EXPECTED_TOOLS = {"get_case", "compute_bridge", "trace_order", "ledger_recognition_shifts", "ledger_refund_treatment",
                  "ledger_unbooked_orders", "ledger_unlinked_entries", "bi_duplicate_loads", "sales_record_review"}
OBSERVATION_TO_CAUSE = {obs: cause for cause, observations in SUPPORTING_OBSERVATIONS.items() for obs in observations}

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
def db_path(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("mcp") / "inquest.db"
    generate(path, path.with_suffix(".json"))
    return path


@pytest.fixture(scope="module")
async def toolbox(db_path):
    async with McpToolbox.open(db_path, run_id="test-run") as tb:
        yield tb


# --- the test-only solver ----------------------------------------------------------------------

async def investigate(case_id: str, analysts: list, reviewer=None) -> tuple[dict, dict[str, Evidence]]:
    """Run every detector the given roles may use, then build an answer from the evidence alone."""
    registry: dict[str, Evidence] = {}

    async def run(role, name):
        ev = await role.call(name, case_id=case_id)
        registry[ev.evidence_id] = ev
        return ev

    brief = await run(analysts[0], "get_case")
    claims = []
    for role in analysts:
        for spec in await role.list_tools():
            if spec.name.startswith(("ledger_", "bi_")):
                ev = await run(role, spec.name)
                observations = {r.observation for r in ev.rows}
                for cause in {OBSERVATION_TO_CAUSE[o] for o in observations if o in OBSERVATION_TO_CAUSE}:
                    claims.append({"cause": cause.value, "amount_cents": ev.amount_cents, "evidence_ids": [ev.evidence_id]})
    top = [brief.evidence_id]
    unexplained = brief.gap_cents - sum(c["amount_cents"] for c in claims)
    if reviewer is not None:  # independent confirmation of the numbers by the deterministic bridge
        bridge = await run(reviewer, "compute_bridge")
        assert bridge.residual_cents == unexplained, "reviewer's bridge disagrees with the analyst's findings"
        top.append(bridge.evidence_id)
    if abs(brief.gap_cents) <= MATERIALITY_CENTS:
        outcome = "no_discrepancy"
    elif abs(unexplained) > MATERIALITY_CENTS:
        outcome = "insufficient_evidence"
    else:
        outcome = "explained"
    answer = {"outcome": outcome, "gap_cents": brief.gap_cents, "unexplained_cents": unexplained,
              "causes": claims, "evidence_ids": top}
    return answer, registry


# --- discovery and access ----------------------------------------------------------------------

async def test_discovery_lists_typed_read_only_tools(toolbox):
    assert set(toolbox.tools) == EXPECTED_TOOLS
    for spec in toolbox.tools.values():
        assert spec.read_only, spec.name
        assert spec.output_schema, f"{spec.name} must declare a typed output"
        assert spec.description
        properties = set(spec.input_schema["properties"])
        assert properties in ({"case_id"}, {"order_id"}), f"{spec.name} takes only IDs, got {properties}"


async def test_roles_see_only_their_allowlisted_tools(toolbox):
    seen = {role: {t.name for t in await toolbox.for_role(role).list_tools()}
            for role in ("lead_investigator", "finance_analyst", "bi_analyst", "evidence_reviewer", "sales_analyst")}
    assert seen["lead_investigator"] == {"get_case", "compute_bridge"}
    assert "bi_duplicate_loads" not in seen["finance_analyst"]
    assert "ledger_refund_treatment" not in seen["bi_analyst"]
    assert not any(n.startswith(("ledger_", "bi_")) for n in seen["evidence_reviewer"] | seen["sales_analyst"])
    schemas = toolbox.for_role("bi_analyst").openai_tools()
    assert {s["function"]["name"] for s in schemas} == seen["bi_analyst"]
    assert all(s["type"] == "function" and "parameters" in s["function"] for s in schemas)


async def test_denied_call_never_reaches_the_server(toolbox):
    finance = toolbox.for_role("finance_analyst")
    before = toolbox.calls_sent
    for tool in ("compute_bridge", "bi_duplicate_loads", "not_a_tool"):
        with pytest.raises(ToolAccessDenied):
            await finance.call(tool, case_id=CASE_ID["S1"])
    assert toolbox.calls_sent == before


async def test_unknown_role_is_rejected(toolbox):
    with pytest.raises(KeyError):
        toolbox.for_role("intern")


async def test_invalid_and_unknown_arguments_fail_cleanly(toolbox):
    lead = toolbox.for_role("lead_investigator")
    for bad in ("bad", "INV-9999", "'; DROP TABLE sales_orders; --"):
        with pytest.raises(ToolCallFailed):
            await lead.call("get_case", case_id=bad)
    with pytest.raises(ToolCallFailed):
        await toolbox.for_role("finance_analyst").call("trace_order", order_id="ORD-209901-0001")
    still_works = await lead.call("get_case", case_id=CASE_ID["S1"])
    assert still_works.gap_cents == EXPECTED["S1"].gap_cents


async def test_a_timeout_is_reported_as_a_tool_failure(toolbox):
    lead = toolbox.for_role("lead_investigator")
    toolbox.timeout_s = 1e-6
    try:
        with pytest.raises(ToolCallFailed):
            await lead.call("get_case", case_id=CASE_ID["S1"])
    finally:
        toolbox.timeout_s = 30.0
    assert (await lead.call("get_case", case_id=CASE_ID["S1"])).gap_cents == EXPECTED["S1"].gap_cents


# --- evidence structure ------------------------------------------------------------------------

async def test_evidence_is_structured_and_stable(toolbox):
    finance = toolbox.for_role("finance_analyst")
    first = await finance.call("ledger_recognition_shifts", case_id=CASE_ID["S1"])
    again = await finance.call("ledger_recognition_shifts", case_id=CASE_ID["S1"])
    other = await finance.call("ledger_recognition_shifts", case_id=CASE_ID["S4"])
    assert first.evidence_id == again.evidence_id != other.evidence_id
    assert first.evidence_id.startswith("EV-") and first.source == "finance" and "ledger_entries" in first.tables
    assert first.args == {"case_id": CASE_ID["S1"]} and first.row_count == len(first.rows) == 4
    assert first.amount_cents == sum(r.amount_cents for r in first.rows) == EXPECTED["S1"].gap_cents
    for row in first.rows:  # an order record plus the ledger entry it rests on
        assert row.order_id == row.record_id and row.related_record_ids[0].startswith("LED-")
        assert row.values["recognition_date"][:7] != row.values["order_date"][:7]


async def test_non_order_records_are_supported_for_the_unlinked_journal_entry(toolbox):
    ev = await toolbox.for_role("finance_analyst").call("ledger_unlinked_entries", case_id=CASE_ID["S6"])
    assert ev.row_count == 1
    row = ev.rows[0]
    assert row.record_id.startswith("LED-") and row.order_id is None
    assert row.amount_cents == EXPECTED["S6"].gap_cents
    assert row.values["entry_type"] == "manual_adjustment" and "JE-1107" in row.values["memo"]


async def test_trace_order_returns_every_system_view_of_one_order(toolbox):
    order_id = EXPECTED["S2"].causes[0].order_ids[0]
    ev = await toolbox.for_role("sales_analyst").call("trace_order", order_id=order_id)
    tables = {r.values["table"] for r in ev.rows}
    assert {"sales_orders", "sales_refunds", "ledger_entries", "bi_fact_orders"} <= tables
    assert any(r.values.get("entry_type") == "refund_expense" for r in ev.rows)
    assert ev.amount_cents is None  # descriptive: it attributes nothing


async def test_case_brief_gives_both_metric_definitions_without_amounts_in_the_question(toolbox):
    ev = await toolbox.for_role("finance_analyst").call("get_case", case_id=CASE_ID["S3"])
    definitions = {r.values["source"]: r.values["definition"] for r in ev.rows}
    assert set(definitions) == {"finance", "bi"}
    assert "internal QA test orders" in definitions["bi"] and "test" not in definitions["finance"].lower()
    assert ev.gap_cents == EXPECTED["S3"].gap_cents
    assert "discrepancy" in ev.summary


# --- every scenario can be investigated and passes the scorer ------------------------------------

@pytest.mark.parametrize("sid", ["S1", "S2", "S3"])
async def test_comparison_scenarios_work_with_only_finance_analyst_and_evidence_reviewer(toolbox, sid):
    finance, reviewer = toolbox.for_role("finance_analyst"), toolbox.for_role("evidence_reviewer")
    answer, registry = await investigate(CASE_ID[sid], [finance], reviewer)
    result = score(answer, EXPECTED[sid], registry)
    assert result.passed, result.failures
    assert answer["outcome"] == "explained" and len(answer["causes"]) == 1


async def test_s3_hand_off_evidence_shows_why_the_orders_are_missing_from_the_ledger(toolbox):
    ev = await toolbox.for_role("finance_analyst").call("ledger_unbooked_orders", case_id=CASE_ID["S3"])
    assert ev.row_count == 4 and all(r.values["is_test_order"] and r.values["in_bi_fact_table"] for r in ev.rows)


async def test_s4_two_independent_causes_with_two_specialists(toolbox):
    answer, registry = await investigate(
        CASE_ID["S4"], [toolbox.for_role("finance_analyst"), toolbox.for_role("bi_analyst")],
        toolbox.for_role("evidence_reviewer"))
    assert {c["cause"] for c in answer["causes"]} == {"timing_cutoff", "duplicate_load"}
    assert score(answer, EXPECTED["S4"], registry).passed


@pytest.mark.parametrize("sid", ["S5", "S6"])
async def test_no_discrepancy_and_abstention_scenarios(toolbox, sid):
    finance, reviewer = toolbox.for_role("finance_analyst"), toolbox.for_role("evidence_reviewer")
    answer, registry = await investigate(CASE_ID[sid], [finance], reviewer)
    assert answer["causes"] == []
    assert answer["outcome"] == EXPECTED[sid].outcome.value
    assert score(answer, EXPECTED[sid], registry).passed


async def test_bridge_alone_reaches_the_same_numbers_without_the_ground_truth(toolbox):
    lead = toolbox.for_role("lead_investigator")
    for sid, case in EXPECTED.items():
        bridge = await lead.call("compute_bridge", case_id=case.case_id)
        by_cause: dict[Cause, int] = {}
        for row in bridge.rows:
            if row.observation in OBSERVATION_TO_CAUSE:
                cause = OBSERVATION_TO_CAUSE[row.observation]
                by_cause[cause] = by_cause.get(cause, 0) + row.amount_cents
        assert by_cause == {c.cause: c.amount_cents for c in case.causes}, sid
        assert bridge.residual_cents == case.unexplained_cents and bridge.gap_cents == case.gap_cents, sid


# --- evidence must support the claim, not just name an order ------------------------------------

async def test_citing_a_real_but_irrelevant_trace_does_not_support_a_claim(toolbox):
    finance = toolbox.for_role("finance_analyst")
    answer, registry = await investigate(CASE_ID["S1"], [finance])
    traces = [await finance.call("trace_order", order_id=o) for o in EXPECTED["S1"].causes[0].order_ids]
    registry.update({t.evidence_id: t for t in traces})
    answer["causes"][0]["evidence_ids"] = [t.evidence_id for t in traces]  # every order exists and is cited
    result = score(answer, EXPECTED["S1"], registry)
    assert not result.passed and any("no row that can show it" in f for f in result.failures)


async def test_a_cause_that_the_cited_evidence_cannot_show_is_rejected(toolbox):
    finance = toolbox.for_role("finance_analyst")
    answer, registry = await investigate(CASE_ID["S1"], [finance])
    answer["causes"][0]["cause"] = "scope_filter"  # right orders, right amount, wrong explanation
    assert not score(answer, EXPECTED["S1"], registry).passed


async def test_claiming_a_cause_in_a_month_without_one_is_rejected(toolbox):
    finance = toolbox.for_role("finance_analyst")
    answer, registry = await investigate(CASE_ID["S1"], [finance])
    shifts = [e for e in registry.values() if e.tool == "ledger_recognition_shifts"][0]
    answer = {**answer, "outcome": "explained", "gap_cents": 0, "unexplained_cents": 0}
    assert not score(answer, EXPECTED["S5"], {**registry, shifts.evidence_id: shifts}).passed


# --- controlled tool failure -------------------------------------------------------------------

async def test_injected_fault_fails_only_the_targeted_tool_and_is_logged(db_path, tmp_path):
    server_log = tmp_path / "server.log"
    with server_log.open("w") as errlog:
        async with McpToolbox.open(db_path, run_id="fault-run", fault="ledger_refund_treatment", errlog=errlog) as tb:
            finance = tb.for_role("finance_analyst")
            for _ in range(2):  # the fault is persistent, not a one-off
                with pytest.raises(ToolCallFailed, match="controlled fault injected"):
                    await finance.call("ledger_refund_treatment", case_id=CASE_ID["S2"])
            healthy = await finance.call("ledger_recognition_shifts", case_id=CASE_ID["S1"])
            assert healthy.row_count == 4
            bridge = await tb.for_role("evidence_reviewer").call("compute_bridge", case_id=CASE_ID["S2"])
            assert bridge.residual_cents == 0  # the run can still be completed by other means
    log = server_log.read_text()
    assert log.count("outcome=fault_injected") == 2 and "tool=ledger_refund_treatment" in log
    assert "run_id=fault-run" in log


def test_fault_spec_parsing():
    from inquestswarm.mcp_tools.server import parse_fault

    assert parse_fault("", EXPECTED_TOOLS) is None
    assert parse_fault("get_case", EXPECTED_TOOLS) == ("get_case", "error")
    assert parse_fault("get_case:error", EXPECTED_TOOLS) == ("get_case", "error")
    for bad in ("nope", "get_case:slow", ":error"):
        with pytest.raises(ValueError):
            parse_fault(bad, EXPECTED_TOOLS)


def test_server_refuses_to_start_with_a_misspelled_fault(db_path):
    proc = subprocess.run([sys.executable, "-m", "inquestswarm.mcp_tools.server", "--db", str(db_path)],
                          env={**os.environ, "INQUEST_FAULT": "ledger_refund_treatmnt"}, input="", text=True,
                          capture_output=True, timeout=30)
    assert proc.returncode != 0 and "unknown tool" in proc.stderr


# --- safety properties ---------------------------------------------------------------------------

async def test_database_is_never_modified(db_path, toolbox):
    digest = lambda: hashlib.sha256(db_path.read_bytes()).hexdigest()  # noqa: E731
    before = digest()
    for sid in EXPECTED:
        await toolbox.for_role("lead_investigator").call("compute_bridge", case_id=CASE_ID[sid])
    assert digest() == before
    from inquestswarm.mcp_tools.reconcile import open_readonly
    import sqlite3

    conn = open_readonly(db_path)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM sales_orders")
    conn.close()


def test_server_process_does_not_load_ground_truth_modules():
    code = ("import sys, inquestswarm.mcp_tools.server; "
            "bad = [m for m in sys.modules if m.startswith(('inquestswarm.synthetic', 'inquestswarm.evaluation'))]; "
            "print(json.dumps(bad))")
    out = subprocess.run([sys.executable, "-c", "import json; " + code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []


def test_server_subprocess_does_not_inherit_api_keys(monkeypatch):
    from mcp.client.stdio import get_default_environment

    for key in ("OPENROUTER_API_KEY", "LANGFUSE_SECRET_KEY", "DD_API_KEY"):
        monkeypatch.setenv(key, "secret-value")
    inherited = get_default_environment()
    assert not any("KEY" in name or "SECRET" in name for name in inherited)


# --- the sales analyst's own investigation tool -------------------------------------------------

async def test_sales_review_classifies_refunded_orders_from_the_sales_side(toolbox):
    ev = await toolbox.for_role("sales_analyst").call("sales_record_review", case_id=CASE_ID["S2"])
    assert ev.source == "sales" and {r.observation for r in ev.rows} == {"sales_refunded"}
    assert {r.order_id for r in ev.rows} == set(EXPECTED["S2"].causes[0].order_ids)
    assert all(r.related_record_ids and r.values["refund_cents"] > 0 for r in ev.rows)
    assert ev.amount_cents == EXPECTED["S2"].gap_cents  # every differing record is accounted for


async def test_sales_review_sees_plain_counted_orders_when_the_cause_is_not_in_sales(toolbox):
    ev = await toolbox.for_role("sales_analyst").call("sales_record_review", case_id=CASE_ID["S1"])
    assert {r.observation for r in ev.rows} == {"sales_counted"} and ev.row_count == 4


async def test_sales_review_flags_records_that_are_not_sales_orders(toolbox):
    ev = await toolbox.for_role("sales_analyst").call("sales_record_review", case_id=CASE_ID["S6"])
    assert [r.observation for r in ev.rows] == ["no_sales_record"] and ev.rows[0].record_id.startswith("LED-")


async def test_sales_review_of_a_case_without_gap_is_empty_and_never_supports_a_cause(toolbox):
    ev = await toolbox.for_role("sales_analyst").call("sales_record_review", case_id=CASE_ID["S5"])
    assert ev.row_count == 0
    shown = {r.observation for sid in ("S1", "S2", "S6")
             for r in (await toolbox.for_role("sales_analyst").call("sales_record_review", case_id=CASE_ID[sid])).rows}
    assert not shown & {o for obs in SUPPORTING_OBSERVATIONS.values() for o in obs}
