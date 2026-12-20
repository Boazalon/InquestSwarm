"""Offline tests of the synthetic dataset (unit + integration level, no model calls)."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from inquestswarm.synthetic.generate import DEFAULT_SEED, MATERIALITY_CENTS, generate
from inquestswarm.synthetic.scenarios import COMPARISON_SCENARIOS, SCENARIOS

REPO = Path(__file__).resolve().parent.parent
COMMITTED_EXPECTED = REPO / "eval" / "expected.json"

ALLOWED_TABLES = {"sales_orders", "sales_refunds", "ledger_entries", "etl_loads", "bi_fact_orders",
                  "reported_metrics", "investigation_cases"}
ID_PATTERNS = {
    "sales_orders": ("order_id", r"ORD-\d{6}-\d{4}"),
    "sales_refunds": ("refund_id", r"RFD-\d{6}-\d{4}"),
    "ledger_entries": ("entry_id", r"LED-\d{6}-\d{4}"),
    "bi_fact_orders": ("fact_id", r"FCT-\d{6}-\d{4}"),
    "etl_loads": ("load_id", r"LOAD-\d{6}(-RETRY)?"),
}


def build(tmp_path: Path, seed: int = DEFAULT_SEED, name: str = "a") -> tuple[sqlite3.Connection, dict]:
    expected = generate(tmp_path / f"{name}.db", tmp_path / f"{name}.json", seed)
    return sqlite3.connect(tmp_path / f"{name}.db"), expected


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory):
    conn, expected = build(tmp_path_factory.mktemp("dataset"))
    yield conn, expected
    conn.close()


def scalar(conn: sqlite3.Connection, sql: str, *params) -> int:
    return conn.execute(sql, params).fetchone()[0] or 0


# --- reproducibility ---------------------------------------------------------------------------

def test_same_seed_gives_identical_database_and_truth(tmp_path):
    a, exp_a = build(tmp_path, name="a")
    b, exp_b = build(tmp_path, name="b")
    assert list(a.iterdump()) == list(b.iterdump())
    assert exp_a == exp_b


def test_different_seed_changes_noise_but_gaps_still_reconcile(tmp_path):
    a, _ = build(tmp_path, seed=DEFAULT_SEED, name="a")
    b, exp_b = build(tmp_path, seed=7, name="b")
    assert list(a.iterdump()) != list(b.iterdump())
    for sc in SCENARIOS:  # the planted truth must hold for any noise realization
        assert published_gap(b, sc) == exp_b["scenarios"][sc.scenario_id]["gap_cents"]


def test_committed_expected_json_is_up_to_date(tmp_path):
    _, expected = build(tmp_path)
    assert json.loads(COMMITTED_EXPECTED.read_text()) == expected, \
        "eval/expected.json is stale: rerun python -m inquestswarm.synthetic.generate --force"


def test_refuses_to_overwrite_without_force(tmp_path):
    build(tmp_path)
    with pytest.raises(FileExistsError):
        generate(tmp_path / "a.db", tmp_path / "a.json")


# --- exact arithmetic and stable IDs -----------------------------------------------------------

def test_all_money_columns_hold_integers(built):
    conn, _ = built
    for table in ALLOWED_TABLES:
        for _, col, *_ in conn.execute(f"PRAGMA table_info({table})").fetchall():
            if col.endswith("_cents"):
                bad = scalar(conn, f"SELECT COUNT(*) FROM {table} WHERE typeof({col}) != 'integer'")
                assert bad == 0, f"{table}.{col} contains non-integer values"


def test_record_ids_are_unique_and_well_formed(built):
    conn, _ = built
    for table, (col, pattern) in ID_PATTERNS.items():
        ids = [r[0] for r in conn.execute(f"SELECT {col} FROM {table}")]
        assert ids and len(ids) == len(set(ids)), table
        assert all(re.fullmatch(pattern, i) for i in ids), table


def test_dataset_is_small(built):
    conn, _ = built
    assert scalar(conn, "SELECT COUNT(*) FROM sales_orders") < 400
    assert {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} == ALLOWED_TABLES


# --- the planted truth matches what the data really says ---------------------------------------

def published_gap(conn: sqlite3.Connection, sc) -> int:
    row = conn.execute(
        """SELECT a.value_cents - b.value_cents FROM investigation_cases c
           JOIN reported_metrics a ON a.metric_id = c.metric_a_id
           JOIN reported_metrics b ON b.metric_id = c.metric_b_id WHERE c.case_id = ?""",
        (sc.case_id,)).fetchone()
    return row[0]


def recomputed(conn: sqlite3.Connection, source: str, period: str) -> int:
    """Independent SQL implementation of each system's metric definition."""
    if source == "sales":
        gross = scalar(conn, "SELECT SUM(amount_cents) FROM sales_orders WHERE status='completed' AND is_test=0 "
                             "AND substr(order_date,1,7)=?", period)
        refunds = scalar(conn, "SELECT SUM(amount_cents) FROM sales_refunds WHERE substr(refund_date,1,7)=?", period)
        return gross - refunds
    if source == "finance":
        return scalar(conn, "SELECT SUM(amount_cents) FROM ledger_entries WHERE entry_type != 'refund_expense' "
                            "AND substr(recognition_date,1,7)=?", period)
    return scalar(conn, "SELECT SUM(net_amount_cents) FROM bi_fact_orders WHERE substr(order_date,1,7)=?", period)


def test_published_figures_match_independent_recomputation(built):
    conn, _ = built
    for source, period, value in conn.execute("SELECT source, period, value_cents FROM reported_metrics"):
        assert recomputed(conn, source, period) == value, (source, period)


@pytest.mark.parametrize("sc", SCENARIOS, ids=lambda s: s.scenario_id)
def test_expected_gap_equals_data_gap_and_decomposes_exactly(built, sc):
    conn, expected = built
    truth = expected["scenarios"][sc.scenario_id]
    assert published_gap(conn, sc) == truth["gap_cents"]
    assert sum(c["amount_cents"] for c in truth["causes"]) + truth["unexplained_cents"] == truth["gap_cents"]


def test_outcomes_follow_materiality(built):
    _, expected = built
    for truth in expected["scenarios"].values():
        material = abs(truth["gap_cents"]) > MATERIALITY_CENTS
        assert (truth["outcome"] == "no_discrepancy") == (not material)
        assert (truth["outcome"] == "insufficient_evidence") == (abs(truth["unexplained_cents"]) > MATERIALITY_CENTS)


def test_ordinary_months_reconcile_across_all_systems(built):
    conn, _ = built
    scenario_or_buffer = {"2025-01", "2025-02", "2025-03", "2025-05", "2025-06", "2025-07", "2025-11"}
    clean = [f"2025-{m:02d}" for m in range(1, 12)]
    clean = [p for p in clean if p not in scenario_or_buffer]
    assert clean == ["2025-04", "2025-08", "2025-09", "2025-10"]
    for period in clean:
        figures = {recomputed(conn, s, period) for s in ("sales", "finance", "bi")}
        assert len(figures) == 1, period


def test_planted_record_sets_are_disjoint_and_exist(built):
    conn, expected = built
    existing = {r[0] for r in conn.execute("SELECT order_id FROM sales_orders")}
    for truth in expected["scenarios"].values():
        all_ids = [i for c in truth["causes"] for i in c["order_ids"]]
        assert len(all_ids) == len(set(all_ids)), f"{truth['scenario_id']}: record attributed to two causes"
        assert set(all_ids) <= existing


def test_planted_records_have_the_documented_footprint(built):
    conn, expected = built
    cases = expected["scenarios"]
    marks = lambda ids: ",".join(f"'{i}'" for i in ids)  # noqa: E731 - IDs come from our own generator

    timing = cases["S1"]["causes"][0]["order_ids"]  # shipped in a later month than ordered
    assert scalar(conn, f"SELECT COUNT(*) FROM sales_orders WHERE order_id IN ({marks(timing)}) "
                        "AND substr(ship_date,1,7) > substr(order_date,1,7)") == len(timing)

    refund = cases["S2"]["causes"][0]["order_ids"]  # refunded, but booked outside revenue
    assert scalar(conn, f"SELECT COUNT(*) FROM ledger_entries WHERE order_id IN ({marks(refund)}) "
                        "AND entry_type = 'refund_expense'") == len(refund)

    tests = cases["S3"]["causes"][0]["order_ids"]  # in BI, absent from the ledger
    assert scalar(conn, f"SELECT COUNT(*) FROM bi_fact_orders WHERE order_id IN ({marks(tests)})") == len(tests)
    assert scalar(conn, f"SELECT COUNT(*) FROM ledger_entries WHERE order_id IN ({marks(tests)})") == 0

    dup = [c for c in cases["S4"]["causes"] if c["cause"] == "duplicate_load"][0]["order_ids"]
    assert scalar(conn, f"SELECT COUNT(*) FROM (SELECT order_id FROM bi_fact_orders WHERE order_id IN ({marks(dup)}) "
                        "GROUP BY order_id HAVING COUNT(DISTINCT load_id) = 2)") == len(dup)

    # S6: the manual journal entry has no order, so no order-level evidence can explain it.
    assert scalar(conn, "SELECT COUNT(*) FROM ledger_entries WHERE entry_type='manual_adjustment' "
                        "AND order_id IS NULL") == 1


def test_comparison_scenarios_are_finance_visible_cases():
    assert COMPARISON_SCENARIOS == ("S1", "S2", "S3")
    by_id = {s.scenario_id: s for s in SCENARIOS}
    assert all("finance" in (by_id[i].source_a, by_id[i].source_b) for i in COMPARISON_SCENARIOS)
    assert all(by_id[i].outcome == "explained" for i in COMPARISON_SCENARIOS)


# --- answers must not leak into anything an agent can read -------------------------------------

def test_database_contains_no_answer_information(built):
    conn, expected = built
    forbidden_columns = ("cause", "expected", "scenario", "planted", "truth", "tag")
    forbidden_text = ("timing", "cutoff", "netting", "duplicate", "scope_filter", "planted", "expected",
                      "scenario", "ground truth", "insufficient", "no_discrepancy")
    scenario_ids = set(expected["scenarios"])
    for table in ALLOWED_TABLES:
        for _, col, *_ in conn.execute(f"PRAGMA table_info({table})").fetchall():
            assert not any(word in col.lower() for word in forbidden_columns), f"{table}.{col}"
        for row in conn.execute(f"SELECT * FROM {table}"):
            for value in row:
                if isinstance(value, str):
                    assert not any(word in value.lower() for word in forbidden_text), (table, value)
                    assert value not in scenario_ids


def test_case_questions_are_neutral(built):
    conn, _ = built
    questions = [q for (q,) in conn.execute("SELECT question FROM investigation_cases")]
    assert len(questions) == 6
    for q in questions:
        assert "discrepancy" in q
        assert not re.search(r"\d", re.sub(r"\d{4}-\d{2}", "", q)), "case brief must not contain amounts"


def test_only_the_scorer_side_may_touch_expected_json():
    allowed = {"synthetic", "evaluation"}
    offenders = []
    for path in (REPO / "src" / "inquestswarm").rglob("*.py"):
        if path.relative_to(REPO / "src" / "inquestswarm").parts[0] in allowed:
            continue
        text = path.read_text()
        if "expected.json" in text or "inquestswarm.synthetic" in text or "inquestswarm.evaluation" in text:
            offenders.append(str(path.relative_to(REPO)))
    assert offenders == [], f"agent-side modules must not reach ground truth: {offenders}"
