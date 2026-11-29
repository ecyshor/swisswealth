"""Net worth aggregation (household or per person)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Account, Snapshot
from app.services.assetclass import CLASSES, split
from app.services.monthly import add_months, month_start, series

ZERO = Decimal(0)


def stale_days(pillar: str) -> int:
    return 13 * 31 if pillar == "2" else 100


@dataclass
class AccountRow:
    account: Account
    value: Decimal
    date: date | None
    share: Decimal
    stale: bool


@dataclass
class Totals:
    total: Decimal = ZERO
    by_pillar: dict[str, Decimal] = field(default_factory=dict)
    by_provider: dict[str, Decimal] = field(default_factory=dict)
    by_class: dict[str, Decimal] = field(default_factory=lambda: {c: ZERO for c in CLASSES})  # assets only
    liquid: Decimal = ZERO
    locked: Decimal = ZERO
    liabilities: Decimal = ZERO  # sum of liability accounts (stored negative)
    assets: Decimal = ZERO  # total - liabilities, i.e. gross assets
    rows: list[AccountRow] = field(default_factory=list)


def latest_actual(session: Session, account_id: int) -> Snapshot | None:
    return session.execute(
        select(Snapshot)
        .where(Snapshot.account_id == account_id, Snapshot.kind == "actual")
        .order_by(Snapshot.date.desc())
        .limit(1)
    ).scalar_one_or_none()


def current_totals(session: Session, scope: int | None = None, today: date | None = None) -> Totals:
    today = today or date.today()
    t = Totals()
    by_pillar: dict[str, Decimal] = defaultdict(lambda: ZERO)
    by_provider: dict[str, Decimal] = defaultdict(lambda: ZERO)
    accounts = session.execute(select(Account).where(Account.active.is_(True)).order_by(Account.id)).scalars().all()
    for a in accounts:
        if scope is None:
            share = Decimal(1)
        else:
            share = sum((Decimal(o.share) for o in a.owners if o.person_id == scope), ZERO)
            if share == 0:
                continue
        snap = latest_actual(session, a.id)
        value = (Decimal(snap.value_chf) if snap else ZERO) * share
        stale = snap is None or (today - snap.date).days > stale_days(a.pillar)
        t.rows.append(AccountRow(a, value, snap.date if snap else None, share, stale))
        t.total += value
        cash = None if snap is None or snap.cash_chf is None else Decimal(snap.cash_chf) * share
        for c, v in split(a, value, cash).items():
            t.by_class[c] += v
        by_pillar[a.pillar] += value
        by_provider[a.provider] += value
        if a.pillar == "liability":
            t.liabilities += value
        else:
            t.assets += value
            if a.liquid:
                t.liquid += value
            else:
                t.locked += value
    t.by_pillar = dict(by_pillar)
    t.by_provider = dict(by_provider)
    return t


def deltas(by: dict[date, Decimal], cur_month: date) -> dict[str, dict | None]:
    """Delta of by[cur_month] vs 1M ago, start of year (Dec of last year) and 1Y ago."""
    cur = by[cur_month]

    def delta(ref: date) -> dict | None:
        ref = month_start(ref)
        if ref not in by:
            return None
        base = by[ref]
        d = cur - base
        return {"chf": d, "pct": (d / base * 100) if base else None, "ref": ref}

    return {
        "1m": delta(add_months(cur_month, -1)),
        "ytd": delta(date(cur_month.year - 1, 12, 1)),
        "1y": delta(add_months(cur_month, -12)),
    }


def changes(session: Session, scope: int | None = None, today: date | None = None) -> dict[str, dict | None]:
    """Delta vs 1M ago, start of year (Dec of last year) and 1Y ago, from MonthlyValue.

    The current value is the latest monthly total; reference months are relative to it.
    """
    rows = series(session, scope)
    if not rows:
        return {"1m": None, "ytd": None, "1y": None}
    return deltas({r["month"]: r["total"] for r in rows}, rows[-1]["month"])
