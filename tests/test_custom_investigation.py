"""Investigations the user defines: a month and two data sources, judged by the user.

Level: unit for the case brief, integration for the real MCP server over stdio, end-to-end through ``main()`` with
controlled model responses. No real model is used, so these tests do not show which agents a real Lead would choose.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
from pathlib import Path

import pytest
from conftest import FAKE_KEY
from scripted_agents import ScriptedAgents

from inquestswarm.evaluation.cli import main
from inquestswarm.llm import ModelGateway
from inquestswarm.mcp_tools import reconcile
from inquestswarm.mcp_tools.client import McpToolbox
from inquestswarm.synthetic.generate import generate

VERIFY_REQUEST = "original sales records"


@pytest.fixture(scope="module")
def db(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("custom") / "inquest.db"
    generate(path, path.with_suffix(".json"))
    return path


@pytest.fixture
def fake_gateway(fake_provider):
    made = []

    def make(agents=None):
        def factory(budget, model):
            provider = fake_provider(agents or ScriptedAgents())
            made.append((provider, budget))
            return ModelGateway(budget, model=model, api_key=FAKE_KEY, base_url="http://fake.test/v1",
                                http_client=provider.sync_client(), async_http_client=provider.async_client(),
                                sleep=lambda _s: None, backoff_s=0)
        return factory

    make.made = made
    return make


def run_cli(db, tmp_path, argv, factory, inputs=()):
    """``--expected`` points nowhere: a custom investigation must never read ground truth."""
    out, lines = io.StringIO(), iter(inputs)

    def answer(prompt=""):
        try:
            return next(lines)
        except StopIteration:
            raise EOFError from None

    code = main([*argv, "--db", str(db), "--log-dir", str(tmp_path / "logs"), "--expected", str(tmp_path / "absent.json")],
                gateway_factory=factory, input_fn=answer, out=out, env={})
    return code, out.getvalue()


def judgment_record(tmp_path: Path) -> dict:
    (path,) = (tmp_path / "logs").glob("*.judgment.json")
    return json.loads(path.read_text())


CUSTOM = ["--month", "2025-07", "--sources", "finance", "bi"]


# --- the case brief ------------------------------------------------------------------------------

def test_a_custom_case_is_built_from_the_published_figures_without_writing(db):
    conn = reconcile.open_readonly(db)
    try:
        custom = reconcile.load_case(conn, "CUS-202507-finance-bi")
        predefined = reconcile.load_case(conn, "INV-1004")
        assert (custom.period, custom.a, custom.b) == (predefined.period, predefined.a, predefined.b)
        assert VERIFY_REQUEST not in custom.question
        assert VERIFY_REQUEST in reconcile.load_case(conn, "CUS-202507-finance-bi-verify").question
        assert reconcile.bridge_evidence(conn, "CUS-202507-finance-bi").residual_cents == 0
    finally:
        conn.close()


@pytest.mark.parametrize("case_id", ["CUS-202512-finance-bi", "CUS-202507-bi-bi", "CUS-202507-crm-bi"])
def test_an_unsupported_custom_case_is_refused(db, case_id):
    conn = reconcile.open_readonly(db)
    try:
        with pytest.raises(reconcile.UnknownCase):
            reconcile.load_case(conn, case_id)
    finally:
        conn.close()


def test_the_real_mcp_server_serves_a_custom_case(db):
    async def read():
        async with McpToolbox.open(db, run_id="run-test") as toolbox:
            return await toolbox.for_role("finance_analyst").call("get_case", case_id="CUS-202502-sales-finance")

    before = db.read_bytes()
    evidence = asyncio.run(read())
    assert evidence.args == {"case_id": "CUS-202502-sales-finance"} and len(evidence.rows) == 2
    assert db.read_bytes() == before


# --- the CLI ---------------------------------------------------------------------------------------

def test_criteria_come_first_and_success_is_reported_only_after_the_users_judgment(db, tmp_path, fake_gateway):
    code, text = run_cli(db, tmp_path, CUSTOM, fake_gateway(), inputs=["y"])
    assert code == 0
    assert text.index("Success criteria") < text.index("run started")
    assert text.index("INVESTIGATION REPORT") < text.index("Judgment recorded") < text.index("TASK SUCCESS: PASSED")
    record = judgment_record(tmp_path)
    assert record["verdict"] == "passed" and record["judged_by"] == "user"
    assert record["case_id"] == "CUS-202507-finance-bi" and record["criteria"] and record["answer"]["outcome"]
    log = (tmp_path / "logs" / f"{record['run_id']}.log").read_text()
    assert "event=user_judgment" in log and "verdict=passed" in log


@pytest.mark.parametrize(("inputs", "verdict", "exit_code"), [(["n"], "failed", 1), ([], "not_judged", 3), ([""], "not_judged", 3)])
def test_without_an_explicit_yes_success_is_not_reported(db, tmp_path, fake_gateway, inputs, verdict, exit_code):
    code, text = run_cli(db, tmp_path, CUSTOM, fake_gateway(), inputs=inputs)
    assert code == exit_code and "TASK SUCCESS: PASSED" not in text
    assert judgment_record(tmp_path)["verdict"] == verdict


def test_a_run_cut_off_by_the_budget_is_not_offered_for_judgment(db, tmp_path, fake_gateway):
    code, text = run_cli(db, tmp_path, [*CUSTOM, "--budget", "3"], fake_gateway(), inputs=["y"])
    assert code == 3 and "TASK SUCCESS: NOT JUDGED" in text and "meet all the criteria" not in text


@pytest.mark.parametrize("argv", [
    ["--month", "2025-12", "--sources", "finance", "bi"],
    ["--month", "2025-07", "--sources", "bi", "bi"],
    ["--month", "2025-07", "--sources", "crm", "bi"],
    ["--month", "2025-07"],
    ["--sources", "finance", "bi"],
    ["--case", "INV-1001", *CUSTOM],
    ["--month", "2025-07", "--sources", "sales", "bi", "--verify-orders"],
    ["--case", "INV-1001", "--verify-orders"],
])
def test_unsupported_input_stops_before_any_model_call(db, tmp_path, fake_gateway, argv):
    code, _ = run_cli(db, tmp_path, argv, fake_gateway())
    assert code == 2 and not fake_gateway.made


def test_the_menu_defines_a_new_investigation_and_rejects_bad_entries(db, tmp_path, fake_gateway):
    inputs = ["new", "2025-12", "2025-07", "crm", "finance", "finance", "bi", "y", "y", "q"]
    code, text = run_cli(db, tmp_path, [], fake_gateway(), inputs=inputs)
    assert code == 0 and "TASK SUCCESS: PASSED" in text
    assert "not an available month" in text and "not a supported source" in text and "two different sources" in text
    assert len(fake_gateway.made) == 1
    assert judgment_record(tmp_path)["case_id"] == "CUS-202507-finance-bi-verify"


# --- the requested source verification is binding --------------------------------------------------

VERIFY = [*CUSTOM, "--verify-orders"]
FIVE = {"lead_investigator", "sales_analyst", "finance_analyst", "bi_analyst", "evidence_reviewer"}


def acted(text: str) -> set[str]:
    return set(re.findall(r"(\w+)\s+\d+ calls", text.split("Tokens by agent")[1]))


def differing_orders(db: Path) -> list[str]:
    conn = reconcile.open_readonly(db)
    try:
        return [r.order_id for r in reconcile.bridge_evidence(conn, "CUS-202507-finance-bi").rows if r.order_id]
    finally:
        conn.close()


def test_the_requested_verification_runs_even_when_the_lead_leaves_sales_out(db, tmp_path, fake_gateway):
    """Live run run-20261221-183247-3c1f: the Lead delegated to finance and BI only and the run reported success."""
    code, text = run_cli(db, tmp_path, VERIFY, fake_gateway(), inputs=["y"])
    assert code == 0 and acted(text) == FIVE and "chose tool sales_record_review" in text
    assert "the Lead left out the verification you asked for" in text
    section = text.split("Source verification (requested by you)")[1].split("Agents and concurrency")[0]
    assert "PERFORMED" in section and "NOT PERFORMED" not in section and re.search(r"T\d+\.1 v1", section)
    finding = re.search(r"(T\d+\.1) v1 sales_analyst", text).group(1)
    assert f"{finding} v1 -> accept" in text  # the reviewer saw it
    record = judgment_record(tmp_path)
    assert record["source_verification"]["performed"] is True and f"{finding} v1" in record["source_verification"]["finding_ids"]


def test_tracing_every_differing_order_is_also_a_verification(db, tmp_path, fake_gateway):
    """The requirement fixes what must be checked, not which tool the Sales Analyst chooses."""
    code, text = run_cli(db, tmp_path, VERIFY, fake_gateway(ScriptedAgents(sales_traces=differing_orders(db))), inputs=["y"])
    assert code == 0 and "chose tool trace_order" in text and "chose tool sales_record_review" not in text
    assert "NOT PERFORMED" not in text


@pytest.mark.parametrize(("agents", "extra"), [
    ({"sales_skips_check": True}, []),                      # no order record looked at
    ({"sales_traces": "first"}, []),                        # only one of the differing orders
    ({}, ["--fault", "sales_record_review"]),               # the tool is down and nothing replaces it
])
def test_a_skipped_verification_is_never_reported_as_success(db, tmp_path, fake_gateway, agents, extra):
    if agents.get("sales_traces") == "first":
        agents = {"sales_traces": differing_orders(db)[:1]}
    code, text = run_cli(db, tmp_path, [*VERIFY, *extra], fake_gateway(ScriptedAgents(**agents)), inputs=["y"])
    assert code == 1 and "NOT PERFORMED" in text and "status: FAILED" in text
    assert "TASK SUCCESS: FAILED" in text and "meet all the criteria" not in text
    record = judgment_record(tmp_path)
    assert record["verdict"] == "failed" and record["judged_by"] == "system"


def test_a_budget_cut_before_the_verification_is_reported_as_not_performed(db, tmp_path, fake_gateway):
    code, text = run_cli(db, tmp_path, [*VERIFY, "--budget", "3"], fake_gateway(), inputs=["y"])
    assert code == 3 and "NOT PERFORMED" in text and "status: BUDGET_EXHAUSTED" in text


def test_without_the_request_the_sales_analyst_is_not_forced_in(db, tmp_path, fake_gateway):
    _, text = run_cli(db, tmp_path, CUSTOM, fake_gateway(ScriptedAgents(no_referrals=True)), inputs=["y"])
    assert "sales_analyst" not in acted(text) and "Source verification" not in text


def test_the_project_name_is_in_the_banner_and_the_help(db, tmp_path, fake_gateway, capsys):
    _, text = run_cli(db, tmp_path, CUSTOM, fake_gateway(), inputs=["y"])
    assert text.lstrip().startswith("InquestSwarm")
    with pytest.raises(SystemExit):
        main(["--help"], env={})
    help_text = capsys.readouterr().out
    assert "InquestSwarm" in help_text and "inquestswarm.evaluation.compare" in help_text and "--month" in help_text
