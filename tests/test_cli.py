"""The interactive CLI: progress, final report and task-success judgment.

Level: end-to-end through ``main()`` with the model replaced by controlled responses (gateway_factory); no real
request and no API key is used. Real-provider behaviour is not covered here.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest
from conftest import FAKE_KEY
from scripted_agents import ScriptedAgents

from inquestswarm.evaluation.cli import main
from inquestswarm.llm import ModelGateway
from inquestswarm.synthetic.generate import generate


@pytest.fixture(scope="module")
def db(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("cli") / "inquest.db"
    generate(path, path.with_suffix(".json"))
    return path


@pytest.fixture
def fake_gateway(fake_provider):
    """A gateway factory backed by the scripted agents; ``made`` keeps what each run used."""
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
    out, lines = io.StringIO(), iter(inputs)
    code = main([*argv, "--db", str(db), "--log-dir", str(tmp_path / "logs")], gateway_factory=factory,
                input_fn=lambda prompt="": next(lines), out=out, env={})
    return code, out.getvalue()


def test_a_case_run_shows_progress_report_and_a_passing_judgment(db, tmp_path, fake_gateway):
    code, text = run_cli(db, tmp_path, ["--case", "INV-1002"], fake_gateway())
    assert code == 0
    run_id = re.search(r"run-\d{8}-\d{6}-[0-9a-f]{4}", text).group(0)
    for expected in ("run started for INV-1002", "chose tool get_case(case_id=INV-1002)", "delegates T1 to",
                     "registry lookup 'refund_ledger_treatment'", "accepted T2.1", "INVESTIGATION REPORT", "refund_netting",
                     "CONCURRENTLY", "Delegation (discovery)", "TASK SUCCESS: PASSED"):
        assert expected in text, expected
    for check in ("outcome", "causes", "amounts", "evidence_refs", "no_unsupported_claims"):
        assert re.search(rf"\[x\] {check}\b", text), check
    assert re.search(r"Tokens: prompt \d+, completion \d+ \(reasoning \d+\), total \d+", text)
    assert re.search(r"Elapsed: \d+\.\d+s wall; model time \d+\.\d+s summed over calls", text)
    assert "Tokens by agent" in text and "lead_investigator" in text.split("Tokens by agent")[1]
    assert text.count(run_id) >= 2  # printed at the start and in the report
    assert text.index("TASK SUCCESS") > text.index("INVESTIGATION REPORT") > text.index("chose tool")


def test_the_run_id_ties_the_cli_output_to_the_log_file(db, tmp_path, fake_gateway):
    _, text = run_cli(db, tmp_path, ["--case", "INV-1005"], fake_gateway())
    run_id = re.search(r"run-\d{8}-\d{6}-[0-9a-f]{4}", text).group(0)
    log = (tmp_path / "logs" / f"{run_id}.log").read_text()
    assert f"run_id={run_id}" in log and "event=task_start" in log and "model call ok" in log
    assert all(f"run_id={run_id}" in line for line in log.splitlines() if "event=" in line)
    server_log = (tmp_path / "logs" / f"{run_id}.server.log").read_text()
    assert f"run_id={run_id}" in server_log and "tool=get_case" in server_log


def test_interactive_mode_lists_neutral_cases_and_loops_until_quit(db, tmp_path, fake_gateway):
    code, text = run_cli(db, tmp_path, [], fake_gateway(), inputs=["nonsense", "INV-1005", "q"])
    menu = text[: text.index("run started")]
    assert all(f"INV-100{i}" in menu for i in range(1, 7)) and "discrepancy" in menu
    assert not any(word in menu.lower() for word in ("timing_cutoff", "refund_netting", "duplicate_load", "expected", "scenario"))
    assert "not a known case" in text and "TASK SUCCESS: PASSED" in text and code == 0
    assert len(fake_gateway.made) == 1  # the invalid entry never started a run


def test_a_cut_off_run_is_reported_as_not_judged(db, tmp_path, fake_gateway):
    code, text = run_cli(db, tmp_path, ["--case", "INV-1001", "--budget", "4"], fake_gateway())
    assert code == 3 and "BUDGET EXHAUSTED" in text and "TASK SUCCESS: NOT JUDGED" in text
    provider, budget = fake_gateway.made[0]
    assert provider.count == budget.used == 4


def test_a_controlled_tool_failure_is_visible_and_judged_as_failed(db, tmp_path, fake_gateway):
    code, text = run_cli(db, tmp_path, ["--case", "INV-1001", "--fault", "ledger_recognition_shifts"], fake_gateway())
    assert code == 1 and "TOOL FAILED ledger_recognition_shifts" in text
    assert "Failures" in text and "TASK SUCCESS: FAILED" in text and "status: DEGRADED" in text


def test_the_controlled_flaw_is_labelled_in_progress_and_report(db, tmp_path, fake_gateway):
    code, text = run_cli(db, tmp_path, ["--case", "INV-1001", "--controlled-flaw"], fake_gateway(ScriptedAgents(dismiss_referrals=True)))
    assert code == 0 and "CONTROLLED FLAW injected" in text and "[CONTROLLED FLAW]" in text and "REVISE T2.1" in text


def test_missing_api_key_stops_before_anything_is_sent(db, tmp_path):
    out = io.StringIO()
    code = main(["--case", "INV-1001", "--db", str(db), "--log-dir", str(tmp_path)], out=out, env={})
    assert code == 2 and "OPENROUTER_API_KEY" in out.getvalue()


def test_bad_arguments_are_rejected_clearly(db, tmp_path, fake_gateway):
    code, text = run_cli(db, tmp_path, ["--case", "INV-9999"], fake_gateway())
    assert code == 2 and "INV-9999" in text and not fake_gateway.made
    out = io.StringIO()
    assert main(["--case", "INV-1001", "--db", str(tmp_path / "missing.db")], gateway_factory=fake_gateway(), out=out, env={}) == 2
    assert "synthetic.generate" in out.getvalue()


def test_the_named_console_entry_point_resolves_to_the_cli_main():
    import importlib
    import tomllib

    pyproject = tomllib.loads((Path(__file__).resolve().parent.parent / "pyproject.toml").read_text())
    target = pyproject["project"]["scripts"]["inquestswarm"]
    module, _, attribute = target.partition(":")
    assert getattr(importlib.import_module(module), attribute) is main
