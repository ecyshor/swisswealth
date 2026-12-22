""""Saved" per month: balance changes of bank accounts and debts plus net deposits into tracked investments.

Moving money from a bank account to IBKR/VIAC is saving, never spending; market gains never count.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Account, MonthlyValue, Transaction
from app.services.assetclass import asset_class
from app.services.monthly import add_months, month_end, month_start, months_between, owner_shares, to_chf_safe, tracks_flows
from app.services.networth import stale_days

ZERO = Decimal(0)
Q = Decimal("0.0001")
EXPLAIN_TOLERANCE = Decimal(1)  # CHF, per balance account and month
TRANSFER_WINDOW_DAYS = 5


def is_balance_account(a: Account) -> bool:
    """Bank accounts (class cash) and debts (pillar liability) — their balance change is saving."""
    return asset_class(a) == "cash" or a.pillar == "liability"


def flow_bucket(a: Account) -> str:
    """Bucket of a flow account: 'pension' or 'securities'."""
    return "pension" if asset_class(a) == "pension" else "securities"


@dataclass
class SavingsMonth:
    month: date
    cash: Decimal  # sum over balance accounts of value[m] - value[m-1] (share applied)
    securities: Decimal  # net flows into flow accounts of that bucket
    pension: Decimal
    complete: bool
    money_in: Decimal | None
    money_out: Decimal | None  # positive number

    @property
    def saved(self) -> Decimal:
        return self.cash + self.securities + self.pension


@dataclass
class SavingsYear:
    year: int
    months: list[SavingsMonth]  # all months of that year, incl. incomplete ones
    cash: Decimal = ZERO  # totals below use COMPLETE months only
    securities: Decimal = ZERO
    pension: Decimal = ZERO
    saved: Decimal = ZERO
    count: int = 0  # number of complete months
    average: Decimal | None = None  # saved / count
    money_in: Decimal | None = None  # None unless EVERY complete month has them (and count > 0)
    money_out: Decimal | None = None
    rate: Decimal | None = None  # saved / money_in * 100 if money_in > 0
    first: date | None = None  # first/last complete month
    last: date | None = None


def _is_carried_forward(row: MonthlyValue) -> bool:
    return bool(row.estimated) and row.source_note.startswith("carried forward")


def savings_months(session: Session, scope: int | None, today: date | None = None) -> list[SavingsMonth]:
    """Oldest first, gapless. [] when no balance account of class cash ever has a delta."""
    today = today or date.today()
    mult = owner_shares(session, scope)
    if not mult:
        return []
    accs = {a.id: a for a in session.execute(select(Account).where(Account.active.is_(True))).scalars()}
    ids = [i for i in mult if i in accs]
    balance = [i for i in ids if is_balance_account(accs[i])]
    flow = [i for i in ids if tracks_flows(accs[i]) and not is_balance_account(accs[i])]
    if not balance:
        return []

    mv_rows = list(
        session.execute(
            select(MonthlyValue).where(MonthlyValue.account_id.in_(balance)).order_by(MonthlyValue.month)
        ).scalars()
    )
    if not mv_rows:
        return []
    values: dict[int, dict[date, MonthlyValue]] = {i: {} for i in balance}
    for r in mv_rows:
        values[r.account_id][r.month] = r

    # first month: the first month in which a balance account of class cash has a delta (values in m and m-1)
    first: date | None = None
    for i in balance:
        if asset_class(accs[i]) != "cash":
            continue
        for m in sorted(values[i]):
            if add_months(m, -1) in values[i] and (first is None or m < first):
                first = m
                break
    if first is None:
        return []
    last = max(r.month for r in mv_rows)
    months = months_between(first, last)

    # net flows into flow accounts, per month and bucket (share applied)
    flows: dict[date, dict[str, Decimal]] = {}
    if flow:
        for t in session.execute(
            select(Transaction).where(Transaction.account_id.in_(flow), Transaction.kind == "flow")
            .order_by(Transaction.date, Transaction.id)
        ).scalars():
            bucket = flows.setdefault(month_start(t.date), {"securities": ZERO, "pension": ZERO})
            chf = to_chf_safe(session, Decimal(t.amount), t.currency, t.date)
            bucket[flow_bucket(accs[t.account_id])] += chf * mult[t.account_id]

    # bookings (non-flow transactions) on balance accounts; baseline-month bookings are ignored
    baseline = {i: min(values[i]) for i in balance if values[i]}
    bookings: list[tuple[int, date, date, Decimal, Decimal, int]] = []  # (account, date, month, chf, shared, tx id)
    for t in session.execute(
        select(Transaction).where(Transaction.account_id.in_(balance), Transaction.kind != "flow")
        .order_by(Transaction.date, Transaction.id)
    ).scalars():
        i = t.account_id
        m = month_start(t.date)
        if i not in baseline or m <= baseline[i]:
            continue
        chf = to_chf_safe(session, Decimal(t.amount), t.currency, t.date)
        bookings.append((i, t.date, m, chf, chf * mult[i], t.id))

    # greedily match internal transfers: opposite equal unshared amounts on different balance accounts
    # within 5 days, each booking used at most once, closest date first
    by_amount: dict[Decimal, list[int]] = {}
    for k, b in enumerate(bookings):
        by_amount.setdefault(b[3], []).append(k)
    used: set[int] = set()
    for ai in sorted(range(len(bookings)), key=lambda k: (bookings[k][1], bookings[k][5])):
        if ai in used:
            continue
        a = bookings[ai]
        best: tuple[tuple[int, date, int], int] | None = None
        for bi in by_amount.get(-a[3], []):
            if bi == ai or bi in used:
                continue
            b = bookings[bi]
            if b[0] == a[0]:
                continue
            days = abs((b[1] - a[1]).days)
            if days > TRANSFER_WINDOW_DAYS:
                continue
            key = (days, b[1], b[5])
            if best is None or key < best[0]:
                best = (key, bi)
        if best is not None:
            used.add(ai)
            used.add(best[1])

    by_month: dict[date, list[tuple[int, tuple]]] = {}
    for k, b in enumerate(bookings):
        by_month.setdefault(b[2], []).append((k, b))

    dormant_cache: dict[int, bool] = {}

    def is_dormant(i: int) -> bool:
        """The account's last month that is not carried forward ended long enough ago; dormant accounts never block."""
        if i not in dormant_cache:
            real = [m for m, r in values[i].items() if not _is_carried_forward(r)]
            dormant_cache[i] = not real or (today - month_end(max(real))).days > stale_days(accs[i].pillar)
        return dormant_cache[i]

    out: list[SavingsMonth] = []
    for m in months:
        prev = add_months(m, -1)
        cash = ZERO
        deltas: dict[int, Decimal] = {}  # unshared deltas, for the bookings-explain check
        for i in balance:
            vi = values[i]
            if m in vi and prev in vi:
                d = Decimal(vi[m].value_chf) - Decimal(vi[prev].value_chf)
                deltas[i] = d
                cash += d * mult[i]
        fl = flows.get(m, {"securities": ZERO, "pension": ZERO})
        securities, pension = fl["securities"], fl["pension"]

        complete = m < month_start(today)
        if complete:
            for i in balance:
                r = values[i].get(m)
                if r is not None and _is_carried_forward(r) and not is_dormant(i):
                    complete = False
                    break

        money_in: Decimal | None = None
        money_out: Decimal | None = None
        month_bookings = by_month.get(m, [])
        # money in/out are only known when bookings fully explain the month (compared before the share)
        if all(
            abs(d - sum((b[3] for _, b in month_bookings if b[0] == i), ZERO)) <= EXPLAIN_TOLERANCE
            for i, d in deltas.items()
        ):
            gross_in = gross_out = leftover = ZERO
            for k, b in month_bookings:
                if k in used:  # internal transfer leg: removed, leftover keeps the identity exact
                    leftover += b[4]
                elif b[4] > 0:
                    gross_in += b[4]
                else:
                    gross_out -= b[4]
            if leftover > 0:
                gross_in += leftover
            else:
                gross_out -= leftover
            net_flows = securities + pension
            money_in = gross_in + min(net_flows, ZERO)
            money_out = gross_out - max(net_flows, ZERO)

        out.append(
            SavingsMonth(
                month=m,
                cash=cash.quantize(Q),
                securities=securities.quantize(Q),
                pension=pension.quantize(Q),
                complete=complete,
                money_in=None if money_in is None else money_in.quantize(Q),
                money_out=None if money_out is None else money_out.quantize(Q),
            )
        )
    return out


def savings_years(months: list[SavingsMonth]) -> list[SavingsYear]:
    """Oldest first; totals use complete months only."""
    by_year: dict[int, list[SavingsMonth]] = {}
    for m in months:
        by_year.setdefault(m.month.year, []).append(m)
    out: list[SavingsYear] = []
    for y in sorted(by_year):
        ms = by_year[y]
        comp = [m for m in ms if m.complete]
        cash = sum((m.cash for m in comp), ZERO).quantize(Q)
        securities = sum((m.securities for m in comp), ZERO).quantize(Q)
        pension = sum((m.pension for m in comp), ZERO).quantize(Q)
        saved = cash + securities + pension
        count = len(comp)
        money_in = money_out = None
        if count and all(m.money_in is not None for m in comp):
            money_in = sum((m.money_in for m in comp), ZERO).quantize(Q)  # type: ignore[arg-type]
            money_out = sum((m.money_out for m in comp), ZERO).quantize(Q)  # type: ignore[arg-type]
        out.append(
            SavingsYear(
                year=y,
                months=ms,
                cash=cash,
                securities=securities,
                pension=pension,
                saved=saved,
                count=count,
                average=(saved / count).quantize(Q) if count else None,
                money_in=money_in,
                money_out=money_out,
                rate=(saved / money_in * 100).quantize(Q) if money_in is not None and money_in > 0 else None,
                first=comp[0].month if comp else None,
                last=comp[-1].month if comp else None,
            )
        )
    return out


def untracked_accounts(session: Session, scope: int | None) -> list[Account]:
    """Active accounts in scope (free / 3a, class securities or pension) whose flows are not tracked.

    Transfers to these look like spending in the savings numbers.
    """
    mult = owner_shares(session, scope)
    accs = session.execute(select(Account).where(Account.active.is_(True)).order_by(Account.id)).scalars().all()
    return [
        a
        for a in accs
        if a.id in mult and a.pillar in ("free", "3a") and asset_class(a) in ("securities", "pension") and not tracks_flows(a)
    ]
