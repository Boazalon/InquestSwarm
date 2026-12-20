"""Unit tests of the deterministic reconciliation (no MCP, no subprocess)."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from inquestswarm.evaluation.scorer import SUPPORTING_OBSERVATIONS, load_expected
from inquestswarm.mcp_tools import reconcile
from inquestswarm.mcp_tools.reconcile import Case, Metric
from inquestswarm.synthetic.generate import generate

REPO = Path(__file__).resolve().parent.parent
OBS_TO_CAUSE = {o: c for c, obs in SUPPORTING_OBSERVATIONS.items() for o in obs}


def make_db(tmp_path: Path, seed: int, name: str) -> tuple[Path, dict]:
    db = tmp_path / f"{name}.db"
    generate(db, tmp_path / f"{name}.json", seed)
    return db, load_expected(tmp_path / f"{name}.json")


@pytest.mark.parametrize("seed", [2025, 7, 99])
def test_bridge_matches_the_planted_truth_for_any_noise(tmp_path, seed):
    db, expected = make_db(tmp_path, seed, f"s{seed}")
    conn = reconcile.open_readonly(db)
    for case in expected.values():
        bridge = reconcile.bridge_evidence(conn, case.case_id)
        by_cause = {}
        for row in bridge.rows:
            if row.observation in OBS_TO_CAUSE:
                by_cause[OBS_TO_CAUSE[row.observation]] = by_cause.get(OBS_TO_CAUSE[row.observation], 0) + row.amount_cents
        assert by_cause == {c.cause: c.amount_cents for c in case.causes}, case.scenario_id
        assert bridge.residual_cents == case.unexplained_cents and bridge.gap_cents == case.gap_cents
        found = {(r.observation, r.order_id) for r in bridge.rows if r.order_id}
        planted = {(o_obs, o) for c in case.causes for o in c.order_ids for o_obs in SUPPORTING_OBSERVATIONS[c.cause]}
        assert found == planted, case.scenario_id


def test_ordinary_months_have_no_differences_between_systems(tmp_path):
    db, _ = make_db(tmp_path, 2025, "a")
    conn = reconcile.open_readonly(db)

    def metric(source):
        return Metric("x", source, "m", 0, "")

    for period in ("2025-04", "2025-08", "2025-10"):
        for a, b in (("sales", "finance"), ("finance", "bi"), ("sales", "bi")):
            assert reconcile.diff(conn, Case("X", period, "", metric(a), metric(b))) == {}, (period, a, b)


def test_decomposition_is_exact_for_every_case(tmp_path):
    db, expected = make_db(tmp_path, 2025, "a")
    conn = reconcile.open_readonly(db)
    for case in expected.values():
        loaded = reconcile.load_case(conn, case.case_id)
        assert sum(reconcile.diff(conn, loaded).values()) == loaded.gap_cents == case.gap_cents


def test_each_record_is_attributed_once_even_when_two_rules_match(tmp_path):
    db, expected = make_db(tmp_path, 2025, "a")
    rw = tmp_path / "rw.db"
    shutil.copy(db, rw)
    victim = expected["S3"].causes[0].order_ids[0]  # a QA order: not in the ledger ...
    with sqlite3.connect(rw) as conn:  # ... and now also loaded twice into BI
        fact = conn.execute("SELECT order_date, net_amount_cents, is_test FROM bi_fact_orders WHERE order_id = ?",
                            (victim,)).fetchone()
        conn.execute("INSERT INTO etl_loads VALUES ('LOAD-202505-RETRY', '2025-06-02', 'sales_orders', 1, 'retried')")
        conn.execute("INSERT INTO bi_fact_orders VALUES ('FCT-202505-9999', ?, ?, ?, ?, 'LOAD-202505-RETRY')",
                     (victim, *fact))
    conn = reconcile.open_readonly(rw)
    case_id = expected["S3"].case_id
    for observation, tool in (("duplicate_rows", "bi"), ("not_in_ledger", "finance")):
        hit = reconcile.detect(conn, case_id, observation, tool="t", source=tool, tables=[], what="x")
        assert victim in {r.order_id for r in hit.rows}, observation  # both independent detectors see it
    bridge = reconcile.bridge_evidence(conn, case_id)
    assert [r.observation for r in bridge.rows if r.order_id == victim] == ["duplicate_rows"]  # attributed once
    assert sum(r.amount_cents for r in bridge.rows) == sum(reconcile.diff(conn, reconcile.load_case(conn, case_id)).values())


def test_unknown_case_and_order_raise(tmp_path):
    db, _ = make_db(tmp_path, 2025, "a")
    conn = reconcile.open_readonly(db)
    with pytest.raises(reconcile.UnknownCase):
        reconcile.load_case(conn, "INV-9999")
    with pytest.raises(reconcile.UnknownCase):
        reconcile.trace_evidence(conn, "ORD-209901-0001")


def test_evidence_row_cap_marks_truncation():
    from inquestswarm.mcp_tools.evidence import MAX_ROWS, EvidenceRow, make_evidence

    rows = [EvidenceRow(observation="x", record_id=f"ORD-202501-{i:04d}", amount_cents=1) for i in range(MAX_ROWS + 5)]
    ev = make_evidence(tool="t", source="s", tables=[], args={}, summary="", rows=rows)
    assert ev.truncated and len(ev.rows) == MAX_ROWS and ev.row_count == MAX_ROWS + 5 and ev.amount_cents == MAX_ROWS + 5
