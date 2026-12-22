# ruff: noqa: E501
from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import Transaction
from app.services.monthly import rebuild_monthly
from app.services.savings import SavingsYear, savings_months, savings_years, untracked_accounts
from app.web.routes import _default_year, _year_chart_data
from tests.conftest import add_account, add_person

D = Decimal
_counter = [0]


def add_tx(session, acc, d: date, amount: str, kind: str = "", desc: str = "t") -> None:
    _counter[0] += 1
    session.add(Transaction(account_id=acc.id, date=d, amount=D(amount), currency="CHF", description=desc,
                            kind=kind, dedup_key=f"sav{_counter[0]}"))


def by_month(months):
    return {m.month: m for m in months}


# ---------------------------------------------------------------- core scenarios


def test_bank_drop_plus_ibkr_deposit_is_saving(session):
    """Bank -4000 with a +5000 IBKR deposit -> saved 1000; money in/out keep the invariant."""
    a = add_person(session, "Alice")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    ibkr = add_account(session, "IBKR", {a.id: "1"}, provider="ibkr")
    add_tx(session, bank, date(2024, 1, 5), "10000", desc="salary")  # baseline month
    add_tx(session, bank, date(2024, 2, 3), "5000", desc="salary")
    add_tx(session, bank, date(2024, 2, 10), "-4000", desc="rent")
    add_tx(session, bank, date(2024, 2, 12), "-5000", desc="to IBKR")
    add_tx(session, ibkr, date(2024, 2, 12), "5000", kind="flow", desc="deposit")
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))

    months = savings_months(session, None, today=date(2024, 3, 15))
    assert [m.month for m in months] == [date(2024, 2, 1), date(2024, 3, 1)]  # gapless, Jan is the baseline
    feb, mar = months
    assert feb.cash == D("-4000") and feb.securities == D("5000") and feb.pension == D("0")
    assert feb.saved == D("1000")
    assert feb.complete is True
    assert feb.money_in == D("5000") and feb.money_out == D("4000")
    assert feb.money_in - feb.money_out == feb.saved  # invariant
    assert mar.complete is False  # current month
    assert mar.saved == D("0") and mar.money_in == D("0") and mar.money_out == D("0")

    [year] = savings_years(months)
    assert year.year == 2024 and year.count == 1  # only February is complete
    assert year.saved == D("1000") and year.cash == D("-4000") and year.securities == D("5000")
    assert year.average == D("1000") and year.money_in == D("5000") and year.money_out == D("4000")
    assert year.rate == D("20")  # 1000 / 5000 * 100
    assert year.first == year.last == date(2024, 2, 1)
    assert [m.month for m in year.months] == [date(2024, 2, 1), date(2024, 3, 1)]  # incomplete months kept


def test_market_gain_is_ignored(session):
    a = add_person(session, "Alice")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    ibkr = add_account(session, "IBKR", {a.id: "1"}, provider="ibkr")
    add_tx(session, bank, date(2024, 1, 5), "10000")
    add_tx(session, bank, date(2024, 2, 3), "100")
    from tests.conftest import add_snap

    add_snap(session, ibkr, date(2024, 1, 31), "10000")
    add_snap(session, ibkr, date(2024, 2, 29), "11000")  # +1000 market gain, no deposit
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))

    [feb] = [m for m in savings_months(session, None, today=date(2024, 3, 15)) if m.month == date(2024, 2, 1)]
    assert feb.cash == D("100") and feb.securities == D("0") and feb.pension == D("0")
    assert feb.saved == D("100")  # the +1000 market gain is not counted


def test_withdrawal_from_ibkr_back_to_bank_nets_to_zero(session):
    a = add_person(session, "Alice")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    ibkr = add_account(session, "IBKR", {a.id: "1"}, provider="ibkr")
    add_tx(session, bank, date(2024, 1, 5), "10000")
    add_tx(session, bank, date(2024, 2, 20), "5000", desc="from IBKR")
    add_tx(session, ibkr, date(2024, 2, 22), "-5000", kind="flow", desc="withdrawal")
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))

    months = savings_months(session, None, today=date(2024, 3, 15))
    feb = by_month(months)[date(2024, 2, 1)]
    assert feb.cash == D("5000") and feb.securities == D("-5000") and feb.saved == D("0")
    assert feb.money_in == D("0") and feb.money_out == D("0")  # the withdrawal is not income
    assert feb.money_in - feb.money_out == feb.saved


def test_viac_deposit_goes_to_pension_bucket(session):
    a = add_person(session, "Alice")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    viac = add_account(session, "VIAC", {a.id: "1"}, provider="viac", pillar="3a", liquid=False)
    add_tx(session, bank, date(2024, 1, 5), "10000")
    add_tx(session, bank, date(2024, 2, 10), "-3000", desc="to VIAC")
    add_tx(session, viac, date(2024, 2, 12), "3000", kind="flow", desc="deposit")
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))

    feb = by_month(savings_months(session, None, today=date(2024, 3, 15)))[date(2024, 2, 1)]
    assert feb.pension == D("3000") and feb.securities == D("0") and feb.cash == D("-3000")
    assert feb.saved == D("0")
    assert feb.money_in == D("0") and feb.money_out == D("0")  # moved to pillar 3a, not spent


def test_new_account_opening_balance_is_excluded(session):
    a = add_person(session, "Alice")
    old = add_account(session, "Old", {a.id: "1"}, provider="postfinance")
    new = add_account(session, "New", {a.id: "1"}, provider="neon")
    add_tx(session, old, date(2024, 1, 5), "10000")
    add_tx(session, old, date(2024, 2, 3), "500")
    add_tx(session, old, date(2024, 3, 3), "100")
    add_tx(session, new, date(2024, 3, 10), "7000")  # opening balance in the baseline month
    session.commit()
    rebuild_monthly(session, today=date(2024, 4, 15))

    months = savings_months(session, None, today=date(2024, 4, 15))
    assert [m.month for m in months] == [date(2024, 2, 1), date(2024, 3, 1), date(2024, 4, 1)]
    assert [m.cash for m in months] == [D("500"), D("100"), D("0")]  # the 7000 opening balance is not saving
    assert [m.complete for m in months] == [True, True, False]
    mar = months[1]
    assert mar.money_in == D("100") and mar.money_out == D("0")  # baseline-month bookings ignored
    assert mar.money_in - mar.money_out == mar.saved


def test_carried_forward_and_current_month_are_incomplete(session):
    from tests.conftest import add_snap

    a = add_person(session, "Alice")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    add_snap(session, bank, date(2024, 1, 31), "1000")
    add_snap(session, bank, date(2024, 2, 29), "1300")
    session.commit()
    rebuild_monthly(session, today=date(2024, 5, 15))

    months = savings_months(session, None, today=date(2024, 5, 15))
    assert [m.month for m in months] == [date(2024, 2, 1), date(2024, 3, 1), date(2024, 4, 1), date(2024, 5, 1)]
    assert [m.complete for m in months] == [True, False, False, False]  # Mar+ carried forward, May not over
    assert months[0].cash == D("300")
    # snapshot-only account: no bookings, so money in/out are unknown
    assert months[0].money_in is None and months[0].money_out is None

    [year] = savings_years(months)
    assert year.count == 1 and year.saved == D("300") and year.cash == D("300")
    assert year.money_in is None and year.money_out is None and year.rate is None
    assert year.first == year.last == date(2024, 2, 1)
    assert len(year.months) == 4


def test_dormant_account_does_not_block(session):
    from tests.conftest import add_snap

    a = add_person(session, "Alice")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    add_snap(session, bank, date(2024, 1, 31), "1000")
    add_snap(session, bank, date(2024, 2, 29), "1300")
    session.commit()
    rebuild_monthly(session, today=date(2024, 9, 15))

    months = savings_months(session, None, today=date(2024, 9, 15))
    # last real month ended 2024-02-29, more than 100 days before today -> dormant, carried-forward months are complete
    assert [m.complete for m in months] == [True] * 7 + [False]  # Feb..Aug complete, Sep is the current month
    [year] = savings_years(months)
    assert year.count == 7 and year.saved == D("300")


def test_credit_card_liability_counts_as_balance(session):
    a = add_person(session, "Alice")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    card = add_account(session, "Card", {a.id: "1"}, pillar="liability")
    add_tx(session, bank, date(2024, 1, 5), "10000")
    add_tx(session, bank, date(2024, 2, 3), "100")
    add_tx(session, card, date(2024, 1, 15), "-800")
    add_tx(session, card, date(2024, 2, 10), "500", desc="payment")  # debt -800 -> -300
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))

    months = savings_months(session, None, today=date(2024, 3, 15))
    feb = by_month(months)[date(2024, 2, 1)]
    assert feb.cash == D("600")  # +100 bank, +500 debt paid down
    assert feb.saved == D("600")
    assert feb.money_in == D("600") and feb.money_out == D("0")
    assert feb.money_in - feb.money_out == feb.saved


def test_owner_share_50_50(session):
    a = add_person(session, "Alice")
    b = add_person(session, "Bob")
    bank = add_account(session, "Joint bank", {a.id: "0.5", b.id: "0.5"}, provider="postfinance")
    ibkr = add_account(session, "Joint IBKR", {a.id: "0.5", b.id: "0.5"}, provider="ibkr")
    add_tx(session, bank, date(2024, 1, 5), "10000")
    add_tx(session, bank, date(2024, 2, 2), "1000")
    add_tx(session, bank, date(2024, 2, 20), "-5000")
    add_tx(session, ibkr, date(2024, 2, 15), "5000", kind="flow")
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))

    hh = by_month(savings_months(session, None, today=date(2024, 3, 15)))[date(2024, 2, 1)]
    ta = by_month(savings_months(session, a.id, today=date(2024, 3, 15)))[date(2024, 2, 1)]
    tb = by_month(savings_months(session, b.id, today=date(2024, 3, 15)))[date(2024, 2, 1)]
    assert hh.saved == D("1000") and hh.cash == D("-4000") and hh.securities == D("5000")
    assert ta.saved == D("500") and ta.cash == D("-2000") and ta.securities == D("2500")
    assert tb.saved == ta.saved and ta.saved + tb.saved == hh.saved
    assert ta.money_in == D("500") and ta.money_out == D("0")  # share applied to bookings and flows
    assert ta.money_in - ta.money_out == ta.saved


def test_internal_transfer_is_not_in_or_out(session):
    a = add_person(session, "Alice")
    checking = add_account(session, "Checking", {a.id: "1"}, provider="postfinance")
    savings = add_account(session, "Savings", {a.id: "1"}, provider="neon")
    add_tx(session, checking, date(2024, 1, 5), "10000")
    add_tx(session, checking, date(2024, 2, 10), "-1000", desc="to savings")
    add_tx(session, savings, date(2024, 1, 5), "5000")
    add_tx(session, savings, date(2024, 2, 12), "1000", desc="from checking")
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))

    feb = by_month(savings_months(session, None, today=date(2024, 3, 15)))[date(2024, 2, 1)]
    assert feb.cash == D("0") and feb.saved == D("0")
    assert feb.money_in == D("0") and feb.money_out == D("0")  # both legs removed
    assert feb.money_in - feb.money_out == feb.saved


def test_internal_transfer_with_different_shares_keeps_invariant(session):
    a = add_person(session, "Alice")
    b = add_person(session, "Bob")
    sole = add_account(session, "Sole", {a.id: "1"}, provider="postfinance")
    joint = add_account(session, "Joint", {a.id: "0.5", b.id: "0.5"}, provider="neon")
    add_tx(session, sole, date(2024, 1, 5), "10000")
    add_tx(session, sole, date(2024, 2, 10), "-1000", desc="to joint")
    add_tx(session, joint, date(2024, 1, 5), "5000")
    add_tx(session, joint, date(2024, 2, 12), "1000", desc="from sole")
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))

    hh = savings_months(session, None, today=date(2024, 3, 15))[0]
    assert hh.saved == D("0") and hh.money_in == D("0") and hh.money_out == D("0")
    ta = savings_months(session, a.id, today=date(2024, 3, 15))[0]
    # legs matched on unshared amounts; the shared amounts (-1000 vs +500) do not cancel,
    # so the leftover -500 goes to money out and the identity stays exact
    assert ta.saved == D("-500")
    assert ta.money_in == D("0") and ta.money_out == D("500")
    assert ta.money_in - ta.money_out == ta.saved


def test_money_in_out_none_when_bookings_do_not_explain_delta(session):
    from tests.conftest import add_snap

    a = add_person(session, "Alice")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    add_snap(session, bank, date(2024, 1, 31), "1000")
    add_snap(session, bank, date(2024, 2, 29), "1500")  # +500 with no bookings at all
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))

    feb = by_month(savings_months(session, None, today=date(2024, 3, 15)))[date(2024, 2, 1)]
    assert feb.cash == D("500") and feb.saved == D("500")
    assert feb.money_in is None and feb.money_out is None
    [year] = savings_years(savings_months(session, None, today=date(2024, 3, 15)))
    assert year.money_in is None and year.rate is None


def test_money_invariant_across_scopes(session):
    """money_in - money_out == saved (within 1 CHF per balance account) for every complete month."""
    a = add_person(session, "Alice")
    b = add_person(session, "Bob")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    joint = add_account(session, "Joint", {a.id: "0.5", b.id: "0.5"}, provider="neon")
    card = add_account(session, "Card", {a.id: "1"}, pillar="liability")
    ibkr = add_account(session, "IBKR", {a.id: "1"}, provider="ibkr")
    add_tx(session, bank, date(2024, 1, 5), "10000")
    add_tx(session, joint, date(2024, 1, 5), "4000")
    add_tx(session, card, date(2024, 1, 15), "-200")
    add_tx(session, bank, date(2024, 2, 3), "6000", desc="salary")
    add_tx(session, bank, date(2024, 2, 8), "-2500", desc="rent")
    add_tx(session, bank, date(2024, 2, 9), "-3000", desc="to IBKR")
    add_tx(session, joint, date(2024, 2, 11), "-500", desc="to card")
    add_tx(session, card, date(2024, 2, 12), "500", desc="from joint")
    add_tx(session, card, date(2024, 2, 20), "-150", desc="purchase")
    add_tx(session, ibkr, date(2024, 2, 9), "3000", kind="flow")
    session.commit()
    rebuild_monthly(session, today=date(2024, 4, 15))

    for scope, n_balance in ((None, 3), (a.id, 3), (b.id, 1)):
        months = savings_months(session, scope, today=date(2024, 4, 15))
        assert months, scope
        for m in months:
            if m.money_in is None:
                continue
            assert abs(m.money_in - m.money_out - m.saved) <= n_balance, (scope, m)


def test_no_data_returns_empty(session):
    assert savings_months(session, None, today=date(2024, 3, 15)) == []
    a = add_person(session, "Alice")
    assert savings_months(session, a.id, today=date(2024, 3, 15)) == []
    # a cash account whose only month is the current one (baseline only) has no delta yet
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    add_tx(session, bank, date(2024, 3, 5), "10000")
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))
    assert savings_months(session, None, today=date(2024, 3, 15)) == []
    # a liability alone never starts the series (no balance account of class cash)
    card = add_account(session, "Card", {a.id: "1"}, pillar="liability")
    add_tx(session, card, date(2024, 1, 15), "-800")
    add_tx(session, card, date(2024, 2, 10), "500")
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))
    assert savings_months(session, None, today=date(2024, 3, 15)) == []


def test_untracked_accounts(session):
    a = add_person(session, "Alice")
    b = add_person(session, "Bob")
    add_account(session, "Mystery ETF", {a.id: "1"}, provider="other", asset_class="securities")
    add_account(session, "Bank", {a.id: "1"}, provider="postfinance")  # cash: not untracked
    add_account(session, "IBKR", {a.id: "1"}, provider="ibkr")  # tracks flows
    add_account(session, "VIAC", {a.id: "1"}, provider="viac", pillar="3a", liquid=False)  # tracks flows
    add_account(session, "AXA", {b.id: "1"}, provider="axa", pillar="2", liquid=False)  # pillar 2: not untracked
    session.commit()

    assert [x.name for x in untracked_accounts(session, None)] == ["Mystery ETF"]
    assert [x.name for x in untracked_accounts(session, a.id)] == ["Mystery ETF"]
    assert untracked_accounts(session, b.id) == []  # not in Bob's scope


# ---------------------------------------------------------------- pages


@pytest.fixture()
def client(session):
    with TestClient(create_app()) as c:
        yield c


def test_savings_page_empty(client, session):
    r = client.get("/savings")
    assert r.status_code == 200
    assert "Import at least two months of bank statements" in r.text
    assert 'href="/import"' in r.text
    assert client.get("/").status_code == 200
    assert "Import at least two months of bank statements" in client.get("/").text


def test_savings_page_household_and_person(client, session):
    from app.services.monthly import add_months, month_start

    a = add_person(session, "Alice")
    b = add_person(session, "Bob")
    today = date.today()
    cur = month_start(today)
    prev = add_months(cur, -1)
    base = add_months(cur, -2)
    bank = add_account(session, "Bank", {a.id: "0.5", b.id: "0.5"}, provider="postfinance")
    ibkr = add_account(session, "IBKR", {a.id: "0.5", b.id: "0.5"}, provider="ibkr")
    add_tx(session, bank, base + timedelta(days=4), "10000")
    add_tx(session, bank, prev + timedelta(days=2), "5000")
    add_tx(session, bank, prev + timedelta(days=9), "-4000")
    add_tx(session, bank, prev + timedelta(days=11), "-5000", desc="to IBKR")
    add_tx(session, ibkr, prev + timedelta(days=11), "5000", kind="flow")
    session.commit()
    rebuild_monthly(session, today=today)

    months = savings_months(session, None, today=today)
    years = savings_years(months)
    default_year = _default_year(years)
    complete_year = next(y for y in reversed(years) if y.count > 0)

    r = client.get("/savings")
    assert r.status_code == 200
    assert "Savings" in r.text and f"Saved each month in {default_year}" in r.text
    assert "Kept in bank" in r.text and "Invested" in r.text and "Pension" in r.text
    assert "http://" not in r.text and "https://" not in r.text
    # selected year row, active segment and nav entry carry real classes/aria (not autoescaped away)
    assert re.search(r'<tr class="sel">\s*<td><a href="/savings\?year=' + str(default_year) + r'">', r.text)
    assert f'<a href="/savings?year={default_year}" class="active">{default_year}</a>' in r.text
    assert '<a href="/savings" class="active" aria-current="page">Savings</a>' in r.text
    # the current month is an incomplete row (muted + badge) on the current year's page
    h_cur = client.get("/savings", params={"year": str(date.today().year)}).text
    assert '<tr class="inc">' in h_cur and ">incomplete</span>" in h_cur
    # year param: valid, unknown and invalid all render (unknown/invalid fall back to the latest year)
    for q in (str(default_year), "1999", "abc", ""):
        assert client.get("/savings", params={"year": q}).status_code == 200
    assert f"Saved each month in {default_year}" in client.get("/savings", params={"year": "1999"}).text
    # per person
    for pid in (a.id, b.id):
        r = client.get("/savings", params={"p": pid})
        assert r.status_code == 200 and "Saved each month in" in r.text
    # the dashboard shows the savings headline and chart
    dash = client.get("/").text
    assert f"Saved in {complete_year.year}" in dash and "Saved each month" in dash and "Net worth" in dash
    assert client.get("/", params={"p": a.id}).status_code == 200


def test_nav_active_state(client, session):
    a = add_person(session, "Alice")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    add_tx(session, bank, date(2024, 1, 5), "1000")
    add_tx(session, bank, date(2024, 2, 5), "500")
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 15))

    assert '<a href="/savings" class="active" aria-current="page">Savings</a>' in client.get("/savings").text
    assert '<a href="/history" class="active" aria-current="page">History</a>' in client.get("/history").text
    # /accounts/<id> highlights the Accounts entry
    h = client.get(f"/accounts/{bank.id}").text
    assert '<a href="/accounts" class="active" aria-current="page">Accounts</a>' in h
    assert '<a href="/accounts" class="active" aria-current="page">Accounts</a>' in client.get("/accounts").text
    assert '<a href="/" class="active" aria-current="page">Dashboard</a>' in client.get("/").text


def test_year_without_complete_months_helpers(session):
    """Fixed today in January: the new year has only the current (incomplete) month."""
    a = add_person(session, "Alice")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    for m in range(7, 13):  # Jul..Dec 2024 bookings
        add_tx(session, bank, date(2024, m, 5), "1000")
    session.commit()
    rebuild_monthly(session, today=date(2025, 1, 15))

    months = savings_months(session, None, today=date(2025, 1, 15))
    years = savings_years(months)
    assert [(y.year, y.count) for y in years] == [(2024, 5), (2025, 0)]  # Jan 2025 is the current month
    assert _default_year(years) == 2024  # latest year WITH complete months
    assert _default_year([years[1]]) == 2025  # fall back to the last year when none has complete months
    assert _default_year([]) is None
    assert _year_chart_data(years) is None  # only one year with complete months -> no chart
    extra = SavingsYear(year=2026, months=[], count=3, saved=D("300"), cash=D("300"))
    chart = _year_chart_data(years + [extra])
    assert chart["labels"] == ["2024", "2026"]  # the zero-complete year is left out
    assert chart["complete"] == [True, True]  # partial years are never faded
    assert chart["saved"] == [float(years[0].saved), 300.0]


def test_savings_page_year_without_complete_months(client, session, monkeypatch):
    a = add_person(session, "Alice")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    for m in range(7, 13):
        add_tx(session, bank, date(2024, m, 5), "1000")
    session.commit()
    rebuild_monthly(session, today=date(2025, 1, 15))

    class FixedDate(date):
        @classmethod
        def today(cls):
            return date(2025, 1, 15)

    monkeypatch.setattr("app.web.routes.date", FixedDate)
    r = client.get("/savings")
    assert r.status_code == 200
    html = r.text
    # defaults to 2024 (latest year with complete months), not 2025
    assert "Saved each month in 2024" in html
    assert re.search(r'<tr class="sel">\s*<td><a href="/savings\?year=2024">2024</a>', html)
    assert '<a href="/savings?year=2024" class="active">2024</a>' in html
    # no year chart: only one year has complete months
    assert "c-sav-years-data" not in html
    # the 2025 row shows dashes for every number, not zeros
    row = re.search(r'<tr class="">\s*<td><a href="/savings\?year=2025">2025</a>(.*?)</tr>', html, re.S).group(1)
    cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
    assert cells and all(c == "–" for c in cells), cells
    # selecting 2025 shows its incomplete month row with the inc class
    h = client.get("/savings", params={"year": "2025"}).text
    assert "Saved each month in 2025" in h
    assert '<tr class="inc">' in h and ">incomplete</span>" in h
    assert re.search(r'<tr class="sel">\s*<td><a href="/savings\?year=2025">2025</a>', h)
