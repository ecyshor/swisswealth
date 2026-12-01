"""Month-end value series per account (cached in MonthlyValue)."""

from __future__ import annotations

import calendar
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models import Account, MonthlyValue, Snapshot, Transaction, to_chf
from app.services.assetclass import CLASSES, split

ZERO = Decimal(0)
Q = Decimal("0.0001")


FLOW_PROVIDERS = ("ibkr", "viac")


def tracks_flows(account: Account) -> bool:
    """Accounts whose deposits/withdrawals are imported (and shown separately from market gain)."""
    return account.provider in FLOW_PROVIDERS


def month_start(d: date) -> date:
    return d.replace(day=1)


def month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def add_months(d: date, n: int) -> date:
    idx = d.year * 12 + (d.month - 1) + n
    return date(idx // 12, idx % 12 + 1, 1)


def months_between(start: date, end: date) -> list[date]:
    out, cur = [], month_start(start)
    end = month_start(end)
    while cur <= end:
        out.append(cur)
        cur = add_months(cur, 1)
    return out


@dataclass
class _Point:
    month: date
    value: Decimal
    estimated: bool
    note: str
    cash: Decimal | None = None  # cash part (IBKR); None = unknown


def _tx_chf(session: Session, tx: Transaction) -> Decimal:
    try:
        return to_chf(session, tx.amount, tx.currency, tx.date)
    except ValueError:
        return Decimal(tx.amount)


def _compute(
    session: Session, account: Account, today: date
) -> list[_Point]:
    snaps = list(
        session.execute(
            select(Snapshot)
            .where(Snapshot.account_id == account.id, Snapshot.kind == "actual")
            .order_by(Snapshot.date)
        ).scalars()
    )
    txs = list(
        session.execute(
            select(Transaction)
            .where(Transaction.account_id == account.id, Transaction.kind != "flow")  # flows never drive the series
            .order_by(Transaction.date, Transaction.id)
        ).scalars()
    )
    if not snaps and not txs:
        return []
    flows: list[tuple[date, Decimal]] = []
    if snaps and not txs and tracks_flows(account):
        flows = [
            (t.date, to_chf_safe(session, Decimal(t.amount), t.currency, t.date))
            for t in session.execute(
                select(Transaction).where(Transaction.account_id == account.id, Transaction.kind == "flow")
                .order_by(Transaction.date, Transaction.id)
            ).scalars()
        ]

    def flow_sum(after: date, upto: date) -> Decimal:
        return sum((v for d, v in flows if after < d <= upto), ZERO)

    anchors: list[tuple[date, Decimal]] = [(s.date, Decimal(s.value_chf)) for s in snaps]
    if not anchors:
        # fall back to balances reported on transactions (last per day)
        by_day: dict[date, Decimal] = {}
        for t in txs:
            if t.balance_after is not None:
                by_day[t.date] = to_chf_safe(session, t.balance_after, t.currency, t.date)
        anchors = sorted(by_day.items())

    first = min([a[0] for a in anchors] + [t.date for t in txs])
    last_month = month_start(max(today, first))
    months = months_between(first, last_month)
    points: list[_Point] = []

    if txs:
        tx_chf = [(t.date, _tx_chf(session, t)) for t in txs]
        last_known = max([a[0] for a in anchors] + [t.date for t in txs])
        for m in months:
            t_end = month_end(m)
            if anchors:
                # nearest anchor by distance, prefer earlier on tie
                a_date, a_val = min(anchors, key=lambda a: (abs((a[0] - t_end).days), a[0]))
                if a_date <= t_end:
                    delta = sum((v for d, v in tx_chf if a_date < d <= t_end), ZERO)
                    val, note = a_val + delta, f"balance from transactions since anchor {a_date.isoformat()}"
                else:
                    delta = sum((v for d, v in tx_chf if t_end < d <= a_date), ZERO)
                    val, note = a_val - delta, f"balance from transactions back from anchor {a_date.isoformat()}"
                if m > last_known:  # month entirely after the last statement or booking: carried forward
                    points.append(_Point(m, val.quantize(Q), True, f"carried forward from {last_known.isoformat()}"))
                else:
                    points.append(_Point(m, val.quantize(Q), False, note))
            else:
                val = sum((v for d, v in tx_chf if d <= t_end), ZERO)
                points.append(_Point(m, val.quantize(Q), True, "running sum of transactions (no anchor)"))
        return points

    snap_dates = [(s.date, Decimal(s.value_chf)) for s in snaps]
    cash_by_date = {s.date: (None if s.cash_chf is None else Decimal(s.cash_chf)) for s in snaps}
    for m in months:
        t_end = month_end(m)
        in_month = [s for s in snap_dates if m <= s[0] <= t_end]
        before = [s for s in snap_dates if s[0] <= t_end]
        if in_month:
            d, v = in_month[-1]
            c = cash_by_date[d]
            points.append(_Point(m, v, False, f"snapshot {d.isoformat()}", None if c is None else c.quantize(Q)))
            continue
        if not before:
            continue  # before first snapshot: nothing
        prev = before[-1]
        after = [s for s in snap_dates if s[0] > t_end]
        if after:
            nxt = after[0]
            span = (nxt[0] - prev[0]).days
            frac = Decimal((t_end - prev[0]).days) / Decimal(span) if span else ZERO
            pc, nc = cash_by_date[prev[0]], cash_by_date[nxt[0]]
            if flows:  # deposits land in their month, only the market part is interpolated
                fl_total, fl_part = flow_sum(prev[0], nxt[0]), flow_sum(prev[0], t_end)
                val = prev[1] + fl_part + (nxt[1] - prev[1] - fl_total) * frac
                cash = None if pc is None or nc is None else pc + fl_part + (nc - pc - fl_total) * frac
                note = f"interpolated between {prev[0].isoformat()} and {nxt[0].isoformat()} plus deposits"
            else:
                val = prev[1] + (nxt[1] - prev[1]) * frac
                cash = None if pc is None or nc is None else pc + (nc - pc) * frac
                note = f"interpolated between {prev[0].isoformat()} and {nxt[0].isoformat()}"
        elif flows:
            val = prev[1] + flow_sum(prev[0], t_end)
            pc = cash_by_date[prev[0]]
            cash = None if pc is None else pc + flow_sum(prev[0], t_end)
            note = f"carried forward from {prev[0].isoformat()} + deposits"
        else:
            val = prev[1]
            cash = cash_by_date[prev[0]]
            note = f"carried forward from {prev[0].isoformat()}"
        points.append(_Point(m, val.quantize(Q), True, note, None if cash is None else cash.quantize(Q)))
    return points


def to_chf_safe(session: Session, amount: Decimal, ccy: str, on: date) -> Decimal:
    try:
        return to_chf(session, amount, ccy, on)
    except ValueError:
        return Decimal(amount)


def _rebuild_one(session: Session, acc: Account, today: date) -> None:
    session.execute(delete(MonthlyValue).where(MonthlyValue.account_id == acc.id))
    for p in _compute(session, acc, today):
        session.add(
            MonthlyValue(
                account_id=acc.id, month=p.month, value_chf=p.value, cash_chf=p.cash,
                estimated=p.estimated, source_note=p.note,
            )
        )


def rebuild_monthly(session: Session, account_ids: Iterable[int] | None = None, today: date | None = None) -> None:
    today = today or date.today()
    target_month = month_start(today)
    ids = None if account_ids is None else set(account_ids)
    q = select(Account)
    if ids is not None:
        q = q.where(Account.id.in_(ids))
    for acc in session.execute(q).scalars().all():
        _rebuild_one(session, acc, today)
    # Ensure all accounts cover the same latest month for series()/changes() to work correctly
    if ids is not None:
        # Find stale accounts (no rows or max month < target_month) not in ids with a single query
        stale_rows = session.execute(
            select(Account.id)
            .outerjoin(MonthlyValue, MonthlyValue.account_id == Account.id)
            .group_by(Account.id)
            .having(
                Account.id.notin_(ids),
                func.max(MonthlyValue.month).is_(None) | (func.max(MonthlyValue.month) < target_month),
            )
        ).scalars().all()
        for acc_id in stale_rows:
            acc = session.get(Account, acc_id)
            if acc is not None:
                _rebuild_one(session, acc, today)
    session.commit()


# ---------------------------------------------------------------- series


def owner_shares(session: Session, scope: int | None) -> dict[int, Decimal]:
    """account_id -> multiplier for the scope (household: 1 for every active account)."""
    accounts = session.execute(select(Account).where(Account.active.is_(True))).scalars().all()
    out: dict[int, Decimal] = {}
    for a in accounts:
        if scope is None:
            out[a.id] = Decimal(1)
        else:
            for o in a.owners:
                if o.person_id == scope:
                    out[a.id] = Decimal(o.share)
    return out


def series(session: Session, scope: int | None, start: date | None = None, end: date | None = None) -> list[dict]:
    """Rows (oldest first): {month, values:{account_id:(value, estimated, note)}, total, delta, delta_pct,
    classes:{cash, securities, pension} (assets only), liabilities}."""
    mult = owner_shares(session, scope)
    accs = {a.id: a for a in session.execute(select(Account).where(Account.active.is_(True))).scalars()}
    rows = session.execute(select(MonthlyValue).order_by(MonthlyValue.month)).scalars().all()
    by_month: dict[date, dict[int, tuple[Decimal, bool, str]]] = {}
    by_class: dict[date, dict[str, Decimal]] = {}
    liab: dict[date, Decimal] = {}
    for r in rows:
        if r.account_id not in mult:
            continue
        value = (Decimal(r.value_chf) * mult[r.account_id]).quantize(Q)
        cash = None if r.cash_chf is None else (Decimal(r.cash_chf) * mult[r.account_id]).quantize(Q)
        parts = split(accs[r.account_id], value, cash)
        if parts:
            cls = by_class.setdefault(r.month, {c: ZERO for c in CLASSES})
            for c, v in parts.items():
                cls[c] += v
        else:
            liab[r.month] = liab.get(r.month, ZERO) + value
        by_month.setdefault(r.month, {})[r.account_id] = (
            (Decimal(r.value_chf) * mult[r.account_id]).quantize(Q),
            bool(r.estimated),
            r.source_note,
        )
    if not by_month:
        return []
    months = months_between(min(by_month), max(by_month))
    out: list[dict] = []
    prev_total: Decimal | None = None
    for m in months:
        vals = by_month.get(m, {})
        total = sum((v[0] for v in vals.values()), ZERO)
        delta = None if prev_total is None else total - prev_total
        pct = None if prev_total in (None, ZERO) or delta is None else (delta / prev_total * 100)
        out.append({"month": m, "values": vals, "total": total, "delta": delta, "delta_pct": pct,
                    "classes": by_class.get(m, {c: ZERO for c in CLASSES}), "liabilities": liab.get(m, ZERO)})
        prev_total = total
    if start:
        out = [r for r in out if r["month"] >= month_start(start)]
    if end:
        out = [r for r in out if r["month"] <= month_start(end)]
    return out
