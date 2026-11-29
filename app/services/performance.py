"""Investment performance for accounts with tracked deposits/withdrawals (IBKR).

Value change = market gain + net flows. Gain percentage is a simple Modified Dietz return.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Account, MonthlyValue, Snapshot, Transaction
from app.services.monthly import add_months, month_end, month_start, owner_shares, to_chf_safe

ZERO = Decimal(0)
Q = Decimal("0.0001")
PERIODS = ("ytd", "1y", "all")


def tracks_flows(account: Account) -> bool:
    """Accounts whose deposits/withdrawals are imported (and shown separately from market gain)."""
    return account.provider == "ibkr"


@dataclass
class Perf:
    start_value: Decimal
    end_value: Decimal
    net_flows: Decimal
    gain: Decimal
    gain_pct: Decimal | None  # percent, e.g. Decimal("5.1")
    denominator: Decimal = ZERO  # start value + time-weighted flows (kept to aggregate percentages)

    @property
    def value_change(self) -> Decimal:
        return self.end_value - self.start_value


def tracked_accounts(session: Session, account_ids: Iterable[int] | None = None) -> list[Account]:
    q = select(Account).where(Account.active.is_(True)).order_by(Account.id)
    if account_ids is not None:
        q = q.where(Account.id.in_(list(account_ids)))
    return [a for a in session.execute(q).scalars() if tracks_flows(a)]


def flow_items(
    session: Session, account_ids: Iterable[int] | None, scope: int | None
) -> dict[int, list[tuple[date, Decimal]]]:
    """account_id -> [(date, CHF amount with the person's share applied)] ordered by date."""
    mult = owner_shares(session, scope)
    ids = [a.id for a in tracked_accounts(session, account_ids) if a.id in mult]
    out: dict[int, list[tuple[date, Decimal]]] = {i: [] for i in ids}
    if not ids:
        return out
    rows = session.execute(
        select(Transaction)
        .where(Transaction.account_id.in_(ids), Transaction.kind == "flow")
        .order_by(Transaction.date, Transaction.id)
    ).scalars()
    for t in rows:
        chf = to_chf_safe(session, Decimal(t.amount), t.currency, t.date)
        out[t.account_id].append((t.date, (chf * mult[t.account_id]).quantize(Q)))
    return out


def flows_by_month(session: Session, account_ids: Iterable[int] | None, scope: int | None) -> dict[date, Decimal]:
    """Net flows (CHF, share applied) per month (first of month)."""
    out: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for items in flow_items(session, account_ids, scope).values():
        for d, v in items:
            out[month_start(d)] += v
    return dict(out)


def _monthly(session: Session, account_id: int) -> dict[date, Decimal]:
    rows = session.execute(select(MonthlyValue).where(MonthlyValue.account_id == account_id)).scalars()
    return {r.month: Decimal(r.value_chf) for r in rows}


def _last_snapshot_date(session: Session, account_id: int) -> date | None:
    return session.execute(
        select(Snapshot.date)
        .where(Snapshot.account_id == account_id, Snapshot.kind == "actual")
        .order_by(Snapshot.date.desc())
        .limit(1)
    ).scalar_one_or_none()


def _account_perf(
    values: dict[date, Decimal], flows: list[tuple[date, Decimal]], start: date, end: date | None, last: date | None,
    mult: Decimal,
) -> Perf | None:
    if not values:
        return None
    end_month = month_start(end) if end else max(values)
    ends = [m for m in values if m <= end_month]
    if not ends:
        return None
    end_m = max(ends)
    prev = add_months(month_start(start), -1)
    if prev in values and prev < end_m:
        start_value, begin = values[prev], start
    else:
        # no month-end value before the period: begin at the first known month (flows before it are inside it)
        first = min(values)
        if first >= end_m:
            return None
        start_value, begin = values[first], month_end(first) + timedelta(days=1)
    end_value = values[end_m]
    stop = end or last or month_end(end_m)
    if stop < begin:
        stop = month_end(end_m)
    span = max((stop - begin).days, 1)
    net = ZERO
    weighted = ZERO
    for d, v in flows:
        if begin <= d <= stop:
            net += v
            weighted += v * Decimal(max((stop - d).days, 0)) / Decimal(span)
    start_value, end_value = start_value * mult, end_value * mult
    gain = end_value - start_value - net
    den = start_value + weighted
    pct = (gain / den * 100) if den > 0 else None
    return Perf(start_value, end_value, net, gain, pct, den)


def performance(
    session: Session, scope: int | None, start: date, end: date | None = None, account_ids: Iterable[int] | None = None
) -> dict:
    """{"accounts": {account_id: Perf}, "total": Perf | None} over the flow-tracking accounts in scope."""
    mult = owner_shares(session, scope)
    flows = flow_items(session, account_ids, scope)
    per: dict[int, Perf] = {}
    for aid, items in flows.items():
        # items already carry the share; monthly values get it via `mult`
        p = _account_perf(_monthly(session, aid), items, start, end, _last_snapshot_date(session, aid), mult[aid])
        if p is not None:
            per[aid] = p
    if not per:
        return {"accounts": per, "total": None}
    sv = sum((p.start_value for p in per.values()), ZERO)
    ev = sum((p.end_value for p in per.values()), ZERO)
    net = sum((p.net_flows for p in per.values()), ZERO)
    den = sum((p.denominator for p in per.values()), ZERO)
    gain = ev - sv - net
    return {"accounts": per, "total": Perf(sv, ev, net, gain, (gain / den * 100) if den > 0 else None, den)}


def period_start(period: str, today: date, first_month: date | None = None) -> date:
    if period == "ytd":
        return date(today.year, 1, 1)
    if period == "1y":
        return add_months(month_start(today), -11)
    return first_month or date(today.year, 1, 1)


def performance_periods(
    session: Session, scope: int | None, today: date | None = None, account_ids: Iterable[int] | None = None
) -> dict[str, dict]:
    """performance() for YTD, 1Y and since the first monthly value."""
    today = today or date.today()
    ids = [a.id for a in tracked_accounts(session, account_ids)]
    first: date | None = None
    if ids:
        first = session.execute(select(MonthlyValue.month).where(MonthlyValue.account_id.in_(ids))
                                .order_by(MonthlyValue.month).limit(1)).scalar_one_or_none()
    return {p: performance(session, scope, period_start(p, today, first), None, account_ids) for p in PERIODS}
