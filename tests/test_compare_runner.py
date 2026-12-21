"""The comparison runner: six runs under frozen conditions, judged and saved.

Level: end-to-end offline (scripted model), so the saved results must say they are mocked.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from conftest import FAKE_KEY
from scripted_agents import ScriptedAgents

pytest.importorskip("crewai", reason="requires the 'comparison' dependency group")

from test_comparison_workflows import unwrapped  # noqa: E402

from inquestswarm.evaluation import compare  # noqa: E402
from inquestswarm.llm import CallBudget, ModelGateway  # noqa: E402
from inquestswarm.synthetic.generate import generate  # noqa: E402


@pytest.fixture
def world(tmp_path: Path) -> Path:
    generate(tmp_path / "db.sqlite", tmp_path / "expected.json")
    return tmp_path


def arguments(world: Path, *extra: str) -> list[str]:
    return ["--db", str(world / "db.sqlite"), "--expected", str(world / "expected.json"), "--out", str(world / "out"),
            "--log-dir", str(world / "logs"), "--model", "fake/model", *extra]


def test_six_runs_are_judged_saved_and_labelled_mocked(world, fake_provider):
    budgets: list[CallBudget] = []

    def factory(budget: CallBudget, model: str) -> ModelGateway:
        budgets.append(budget)
        provider = fake_provider(unwrapped(ScriptedAgents(refer_for_review="evidence_review")))
        return ModelGateway(budget, model=model, api_key=FAKE_KEY, base_url="http://fake.test/v1",
                            http_client=provider.sync_client(), async_http_client=provider.async_client())

    out = io.StringIO()
    code = compare.main(arguments(world), gateway_factory=factory, out=out)

    assert code == 0, out.getvalue()
    saved = json.loads(next((world / "out").glob("*/results.json")).read_text())
    assert saved["label"] == "mocked"
    assert saved["conditions"]["budget_per_run"] == 12 and saved["conditions"]["model"] == "fake/model"
    assert [(r["scenario"], r["framework"]) for r in saved["runs"]] == [
        (s, f) for s in ("S1", "S2", "S3") for f in ("langgraph", "crewai")]
    assert all(r["task_success"] == "passed" and 0 < r["calls"] <= 12 and r["total_tokens"] > 0 and r["elapsed_s"] > 0
               for r in saved["runs"])
    assert len(budgets) == 6 and len({id(b) for b in budgets}) == 6 and all(b.limit == 12 for b in budgets)
    summary = next((world / "out").glob("*/summary.md")).read_text()
    assert "mocked" in summary and summary.count("| S1 |") == 2
    logs = sorted((world / "logs").glob("cmp-*.log"))
    assert len([p for p in logs if not p.name.endswith(".server.log")]) == 6 and len(logs) == 12
    assert FAKE_KEY not in "".join(p.read_text() for p in world.rglob("*") if p.suffix in {".json", ".md", ".log"})


def test_without_a_key_nothing_runs(world):
    out = io.StringIO()

    assert compare.main(arguments(world), out=out, env={}) == 2
    assert "OPENROUTER_API_KEY" in out.getvalue() and not (world / "out").exists()
