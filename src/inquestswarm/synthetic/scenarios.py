"""Declarative definition of the six investigation scenarios.

Every planted record is written out explicitly (dates, cents), so the expected
answers do not depend on the random seed. Only the surrounding "ordinary" noise is
seeded. Money is integer cents everywhere; there is no floating point.

Gap sign convention: ``gap = reported(source_a) - reported(source_b)``. Each cause
carries a signed amount in the same direction, so
``sum(cause amounts) + unexplained == gap`` always holds.

Cause attribution rule (architecture section 6): the planted order sets of one
scenario are disjoint, so no record can be attributed to two causes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

# From this month on the BI metric definition also counts internal QA test orders.
BI_DEFINITION_V2_FROM = date(2025, 5, 1)

OUTCOME_EXPLAINED = "explained"
OUTCOME_NO_DISCREPANCY = "no_discrepancy"
OUTCOME_INSUFFICIENT = "insufficient_evidence"


@dataclass(frozen=True)
class OrderSpec:
    """One order and everything that downstream systems do with it."""

    order_date: date
    amount_cents: int
    ship_date: date | None = None
    customer_id: str = "CUS-000"
    status: str = "completed"  # completed | cancelled
    is_test: bool = False  # internal QA order: Sales and Finance exclude it
    refund_cents: int = 0
    refund_date: date | None = None
    refund_booking: str = "netted"  # netted: contra-revenue | expense: booked outside revenue
    duplicate_load: bool = False  # the BI ETL loaded this order twice
    tag: str | None = None  # "<scenario>:<cause>", generator bookkeeping, never written to the DB


@dataclass(frozen=True)
class ManualAdjustment:
    """A ledger journal entry that is not linked to any order."""

    entry_date: date
    amount_cents: int
    memo: str


@dataclass(frozen=True)
class CauseTruth:
    cause: str
    amount_cents: int  # signed, same direction as the gap


@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    case_id: str
    title: str
    period: str  # YYYY-MM, one scenario per month
    source_a: str  # sales | finance | bi
    source_b: str
    outcome: str
    orders: tuple[OrderSpec, ...] = ()
    adjustments: tuple[ManualAdjustment, ...] = ()
    causes: tuple[CauseTruth, ...] = ()
    unexplained_cents: int = 0

    @property
    def gap_cents(self) -> int:
        return sum(c.amount_cents for c in self.causes) + self.unexplained_cents

    def tag(self, cause: str) -> str:
        return f"{self.scenario_id}:{cause}"


def _orders(scenario_id: str, cause: str, rows: list[dict]) -> tuple[OrderSpec, ...]:
    return tuple(OrderSpec(tag=f"{scenario_id}:{cause}", **row) for row in rows)


# S1 - revenue recognition timing. Orders taken on the last days of January are
# shipped (and recognized by Finance) in February. Sales counts them in January.
_S1 = _orders("S1", "timing_cutoff", [
    dict(order_date=date(2025, 1, 28), ship_date=date(2025, 2, 1), amount_cents=58900, customer_id="CUS-011"),
    dict(order_date=date(2025, 1, 29), ship_date=date(2025, 2, 3), amount_cents=124950, customer_id="CUS-024"),
    dict(order_date=date(2025, 1, 30), ship_date=date(2025, 2, 3), amount_cents=45075, customer_id="CUS-007"),
    dict(order_date=date(2025, 1, 31), ship_date=date(2025, 2, 3), amount_cents=67725, customer_id="CUS-032"),
])

# S2 - refund treatment. Sales nets these refunds; Finance booked them as an expense
# instead of contra-revenue, so Finance revenue is higher.
_S2 = _orders("S2", "refund_netting", [
    dict(order_date=date(2025, 3, 4), ship_date=date(2025, 3, 5), amount_cents=89900, customer_id="CUS-015",
         refund_cents=89900, refund_date=date(2025, 3, 12), refund_booking="expense"),
    dict(order_date=date(2025, 3, 10), ship_date=date(2025, 3, 11), amount_cents=45075, customer_id="CUS-003",
         refund_cents=20000, refund_date=date(2025, 3, 18), refund_booking="expense"),
    dict(order_date=date(2025, 3, 14), ship_date=date(2025, 3, 15), amount_cents=129900, customer_id="CUS-028",
         refund_cents=129900, refund_date=date(2025, 3, 21), refund_booking="expense"),
])

# S3 - different revenue definitions. BI definition v2 counts internal QA test orders,
# Finance never books them.
_S3 = _orders("S3", "scope_filter", [
    dict(order_date=date(2025, 5, 6), ship_date=date(2025, 5, 6), amount_cents=19900, customer_id="CUS-901", is_test=True),
    dict(order_date=date(2025, 5, 9), ship_date=date(2025, 5, 9), amount_cents=35000, customer_id="CUS-901", is_test=True),
    dict(order_date=date(2025, 5, 13), ship_date=date(2025, 5, 13), amount_cents=12500, customer_id="CUS-902", is_test=True),
    dict(order_date=date(2025, 5, 20), ship_date=date(2025, 5, 20), amount_cents=49900, customer_id="CUS-902", is_test=True),
])

# S4 - two independent causes with opposite signs (Finance - BI):
#   timing: June orders shipped in July. Finance recognizes them in July, BI keys by order date (June).
#   duplicate load: an ETL retry loaded three July orders into BI twice.
_S4_TIMING = _orders("S4", "timing_cutoff", [
    dict(order_date=date(2025, 6, 27), ship_date=date(2025, 7, 1), amount_cents=75050, customer_id="CUS-019"),
    dict(order_date=date(2025, 6, 28), ship_date=date(2025, 7, 2), amount_cents=134900, customer_id="CUS-036"),
    dict(order_date=date(2025, 6, 30), ship_date=date(2025, 7, 3), amount_cents=22500, customer_id="CUS-008"),
])
_S4_DUP = _orders("S4", "duplicate_load", [
    dict(order_date=date(2025, 7, 15), ship_date=date(2025, 7, 16), amount_cents=48900, customer_id="CUS-021", duplicate_load=True),
    dict(order_date=date(2025, 7, 16), ship_date=date(2025, 7, 17), amount_cents=92500, customer_id="CUS-014", duplicate_load=True),
    dict(order_date=date(2025, 7, 17), ship_date=date(2025, 7, 18), amount_cents=31075, customer_id="CUS-030", duplicate_load=True),
])

SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        scenario_id="S1", case_id="INV-1001", title="Revenue recognition timing difference",
        period="2025-01", source_a="sales", source_b="finance", outcome=OUTCOME_EXPLAINED,
        orders=_S1,
        # Sales counts the orders in January, Finance in February: a - b is positive.
        causes=(CauseTruth("timing_cutoff", sum(o.amount_cents for o in _S1)),),
    ),
    Scenario(
        scenario_id="S2", case_id="INV-1002", title="Refund treatment difference",
        period="2025-03", source_a="sales", source_b="finance", outcome=OUTCOME_EXPLAINED,
        orders=_S2,
        # Sales is lower by the refunds that Finance did not net against revenue.
        causes=(CauseTruth("refund_netting", -sum(o.refund_cents for o in _S2)),),
    ),
    Scenario(
        scenario_id="S3", case_id="INV-1003", title="Different revenue definitions",
        period="2025-05", source_a="finance", source_b="bi", outcome=OUTCOME_EXPLAINED,
        orders=_S3,
        # BI includes the test orders, Finance does not: a - b is negative.
        causes=(CauseTruth("scope_filter", -sum(o.amount_cents for o in _S3)),),
    ),
    Scenario(
        scenario_id="S4", case_id="INV-1004", title="Two independent simultaneous causes",
        period="2025-07", source_a="finance", source_b="bi", outcome=OUTCOME_EXPLAINED,
        orders=_S4_TIMING + _S4_DUP,
        causes=(
            CauseTruth("timing_cutoff", sum(o.amount_cents for o in _S4_TIMING)),
            CauseTruth("duplicate_load", -sum(o.amount_cents for o in _S4_DUP)),
        ),
    ),
    Scenario(
        scenario_id="S5", case_id="INV-1005", title="No discrepancy",
        period="2025-09", source_a="sales", source_b="finance", outcome=OUTCOME_NO_DISCREPANCY,
    ),
    Scenario(
        scenario_id="S6", case_id="INV-1006", title="Insufficient evidence to explain a discrepancy",
        period="2025-11", source_a="finance", source_b="sales", outcome=OUTCOME_INSUFFICIENT,
        # A manual journal entry with no order link, no refund and no timing pattern behind it.
        adjustments=(ManualAdjustment(date(2025, 11, 26), 214075, "Manual journal JE-1107"),),
        unexplained_cents=214075,
    ),
)

# S1-S3 are the shared Finance Analyst + Evidence Reviewer comparison cases: each is visible
# in the ledger, and S3 forces a hand-off because its cause lies in the BI definition.
COMPARISON_SCENARIOS = ("S1", "S2", "S3")
