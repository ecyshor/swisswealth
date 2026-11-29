"""VIAC deposit confirmations as flows: import pipeline, monthly estimate and performance (synthetic data only)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import Account, MonthlyValue, Snapshot, Transaction
from app.services.monthly import rebuild_monthly
from app.services.performance import performance
from tests.conftest import add_account, add_person, add_snap
from tests.test_viac_axa import viac_deposit

D = Decimal
PF = "3.000.000.000.01"


@pytest.fixture()
def viac(session):
    p = add_person(session, "Max")
    acc = add_account(session, "VIAC Alpha", {p.id: "1"}, provider="viac", external_ref=PF, pillar="3a", liquid=False)
    session.commit()
    with TestClient(create_app()) as c:
        yield c, acc, p


def _post(c, name, data, **form):
    return c.post("/api/import", files=[("files", (name, data, "application/pdf"))], data=form).json()["results"][0]


def test_deposit_maps_to_existing_account_and_dedups(viac, session):
    c, acc, _ = viac
    data = viac_deposit(pf=PF, ref="11 22 33")
    r = _post(c, "d1.pdf", data)
    assert r["status"] == "imported" and r["stats"]["tx_new"] == 1
    assert _post(c, "d1.pdf", data)["status"] == "duplicate"
    # a different file for the same deposit
    r2 = _post(c, "d2.pdf", viac_deposit(pf=PF, ref="112233", layout="plain"))
    assert r2["status"] == "imported" and r2["stats"].get("tx_new", 0) == 0 and r2["stats"]["tx_duplicate"] == 1
    session.expire_all()
    (t,) = session.query(Transaction).all()
    assert (t.account_id, t.kind, t.amount, t.date) == (acc.id, "flow", D("7258"), date(2026, 11, 26))
    assert session.query(Snapshot).count() == 0 and session.query(MonthlyValue).count() == 0


def test_deposit_without_reference_dedups_by_date_and_amount(viac, session):
    c, _, _ = viac
    assert _post(c, "a.pdf", viac_deposit(pf=PF))["stats"]["tx_new"] == 1
    r = _post(c, "b.pdf", viac_deposit(pf=PF, layout="plain"))
    assert r["stats"].get("tx_new", 0) == 0
    assert session.query(Transaction).count() == 1


def test_deposit_for_unknown_portfolio_needs_review(viac, session):
    c, _, p = viac
    assert _post(c, "u.pdf", viac_deposit(pf="3.999.999.999.09"))["status"] == "needs_review"
    assert session.query(Account).count() == 1 and session.query(Transaction).count() == 0
    r = _post(c, "u2.pdf", viac_deposit(pf="3.999.999.999.09", day="01.12.2026"), person_id=str(p.id))
    assert r["status"] == "imported" and session.query(Account).count() == 2


def _viac_series(session, deposits, snaps, today):
    p = add_person(session, "Max")
    acc = add_account(session, "VIAC", {p.id: "1"}, provider="viac", external_ref=PF, pillar="3a", liquid=False)
    for d, v in snaps:
        add_snap(session, acc, d, v, source="upload")
    for i, (d, v) in enumerate(deposits):
        session.add(Transaction(account_id=acc.id, date=d, amount=D(v), currency="CHF", description="Deposit 3a",
                                kind="flow", dedup_key=f"k{i}"))
    session.commit()
    rebuild_monthly(session, [acc.id], today=today)
    mv = {m.month: m for m in session.query(MonthlyValue).filter_by(account_id=acc.id)}
    return acc, p, mv


def test_monthly_uses_flows_between_and_after_reportings(session):
    snaps = [(date(2025, 1, 1), "100000"), (date(2025, 7, 1), "113000")]
    acc, _, mv = _viac_series(session, [(date(2025, 3, 15), "7000"), (date(2025, 9, 10), "2000")], snaps, date(2025, 10, 15))
    assert mv[date(2025, 1, 1)].value_chf == D("100000") and mv[date(2025, 7, 1)].value_chf == D("113000")
    frac = D(119) / D(181)  # 1 Jan -> 30 Apr
    assert mv[date(2025, 4, 1)].value_chf == (D(107000) + D(6000) * frac).quantize(D("0.0001"))
    assert mv[date(2025, 2, 1)].value_chf < D(107000) and mv[date(2025, 2, 1)].value_chf > D(100000)  # before the deposit
    assert mv[date(2025, 6, 1)].value_chf > mv[date(2025, 4, 1)].value_chf
    assert mv[date(2025, 8, 1)].value_chf == D(113000) and "carried forward" in mv[date(2025, 8, 1)].source_note
    assert mv[date(2025, 9, 1)].value_chf == D(115000) and mv[date(2025, 10, 1)].value_chf == D(115000)
    assert mv[date(2025, 9, 1)].estimated and "deposits" in mv[date(2025, 9, 1)].source_note


def test_monthly_unchanged_without_flows(session):
    p = add_person(session, "Max")
    acc = add_account(session, "VIAC", {p.id: "1"}, provider="viac", pillar="3a")
    add_snap(session, acc, date(2025, 1, 1), "100000")
    add_snap(session, acc, date(2025, 7, 1), "113000")
    session.commit()
    rebuild_monthly(session, [acc.id], today=date(2025, 8, 1))
    mv = {m.month: m.value_chf for m in session.query(MonthlyValue)}
    assert mv[date(2025, 4, 1)] == (D(100000) + D(13000) * D(119) / D(181)).quantize(D("0.0001"))


def test_performance_for_viac_account(session):
    snaps = [(date(2024, 12, 31), "100000"), (date(2025, 6, 30), "113000")]
    acc, _, _ = _viac_series(session, [(date(2025, 3, 15), "7000")], snaps, date(2025, 6, 30))
    res = performance(session, None, date(2025, 1, 1), date(2025, 6, 30))
    p = res["accounts"][acc.id]
    assert p.net_flows == D(7000) and p.gain == D(6000) and res["total"].gain == D(6000)


def test_pages_with_viac_flows(session):
    snaps = [(date(2024, 12, 31), "100000"), (date(2025, 6, 30), "113000")]
    acc, p, _ = _viac_series(session, [(date(2025, 3, 15), "7000")], snaps, date.today())
    with TestClient(create_app()) as c:
        html = c.get(f"/accounts/{acc.id}").text
        assert "Performance" in html and "net_invested" in html and "Deposits" in html
        assert "Investments" in c.get("/").text and "VIAC" in c.get("/").text
        assert c.get("/api/summary").json()["investments"]["1y"]["net_deposits"] is not None


def test_deposits_sharing_the_portfolio_reference_are_distinct(viac, session):
    """The reference number is per portfolio (QR/BESR), so it must not dedup different deposits."""
    c, _, _ = viac
    assert _post(c, "a.pdf", viac_deposit(pf=PF, ref="11 22 33", day="01.12.2023"))["stats"]["tx_new"] == 1
    assert _post(c, "b.pdf", viac_deposit(pf=PF, ref="11 22 33", day="04.11.2024"))["stats"]["tx_new"] == 1
    assert session.query(Transaction).count() == 2


def test_migrate_rekeys_reference_keyed_viac_flows(viac, session):
    import hashlib

    from app import db

    c, acc, _ = viac
    _post(c, "a.pdf", viac_deposit(pf=PF, day="01.12.2023"))
    old = hashlib.sha1(f"{acc.id}|flow|viac-112233".encode()).hexdigest()
    session.query(Transaction).update({Transaction.dedup_key: old})
    session.commit()
    db.migrate(session.get_bind())
    session.expire_all()
    assert session.query(Transaction).one().dedup_key != old
    # the original file's deposit now dedups against the re-keyed row, a new deposit still imports
    assert _post(c, "a2.pdf", viac_deposit(pf=PF, day="01.12.2023", layout="plain"))["stats"].get("tx_new", 0) == 0
    assert _post(c, "b.pdf", viac_deposit(pf=PF, day="04.11.2024"))["stats"]["tx_new"] == 1
