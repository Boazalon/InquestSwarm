"""Build the synthetic organization (SQLite) and the ground-truth file.

Fictional company "Fjordline Outdoors": a sales system, a finance ledger and a BI
dashboard fed by an ETL job, covering January-November 2025.

    python -m inquestswarm.synthetic.generate --db data/inquest.db --expected eval/expected.json

Reproducibility: ``random.Random(seed)`` drives only the ordinary noise orders.
Planted scenario records are explicit (see scenarios.py). IDs are assigned after
sorting, so they are stable for a given seed. Money is integer cents.

The database never contains answer information: no cause names, no scenario ids,
no "planted" flags. ``expected.json`` is written next to it, never into it.
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import sqlite3
import sys
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from inquestswarm.synthetic.scenarios import (
    BI_DEFINITION_V2_FROM,
    OUTCOME_INSUFFICIENT,
    OUTCOME_NO_DISCREPANCY,
    SCENARIOS,
    OrderSpec,
    Scenario,
)

logger = logging.getLogger(__name__)

DEFAULT_SEED = 2025
MATERIALITY_CENTS = 5_000  # gaps up to $50.00 are "no material discrepancy"
TOLERANCE_CENTS = 0  # amounts come from exact integer arithmetic
MONTHS = [date(2025, m, 1) for m in range(1, 12)]

SCHEMA = """
CREATE TABLE sales_orders (
    order_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL, order_date TEXT NOT NULL, ship_date TEXT,
    status TEXT NOT NULL CHECK (status IN ('completed', 'cancelled')),
    is_test INTEGER NOT NULL CHECK (is_test IN (0, 1)), amount_cents INTEGER NOT NULL);
CREATE TABLE sales_refunds (
    refund_id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES sales_orders (order_id),
    refund_date TEXT NOT NULL, amount_cents INTEGER NOT NULL);
CREATE TABLE ledger_entries (
    entry_id TEXT PRIMARY KEY, order_id TEXT REFERENCES sales_orders (order_id),
    entry_type TEXT NOT NULL CHECK (entry_type IN ('revenue', 'refund', 'refund_expense', 'manual_adjustment')),
    account TEXT NOT NULL, recognition_date TEXT NOT NULL, amount_cents INTEGER NOT NULL, memo TEXT NOT NULL);
CREATE TABLE etl_loads (
    load_id TEXT PRIMARY KEY, loaded_at TEXT NOT NULL, source_table TEXT NOT NULL,
    row_count INTEGER NOT NULL, status TEXT NOT NULL);
CREATE TABLE bi_fact_orders (
    fact_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, order_date TEXT NOT NULL,
    net_amount_cents INTEGER NOT NULL, is_test INTEGER NOT NULL, load_id TEXT NOT NULL REFERENCES etl_loads (load_id));
CREATE TABLE reported_metrics (
    metric_id TEXT PRIMARY KEY, source TEXT NOT NULL, metric_name TEXT NOT NULL, period TEXT NOT NULL,
    value_cents INTEGER NOT NULL, definition TEXT NOT NULL);
CREATE TABLE investigation_cases (
    case_id TEXT PRIMARY KEY, period TEXT NOT NULL,
    metric_a_id TEXT NOT NULL REFERENCES reported_metrics (metric_id),
    metric_b_id TEXT NOT NULL REFERENCES reported_metrics (metric_id), question TEXT NOT NULL);
"""

ACCOUNTS = {
    "revenue": "REV-4000 Product revenue",
    "refund": "REV-4900 Sales returns",
    "refund_expense": "EXP-6100 Customer refund expense",
    "manual_adjustment": "GL-9000 Manual journal",
}
METRIC_NAMES = {"sales": "net_sales", "finance": "recognized_net_revenue", "bi": "net_revenue"}
SOURCE_LABEL = {"sales": "Sales system", "finance": "Finance ledger", "bi": "BI dashboard"}


def _ym(d: date) -> str:
    return d.strftime("%Y%m")


def _definition(source: str, month: date) -> str:
    if source == "sales":
        return ("Completed customer orders by order date, less refunds by refund date. "
                "Excludes cancelled and internal test orders.")
    if source == "finance":
        return ("Ledger revenue recognized on shipment, less refunds netted against revenue, "
                "plus manual journal adjustments, by recognition date.")
    if month < BI_DEFINITION_V2_FROM:
        return "Net order value by order date from the ETL fact table. Completed customer orders only."
    return ("Net order value by order date from the ETL fact table. Completed orders including "
            "internal QA test orders (definition v2, effective 2025-05-01).")


def _ordinary_orders(rng: random.Random, month: date) -> list[OrderSpec]:
    """Noise orders that reconcile perfectly across all three systems.

    Orders are placed on days 1-22 and ship within 3 days, refunds follow within 2,
    so nothing ordinary crosses a month boundary (28 days is the shortest month).
    """
    specs = []
    for _ in range(rng.randint(20, 28)):
        order_date = month.replace(day=rng.randint(1, 22))
        amount = rng.randrange(800, 12_001) * 5  # $40.00 - $600.00 in 5-cent steps
        customer = f"CUS-{rng.randint(1, 40):03d}"
        if rng.randrange(100) < 8:
            specs.append(OrderSpec(order_date, amount, customer_id=customer, status="cancelled"))
            continue
        ship = order_date + timedelta(days=rng.randint(0, 3))
        refund, refund_date = 0, None
        if rng.randrange(100) < 10:
            refund = amount if rng.randrange(2) else amount // 2
            refund_date = ship + timedelta(days=rng.randint(1, 2))
        specs.append(OrderSpec(order_date, amount, ship, customer, refund_cents=refund, refund_date=refund_date))
    return specs


@dataclass
class World:
    """All table rows plus the planted truth, before anything touches SQLite."""

    seed: int
    tables: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))
    tag_orders: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))


def build_world(seed: int = DEFAULT_SEED) -> World:
    rng = random.Random(seed)
    specs: list[OrderSpec] = []
    for month in MONTHS:
        specs += _ordinary_orders(rng, month)
    for scenario in SCENARIOS:
        specs += scenario.orders

    world = World(seed)
    t = world.tables

    # Orders: IDs are chronological per month; ties keep insertion order.
    counters: dict[str, int] = defaultdict(int)
    placed: list[tuple[str, OrderSpec]] = []
    for _, spec in sorted(enumerate(specs), key=lambda p: (p[1].order_date, p[0])):
        counters[_ym(spec.order_date)] += 1
        order_id = f"ORD-{_ym(spec.order_date)}-{counters[_ym(spec.order_date)]:04d}"
        placed.append((order_id, spec))
        if spec.tag:
            world.tag_orders[spec.tag].append(order_id)
        t["sales_orders"].append(dict(
            order_id=order_id, customer_id=spec.customer_id, order_date=spec.order_date.isoformat(),
            ship_date=spec.ship_date.isoformat() if spec.ship_date else None, status=spec.status,
            is_test=int(spec.is_test), amount_cents=spec.amount_cents))

    _add_refunds_and_ledger(world, placed)
    _add_bi(world, placed)
    _add_metrics_and_cases(world)
    return world


def _add_refunds_and_ledger(world: World, placed: list[tuple[str, OrderSpec]]) -> None:
    t = world.tables
    ledger: list[tuple[date, str, str, int, str]] = []  # (date, order_id, type, amount, memo)
    for order_id, spec in placed:
        if spec.status != "completed" or spec.is_test:
            continue  # cancelled and QA orders are never booked
        ledger.append((spec.ship_date, order_id, "revenue", spec.amount_cents, "Revenue recognized on shipment"))

    refunds = sorted(((s.refund_date, oid, s) for oid, s in placed if s.refund_cents), key=lambda r: (r[0], r[1]))
    counters: dict[str, int] = defaultdict(int)
    for refund_date, order_id, spec in refunds:
        counters[_ym(refund_date)] += 1
        t["sales_refunds"].append(dict(
            refund_id=f"RFD-{_ym(refund_date)}-{counters[_ym(refund_date)]:04d}", order_id=order_id,
            refund_date=refund_date.isoformat(), amount_cents=spec.refund_cents))
        if spec.refund_booking == "expense":
            ledger.append((refund_date, order_id, "refund_expense", -spec.refund_cents, "Customer refund issued"))
        else:
            ledger.append((refund_date, order_id, "refund", -spec.refund_cents, "Customer refund netted against revenue"))

    for scenario in SCENARIOS:
        for adj in scenario.adjustments:
            ledger.append((adj.entry_date, "", "manual_adjustment", adj.amount_cents, adj.memo))

    counters = defaultdict(int)
    for rec_date, order_id, entry_type, amount, memo in sorted(ledger, key=lambda e: (e[0], e[1], e[2])):
        counters[_ym(rec_date)] += 1
        t["ledger_entries"].append(dict(
            entry_id=f"LED-{_ym(rec_date)}-{counters[_ym(rec_date)]:04d}", order_id=order_id or None,
            entry_type=entry_type, account=ACCOUNTS[entry_type], recognition_date=rec_date.isoformat(),
            amount_cents=amount, memo=memo))


def _add_bi(world: World, placed: list[tuple[str, OrderSpec]]) -> None:
    """ETL: one monthly load of completed orders (QA orders only under definition v2).

    An order flagged ``duplicate_load`` is loaded a second time by a retry load.
    """
    t = world.tables
    per_month: dict[str, list[tuple[str, OrderSpec]]] = defaultdict(list)
    for order_id, spec in placed:
        if spec.status == "completed" and (not spec.is_test or spec.order_date >= BI_DEFINITION_V2_FROM):
            per_month[_ym(spec.order_date)].append((order_id, spec))

    for ym, rows in sorted(per_month.items()):
        month = date(int(ym[:4]), int(ym[4:]), 1)
        loaded_at = (month + timedelta(days=32)).replace(day=1).isoformat()
        retried = [(oid, s) for oid, s in rows if s.duplicate_load]
        loads = [(f"LOAD-{ym}", rows, "ok")]
        if retried:
            loads.append((f"LOAD-{ym}-RETRY", retried, "retried"))
        seq = 0
        for load_id, load_rows, status in loads:
            t["etl_loads"].append(dict(load_id=load_id, loaded_at=loaded_at, source_table="sales_orders",
                                       row_count=len(load_rows), status=status))
            for order_id, spec in load_rows:
                seq += 1
                t["bi_fact_orders"].append(dict(
                    fact_id=f"FCT-{ym}-{seq:04d}", order_id=order_id, order_date=spec.order_date.isoformat(),
                    net_amount_cents=spec.amount_cents - spec.refund_cents, is_test=int(spec.is_test), load_id=load_id))


def _add_metrics_and_cases(world: World) -> None:
    """Published monthly figures, computed in Python from the rows (tests recompute them in SQL)."""
    t = world.tables
    for month in MONTHS:
        p = month.strftime("%Y-%m")
        in_month = lambda d: d.startswith(p)  # noqa: E731 - ISO dates, prefix match
        sales = (sum(o["amount_cents"] for o in t["sales_orders"]
                     if o["status"] == "completed" and not o["is_test"] and in_month(o["order_date"]))
                 - sum(r["amount_cents"] for r in t["sales_refunds"] if in_month(r["refund_date"])))
        finance = sum(e["amount_cents"] for e in t["ledger_entries"]
                      if e["entry_type"] != "refund_expense" and in_month(e["recognition_date"]))
        bi = sum(f["net_amount_cents"] for f in t["bi_fact_orders"] if in_month(f["order_date"]))
        for source, value in (("sales", sales), ("finance", finance), ("bi", bi)):
            t["reported_metrics"].append(dict(
                metric_id=f"RM-{source.upper()}-{_ym(month)}", source=source, metric_name=METRIC_NAMES[source],
                period=p, value_cents=value, definition=_definition(source, month)))

    for sc in SCENARIOS:
        a, b = sc.source_a, sc.source_b
        t["investigation_cases"].append(dict(
            case_id=sc.case_id, period=sc.period,
            metric_a_id=f"RM-{a.upper()}-{sc.period.replace('-', '')}",
            metric_b_id=f"RM-{b.upper()}-{sc.period.replace('-', '')}",
            question=(f"Compare '{METRIC_NAMES[a]}' from the {SOURCE_LABEL[a]} with '{METRIC_NAMES[b]}' from the "
                      f"{SOURCE_LABEL[b]} for {sc.period}. Is there a material discrepancy? If so, explain it "
                      f"with evidence; if the data cannot explain it, say so.")))


def build_expected(world: World) -> dict[str, Any]:
    """Ground truth for the scorer, derived from the planted scenario definitions."""
    scenarios: dict[str, Any] = {}
    for sc in SCENARIOS:
        _check_outcome(sc)
        scenarios[sc.scenario_id] = dict(
            scenario_id=sc.scenario_id, case_id=sc.case_id, outcome=sc.outcome, gap_cents=sc.gap_cents,
            unexplained_cents=sc.unexplained_cents, tolerance_cents=TOLERANCE_CENTS,
            causes=[dict(cause=c.cause, amount_cents=c.amount_cents, order_ids=sorted(world.tag_orders[sc.tag(c.cause)]))
                    for c in sc.causes])
    return dict(version=1, seed=world.seed, currency="USD", materiality_cents=MATERIALITY_CENTS, scenarios=scenarios)


def _check_outcome(sc: Scenario) -> None:
    material = abs(sc.gap_cents) > MATERIALITY_CENTS
    if sc.outcome == OUTCOME_NO_DISCREPANCY:
        assert not material, f"{sc.scenario_id}: gap is material"
    else:
        assert material, f"{sc.scenario_id}: gap is not material"
    assert (sc.outcome == OUTCOME_INSUFFICIENT) == (abs(sc.unexplained_cents) > MATERIALITY_CENTS), sc.scenario_id


def write_database(world: World, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
        for table, rows in world.tables.items():
            if not rows:
                continue
            cols = list(rows[0])
            conn.executemany(
                f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})", rows)
        conn.commit()
    finally:
        conn.close()


def generate(db_path: Path, expected_path: Path, seed: int = DEFAULT_SEED, *, force: bool = False) -> dict[str, Any]:
    for target in (db_path, expected_path):
        if target.exists() and not force:
            raise FileExistsError(f"{target} exists; pass --force to overwrite")
    started = time.perf_counter()
    world = build_world(seed)
    expected = build_expected(world)
    if db_path.exists():
        db_path.unlink()
    write_database(world, db_path)
    expected_path.parent.mkdir(parents=True, exist_ok=True)
    expected_path.write_text(json.dumps(expected, indent=2) + "\n")
    logger.info("generated seed=%d rows=%s duration_s=%.2f", seed,
             {k: len(v) for k, v in world.tables.items()}, time.perf_counter() - started)
    return expected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, default=Path("data/inquest.db"))
    parser.add_argument("--expected", type=Path, default=Path("eval/expected.json"))
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--force", action="store_true", help="overwrite existing outputs")
    args = parser.parse_args(argv)
    run_id = uuid.uuid4().hex[:8]
    logging.basicConfig(level=logging.INFO, format=f"%(asctime)s %(levelname)s %(name)s run_id={run_id} %(message)s")
    try:
        generate(args.db, args.expected, args.seed, force=args.force)
    except FileExistsError as exc:
        logger.error("%s", exc)
        return 1
    print(f"run_id={run_id} db={args.db} expected={args.expected} seed={args.seed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
