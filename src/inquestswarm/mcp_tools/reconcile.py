"""Deterministic, read-only reconciliation of two reported figures down to individual records.

Method
------
1. Each reported figure is rebuilt from source rows as ``{key: counted_cents}``, where the key
   is an order ID, or a ledger entry ID for journal entries that are linked to no order.
2. ``diff[key] = counted_A[key] - counted_B[key]``. The non-zero entries sum to the gap, so the
   decomposition is exact and the per-record amounts are signed contributions to ``A - B``.
3. Every differing record is tested against generic observation rules (below). The rules look
   only at source rows and know nothing about scenarios or expected answers.

Observations (facts about records, not conclusions about causes):
    duplicate_rows     the BI fact table holds the order from more than one ETL load
    not_in_ledger      a completed order with no ledger revenue entry at all
    refund_not_netted  a refund in the sales system with no matching contra-revenue ledger entry
    recognition_shift  the ledger recognizes the order in a different month than it was placed
    unlinked_entry     a ledger entry with no order (e.g. a manual journal)
    sales_refunded / sales_excluded / sales_counted / no_sales_record
                       how the sales system itself treats a differing record (``sales_record_review``);
                       descriptive only, none of them can show a cause on its own
    unclassified       none of the above

Single attribution (architecture section 6): ``compute_bridge`` assigns each record to the first
matching observation in ``PRECEDENCE``, so a record is never counted twice. The individual
detectors are independent hypothesis tests and report every record matching their rule.
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from inquestswarm.mcp_tools.evidence import Evidence, EvidenceRow, make_evidence
from inquestswarm.policy import MATERIALITY_CENTS

PRECEDENCE = ("duplicate_rows", "not_in_ledger", "refund_not_netted", "recognition_shift")
RESIDUAL_OBSERVATIONS = ("unlinked_entry", "unclassified")


class UnknownCase(LookupError):
    pass


def open_readonly(path: str | Path) -> sqlite3.Connection:
    """Open the database so that no tool can modify it, even by mistake."""
    conn = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    conn.row_factory = sqlite3.Row
    return conn


@dataclass(frozen=True)
class Metric:
    metric_id: str
    source: str
    name: str
    value_cents: int
    definition: str


@dataclass(frozen=True)
class Case:
    case_id: str
    period: str
    question: str
    a: Metric
    b: Metric

    @property
    def gap_cents(self) -> int:
        return self.a.value_cents - self.b.value_cents


# --- user-defined cases ------------------------------------------------------------------------
# A custom case is not stored anywhere: its ID names the month and the two sources, and the brief is built from the
# published figures on every read, so the database stays read-only.

SOURCES = {"sales": "Sales system", "finance": "Finance ledger", "bi": "BI dashboard"}
CUSTOM_CASE = re.compile(r"^CUS-(\d{4})(\d{2})-([a-z]+)-([a-z]+?)(-verify)?$")
VERIFY_REQUEST = " The user also asks for the differing orders to be independently checked against the original sales records."


def custom_case_id(period: str, a: str, b: str, *, verify_orders: bool = False) -> str:
    return f"CUS-{period.replace('-', '')}-{a}-{b}" + ("-verify" if verify_orders else "")


def requires_source_verification(case_id: str) -> bool:
    """The user asked for the order records to be checked: binding for the workflow."""
    match = CUSTOM_CASE.match(case_id)
    return match is not None and match.group(5) is not None


def available_periods(conn: sqlite3.Connection) -> list[str]:
    """Months for which every supported source has published a figure."""
    return [r["period"] for r in conn.execute(
        "SELECT period FROM reported_metrics GROUP BY period HAVING COUNT(DISTINCT source) = ? ORDER BY period",
        (len(SOURCES),))]


def _custom_case(conn: sqlite3.Connection, case_id: str) -> Case | None:
    match = CUSTOM_CASE.match(case_id)
    if match is None:
        return None
    year, month, source_a, source_b, verify = match.groups()
    period = f"{year}-{month}"
    if source_a not in SOURCES or source_b not in SOURCES or source_a == source_b or period not in available_periods(conn):
        raise UnknownCase(f"unsupported custom case {case_id!r}: needs an available month and two different sources "
                          f"out of {sorted(SOURCES)}")

    def metric(source: str) -> Metric:
        m = conn.execute("SELECT * FROM reported_metrics WHERE source = ? AND period = ?", (source, period)).fetchone()
        return Metric(m["metric_id"], m["source"], m["metric_name"], m["value_cents"], m["definition"])

    a, b = metric(source_a), metric(source_b)
    question = (f"Compare '{a.name}' from the {SOURCES[source_a]} with '{b.name}' from the {SOURCES[source_b]} for {period}. "
                "Is there a material discrepancy? If so, explain it with evidence; if the data cannot explain it, say so.")
    return Case(case_id, period, question + (VERIFY_REQUEST if verify else ""), a, b)


def load_case(conn: sqlite3.Connection, case_id: str) -> Case:
    if (custom := _custom_case(conn, case_id)) is not None:
        return custom
    row = conn.execute("SELECT * FROM investigation_cases WHERE case_id = ?", (case_id,)).fetchone()
    if row is None:
        raise UnknownCase(f"unknown case_id {case_id!r}")

    def metric(metric_id: str) -> Metric:
        m = conn.execute("SELECT * FROM reported_metrics WHERE metric_id = ?", (metric_id,)).fetchone()
        return Metric(m["metric_id"], m["source"], m["metric_name"], m["value_cents"], m["definition"])

    return Case(row["case_id"], row["period"], row["question"], metric(row["metric_a_id"]), metric(row["metric_b_id"]))


# --- per-source counted amounts ----------------------------------------------------------------

def counted(conn: sqlite3.Connection, source: str, period: str) -> dict[str, int]:
    """Rebuild one system's monthly figure from its own rows, keyed by record."""
    out: dict[str, int] = defaultdict(int)
    if source == "sales":
        for r in conn.execute("SELECT order_id, amount_cents FROM sales_orders WHERE status='completed' "
                              "AND is_test=0 AND substr(order_date,1,7)=?", (period,)):
            out[r["order_id"]] += r["amount_cents"]
        for r in conn.execute("SELECT order_id, amount_cents FROM sales_refunds WHERE substr(refund_date,1,7)=?",
                              (period,)):
            out[r["order_id"]] -= r["amount_cents"]
    elif source == "finance":
        for r in conn.execute("SELECT COALESCE(order_id, entry_id) AS k, amount_cents FROM ledger_entries "
                              "WHERE entry_type != 'refund_expense' AND substr(recognition_date,1,7)=?", (period,)):
            out[r["k"]] += r["amount_cents"]
    elif source == "bi":
        for r in conn.execute("SELECT order_id, net_amount_cents FROM bi_fact_orders WHERE substr(order_date,1,7)=?",
                              (period,)):
            out[r["order_id"]] += r["net_amount_cents"]
    else:
        raise ValueError(f"unknown source {source!r}")
    return out


def diff(conn: sqlite3.Connection, case: Case) -> dict[str, int]:
    a, b = counted(conn, case.a.source, case.period), counted(conn, case.b.source, case.period)
    return {k: d for k in sorted(set(a) | set(b)) if (d := a.get(k, 0) - b.get(k, 0)) != 0}


# --- observation rules -------------------------------------------------------------------------

def _rows(conn: sqlite3.Connection, sql: str, *params: Any) -> list[sqlite3.Row]:
    return conn.execute(sql, params).fetchall()


def _duplicate_rows(conn: sqlite3.Connection, key: str) -> tuple[list[str], dict[str, Any]] | None:
    facts = _rows(conn, "SELECT fact_id, load_id FROM bi_fact_orders WHERE order_id = ? ORDER BY fact_id", key)
    if len({f["load_id"] for f in facts}) < 2:
        return None
    return [f["fact_id"] for f in facts], {"load_ids": sorted({f["load_id"] for f in facts}), "fact_rows": len(facts)}


def _not_in_ledger(conn: sqlite3.Connection, key: str) -> tuple[list[str], dict[str, Any]] | None:
    order = _rows(conn, "SELECT status, is_test, order_date FROM sales_orders WHERE order_id = ?", key)
    if not order or order[0]["status"] != "completed":
        return None
    if _rows(conn, "SELECT 1 FROM ledger_entries WHERE order_id = ? AND entry_type = 'revenue'", key):
        return None
    facts = _rows(conn, "SELECT fact_id FROM bi_fact_orders WHERE order_id = ? ORDER BY fact_id", key)
    return ([f["fact_id"] for f in facts],
            {"order_date": order[0]["order_date"], "is_test_order": bool(order[0]["is_test"]),
             "in_bi_fact_table": bool(facts)})


def _refund_not_netted(conn: sqlite3.Connection, key: str) -> tuple[list[str], dict[str, Any]] | None:
    related, booked = [], set()
    for refund in _rows(conn, "SELECT refund_id, amount_cents FROM sales_refunds WHERE order_id = ?", key):
        entries = _rows(conn, "SELECT entry_id, entry_type FROM ledger_entries WHERE order_id = ? "
                              "AND entry_type IN ('refund', 'refund_expense') AND amount_cents = ?",
                        key, -refund["amount_cents"])
        if any(e["entry_type"] == "refund" for e in entries):
            continue
        related += [refund["refund_id"]] + [e["entry_id"] for e in entries]
        booked.add(entries[0]["entry_type"] if entries else "no_ledger_entry")
    return (related, {"refund_booked_as": sorted(booked)}) if related else None


def _recognition_shift(conn: sqlite3.Connection, key: str) -> tuple[list[str], dict[str, Any]] | None:
    order = _rows(conn, "SELECT order_date FROM sales_orders WHERE order_id = ?", key)
    if not order:
        return None
    for e in _rows(conn, "SELECT entry_id, recognition_date FROM ledger_entries WHERE order_id = ? "
                         "AND entry_type = 'revenue'", key):
        if e["recognition_date"][:7] != order[0]["order_date"][:7]:
            return [e["entry_id"]], {"order_date": order[0]["order_date"], "recognition_date": e["recognition_date"]}
    return None


def _unlinked_entry(conn: sqlite3.Connection, key: str) -> tuple[list[str], dict[str, Any]] | None:
    rows = _rows(conn, "SELECT entry_type, account, recognition_date, memo FROM ledger_entries "
                       "WHERE entry_id = ? AND order_id IS NULL", key)
    if not rows:
        return None
    r = rows[0]
    return [], {"entry_type": r["entry_type"], "account": r["account"], "date": r["recognition_date"], "memo": r["memo"]}


RULES = {
    "duplicate_rows": _duplicate_rows,
    "not_in_ledger": _not_in_ledger,
    "refund_not_netted": _refund_not_netted,
    "recognition_shift": _recognition_shift,
    "unlinked_entry": _unlinked_entry,
}


def _row(observation: str, key: str, amount: int, related: list[str], values: dict[str, Any]) -> EvidenceRow:
    is_order = key.startswith("ORD-")
    return EvidenceRow(observation=observation, record_id=key, order_id=key if is_order else None,
                       related_record_ids=related, amount_cents=amount, values=values)


# --- tools' building blocks --------------------------------------------------------------------

def _scope(case: Case) -> dict[str, Any]:
    return {"case_id": case.case_id}


def case_evidence(conn: sqlite3.Connection, case_id: str) -> Evidence:
    case = load_case(conn, case_id)
    rows = [EvidenceRow(observation="reported_figure", record_id=m.metric_id, amount_cents=m.value_cents,
                        values={"source": m.source, "metric": m.name, "period": case.period,
                                "definition": m.definition}) for m in (case.a, case.b)]
    summary = (f"{case.question} Figure A ({case.a.source}) = {case.a.value_cents}, figure B ({case.b.source}) = "
               f"{case.b.value_cents} cents; gap A-B = {case.gap_cents} cents "
               f"({'material' if abs(case.gap_cents) > MATERIALITY_CENTS else 'not material'}; "
               f"materiality policy {MATERIALITY_CENTS} cents).")
    ev = make_evidence(tool="get_case", source="case", tables=["investigation_cases", "reported_metrics"],
                       args=_scope(case), summary=summary, rows=rows, gap_cents=case.gap_cents)
    return ev.model_copy(update={"amount_cents": case.gap_cents})  # the gap, not the sum of both figures


def detect(conn: sqlite3.Connection, case_id: str, observation: str, *, tool: str, source: str,
           tables: list[str], what: str) -> Evidence:
    """Every record whose difference between A and B matches one observation rule."""
    case = load_case(conn, case_id)
    rule = RULES[observation]
    rows = []
    for key, amount in diff(conn, case).items():
        if (hit := rule(conn, key)) is not None:
            rows.append(_row(observation, key, amount, hit[0], hit[1]))
    total = sum(r.amount_cents for r in rows)
    summary = (f"{len(rows)} record(s) {what}, contributing {total} cents to the gap A-B."
               if rows else f"No record {what} among the differences for {case.period}.")
    return make_evidence(tool=tool, source=source, tables=tables, args=_scope(case), summary=summary, rows=rows)


def bridge_evidence(conn: sqlite3.Connection, case_id: str) -> Evidence:
    case = load_case(conn, case_id)
    rows: list[EvidenceRow] = []
    for key, amount in diff(conn, case).items():
        for observation in (*PRECEDENCE, "unlinked_entry"):
            if (hit := RULES[observation](conn, key)) is not None:
                rows.append(_row(observation, key, amount, hit[0], hit[1]))
                break
        else:
            rows.append(_row("unclassified", key, amount, [], {}))
    attributed = sum(r.amount_cents for r in rows if r.observation in PRECEDENCE)
    residual = case.gap_cents - attributed
    by_obs: dict[str, list[int]] = defaultdict(list)
    for r in rows:
        by_obs[r.observation].append(r.amount_cents)
    parts = "; ".join(f"{o}: {len(v)} record(s), {sum(v)} cents" for o, v in sorted(by_obs.items())) or "none"
    summary = (f"Gap A-B = {case.gap_cents} cents ({'material' if abs(case.gap_cents) > MATERIALITY_CENTS else 'not material'}). "
               f"Differing records by observation: {parts}. Attributed {attributed} cents, unexplained residual "
               f"{residual} cents. Each record is attributed once, in precedence order {', '.join(PRECEDENCE)}.")
    return make_evidence(tool="compute_bridge", source="sales+finance+bi",
                         tables=["sales_orders", "sales_refunds", "ledger_entries", "bi_fact_orders"],
                         args=_scope(case), summary=summary, rows=rows, gap_cents=case.gap_cents,
                         residual_cents=residual)


def sales_review_evidence(conn: sqlite3.Connection, case_id: str) -> Evidence:
    """The sales system's own view of every record that differs between the two figures.

    Bounded: one row per differing record (capped by ``MAX_ROWS``), no free-form input. Each row says
    how sales treats the record: refunded, excluded (cancelled or internal test) or plainly counted;
    a differing record that is not a sales order at all is reported as ``no_sales_record``.
    """
    case = load_case(conn, case_id)
    rows: list[EvidenceRow] = []
    for key, amount in diff(conn, case).items():
        order = _rows(conn, "SELECT status, is_test, order_date FROM sales_orders WHERE order_id = ?", key)
        if not order:
            rows.append(_row("no_sales_record", key, amount, [], {}))
            continue
        refunds = _rows(conn, "SELECT refund_id, amount_cents, refund_date FROM sales_refunds WHERE order_id = ? "
                              "ORDER BY refund_id", key)
        base = {"order_date": order[0]["order_date"], "status": order[0]["status"],
                "is_test_order": bool(order[0]["is_test"])}
        if refunds:
            rows.append(_row("sales_refunded", key, amount, [r["refund_id"] for r in refunds],
                             {**base, "refund_cents": sum(r["amount_cents"] for r in refunds),
                              "refund_dates": [r["refund_date"] for r in refunds]}))
        elif order[0]["is_test"] or order[0]["status"] != "completed":
            rows.append(_row("sales_excluded", key, amount, [], base))
        else:
            rows.append(_row("sales_counted", key, amount, [], base))
    kinds = defaultdict(int)
    for r in rows:
        kinds[r.observation] += 1
    parts = ", ".join(f"{n} {o}" for o, n in sorted(kinds.items())) or "none"
    summary = (f"Sales view of the {len(rows)} record(s) that differ for {case.period}: {parts}. "
               "Descriptive: the sales system cannot show by itself why the other system differs.")
    return make_evidence(tool="sales_record_review", source="sales", tables=["sales_orders", "sales_refunds"],
                         args=_scope(case), summary=summary, rows=rows)


def trace_evidence(conn: sqlite3.Connection, order_id: str) -> Evidence:
    """All rows that every system holds for one order. Descriptive: no amounts attributed."""
    order = _rows(conn, "SELECT * FROM sales_orders WHERE order_id = ?", order_id)
    if not order:
        raise UnknownCase(f"unknown order_id {order_id!r}")
    rows = [EvidenceRow(observation="order_record", record_id=order_id, order_id=order_id,
                        values={"table": "sales_orders", **dict(order[0])})]
    for table, id_col in (("sales_refunds", "refund_id"), ("ledger_entries", "entry_id"), ("bi_fact_orders", "fact_id")):
        for r in _rows(conn, f"SELECT * FROM {table} WHERE order_id = ? ORDER BY {id_col}", order_id):
            rows.append(EvidenceRow(observation="order_record", record_id=r[id_col], order_id=order_id,
                                    values={"table": table, **dict(r)}))
    return make_evidence(tool="trace_order", source="sales+finance+bi",
                         tables=["sales_orders", "sales_refunds", "ledger_entries", "bi_fact_orders"],
                         args={"order_id": order_id}, summary=f"{len(rows)} record(s) hold data for {order_id}.",
                         rows=rows)
