from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app import crypto
from app.importers.generic_csv import GenericCsvImporter
from app.models import Account, FxRate, Import, MonthlyValue, Snapshot, Transaction, to_chf, validate_shares
from app.services import imports as svc
from app.services.monthly import rebuild_monthly, series
from app.services.networth import changes, current_totals
from tests.conftest import add_account, add_person, add_snap

D = Decimal


def test_crypto_roundtrip(session):
    tok = crypto.encrypt("secret-token")
    assert tok != "secret-token"
    assert crypto.decrypt(tok) == "secret-token"


def test_shares_validation():
    assert validate_shares([D("0.5"), D("0.5")])
    assert validate_shares([D("0.33335"), D("0.66665")])
    assert not validate_shares([D("0.5"), D("0.4")])
    assert not validate_shares([])
    assert not validate_shares([D("1.2"), D("-0.2")])


def test_ownership_sums_to_household(seeded, session):
    a, b = seeded["a"], seeded["b"]
    hh = current_totals(session, None, today=date(2024, 7, 1))
    ta = current_totals(session, a.id, today=date(2024, 7, 1))
    tb = current_totals(session, b.id, today=date(2024, 7, 1))
    assert hh.total == D("1500") + D("2200") + D("4400")
    assert ta.total + tb.total == hh.total
    assert ta.total == D("1500") + D("2200")
    assert hh.locked == D("2200") and hh.liquid == D("5900")
    assert hh.by_pillar["3a"] == D("2200")
    rows = series(session, None)
    ra, rb = series(session, a.id), series(session, b.id)
    assert all(h["total"] == x["total"] + y["total"] for h, x, y in zip(rows, ra, rb, strict=True))
    ch = changes(session, None)
    assert ch["1m"] is not None


def test_stale_flag(seeded, session):
    t = current_totals(session, None, today=date(2025, 6, 30))
    assert all(r.stale for r in t.rows)
    t = current_totals(session, None, today=date(2024, 7, 5))
    assert not any(r.stale for r in t.rows)


def test_fx_nearest_earlier(session):
    session.add_all([FxRate(date=date(2024, 1, 1), ccy="USD", rate_to_chf=D("0.90")),
                     FxRate(date=date(2024, 2, 1), ccy="USD", rate_to_chf=D("0.80"))])
    session.commit()
    assert to_chf(session, D(100), "USD", date(2024, 1, 15)) == D("90")
    assert to_chf(session, D(100), "USD", date(2024, 2, 1)) == D("80")
    assert to_chf(session, D(100), "CHF", date(2024, 2, 1)) == D(100)
    with pytest.raises(ValueError):
        to_chf(session, D(1), "EUR", date(2024, 1, 1))


def _csv(*rows: str) -> bytes:
    return ("date,account,value,currency\n" + "\n".join(rows) + "\n").encode()


def test_generic_csv_detect():
    imp = GenericCsvImporter()
    assert imp.detect("x.csv", _csv("2024-01-01,A,1,CHF"))
    assert not imp.detect("x.csv", b"foo,bar\n1,2\n")
    assert not imp.detect("x.pdf", _csv("2024-01-01,A,1,CHF"))


def test_import_pipeline(session):
    data = _csv("2024-01-31,Main,1000,CHF", "2024-02-29,Main,1100,CHF")
    pv = svc.stage_upload(session, "a.csv", data)
    assert not pv.duplicate and pv.import_row.status == "preview"
    ap = pv.accounts[0]
    assert (ap.snap_new, ap.snap_changed, ap.snap_unchanged) == (2, 0, 0)
    stats = svc.confirm(session, pv.import_row.id, {0: {"account_id": "new"}})
    assert stats["snap_new"] == 2 and stats["accounts_created"] == 1
    acc = session.query(Account).one()
    snaps = session.query(Snapshot).all()
    assert len(snaps) == 2 and all(s.source == "upload" for s in snaps)
    # re-confirm same import: no change
    assert svc.confirm(session, pv.import_row.id, {0: acc.id}) == {"already_confirmed": 1}
    # staging same bytes again is flagged duplicate
    assert svc.stage_upload(session, "a.csv", data).duplicate
    assert session.query(Snapshot).count() == 2
    assert session.query(MonthlyValue).count() >= 2


def test_confirm_idempotent_via_merge(session):
    data = _csv("2024-01-31,Main,1000,CHF")
    pv = svc.stage_upload(session, "a.csv", data)
    svc.confirm(session, pv.import_row.id, {0: "new"})
    acc = session.query(Account).one()
    res = svc.reparse(pv.import_row)
    stats = svc.merge_result(session, res, {0: acc.id}, pv.import_row)
    session.commit()
    assert stats.get("snap_unchanged") == 1 and "snap_new" not in stats
    assert session.query(Snapshot).count() == 1


def test_unrecognised_file_fails_gracefully(session):
    pv = svc.stage_upload(session, "x.bin", b"\x00\x01")
    assert pv.import_row.status == "failed"


def test_manual_never_overwritten_and_newer_wins(session):
    acc = add_account(session, "Main", {}, external_ref="Main")
    add_snap(session, acc, date(2024, 1, 31), "999", source="manual")
    session.commit()
    pv = svc.stage_upload(session, "a.csv", _csv("2024-01-31,Main,1000,CHF", "2024-02-29,Main,1100,CHF"))
    ap = pv.accounts[0]
    assert ap.suggested_id == acc.id and ap.snap_skipped == 1 and ap.snap_new == 1
    svc.confirm(session, pv.import_row.id, {0: acc.id})
    manual = session.query(Snapshot).filter_by(date=date(2024, 1, 31)).one()
    assert manual.value_chf == D("999") and manual.source == "manual"

    # newer document (newest date 2024-03-31) overwrites the Feb value from the first upload
    pv2 = svc.stage_upload(session, "b.csv", _csv("2024-02-29,Main,1200,CHF", "2024-03-31,Main,1300,CHF"))
    assert pv2.accounts[0].snap_changed == 1 and pv2.accounts[0].snap_new == 1
    svc.confirm(session, pv2.import_row.id, {0: acc.id})
    assert session.query(Snapshot).filter_by(date=date(2024, 2, 29)).one().value_chf == D("1200")

    # older document (newest 2024-02-29 < 2024-03-31 of import 2) must not overwrite
    pv3 = svc.stage_upload(session, "c.csv", _csv("2024-02-29,Main,1111,CHF"))
    assert pv3.accounts[0].snap_skipped == 1
    svc.confirm(session, pv3.import_row.id, {0: acc.id})
    assert session.query(Snapshot).filter_by(date=date(2024, 2, 29)).one().value_chf == D("1200")
    assert session.query(Import).filter_by(status="confirmed").count() == 3


def test_new_account_owner_shares_validated(session):
    p = add_person(session, "A")
    q = add_person(session, "B")
    session.commit()
    pv = svc.stage_upload(session, "a.csv", _csv("2024-01-31,Main,1000,CHF"))
    with pytest.raises(ValueError):
        svc.confirm(session, pv.import_row.id, {0: {"account_id": "new", "owners": {p.id: "0.5", q.id: "0.3"}}})
    svc.confirm(session, pv.import_row.id, {0: {"account_id": "new", "owners": {p.id: "0.5", q.id: "0.5"}}})
    assert len(session.query(Account).one().owners) == 2


def test_monthly_interpolation_flagged(session):
    acc = add_account(session, "Pension", {})
    for d, v in ((date(2020, 12, 31), "100000"), (date(2021, 12, 31), "110000"), (date(2022, 12, 31), "120000")):
        add_snap(session, acc, d, v)
    session.commit()
    rebuild_monthly(session, [acc.id], today=date(2023, 3, 10))
    mv = {m.month: m for m in session.query(MonthlyValue).filter_by(account_id=acc.id)}
    assert mv[date(2020, 12, 1)].estimated is False and mv[date(2020, 12, 1)].value_chf == D("100000")
    jun = mv[date(2021, 6, 1)]
    assert jun.estimated and "interpolated between 2020-12-31 and 2021-12-31" in jun.source_note
    assert D("104000") < jun.value_chf < D("106000")
    assert mv[date(2021, 12, 1)].estimated is False
    assert mv[date(2023, 3, 1)].estimated and "carried forward from 2022-12-31" in mv[date(2023, 3, 1)].source_note
    assert date(2020, 11, 1) not in mv
    assert len(mv) == 28  # Dec 2020 .. Mar 2023


def test_monthly_cash_from_transactions(session):
    from app.models import Transaction

    acc = add_account(session, "Cash", {})
    add_snap(session, acc, date(2024, 3, 31), "1000")
    for i, (d, amt) in enumerate([(date(2024, 1, 10), "500"), (date(2024, 2, 15), "-200"), (date(2024, 4, 5), "300"),
                                  (date(2024, 5, 20), "-100")]):
        session.add(Transaction(account_id=acc.id, date=d, amount=D(amt), currency="CHF", description="t",
                                dedup_key=f"k{i}"))
    session.commit()
    rebuild_monthly(session, [acc.id], today=date(2024, 6, 10))
    mv = {m.month.month: m for m in session.query(MonthlyValue).filter_by(account_id=acc.id)}
    assert [mv[m].value_chf for m in range(1, 7)] == [D(x) for x in (1200, 1000, 1000, 1300, 1200, 1200)]
    assert not any(mv[m].estimated for m in range(1, 6))
    assert mv[6].estimated and mv[6].source_note == "carried forward from 2024-05-20"


def test_monthly_continuity_60_months(session):
    acc = add_account(session, "Long", {})
    add_snap(session, acc, date(2019, 1, 31), "1000")
    add_snap(session, acc, date(2024, 6, 30), "2000")
    session.commit()
    rebuild_monthly(session, [acc.id], today=date(2024, 6, 20))
    months = [m.month for m in session.query(MonthlyValue).filter_by(account_id=acc.id).order_by(MonthlyValue.month)]
    assert len(months) >= 60
    for a, b in zip(months, months[1:], strict=False):
        assert (b.year * 12 + b.month) - (a.year * 12 + a.month) == 1
    rows = series(session, None)
    assert rows[0]["delta"] is None and rows[1]["delta"] is not None
    assert not session.query(Transaction).count()


def test_rebuild_monthly_cross_account_cache_consistency(session):
    """Regression: when rebuilding one account, ensure other accounts with stale cache are also rebuilt.
    
    This prevents series() from treating the latest month as having only the rebuilt accounts,
    which would cause changes() to report huge negative deltas.
    """
    from app.models import MonthlyValue
    
    # Create two accounts with November snapshots
    acc_a = add_account(session, "Account A", {})
    acc_b = add_account(session, "Account B", {})
    add_snap(session, acc_a, date(2024, 11, 30), "10000")
    add_snap(session, acc_b, date(2024, 11, 30), "20000")
    session.commit()
    
    # Rebuild all accounts for November
    rebuild_monthly(session, today=date(2024, 11, 15))
    
    # Verify both have November rows
    nov_rows = session.query(MonthlyValue).filter(MonthlyValue.month == date(2024, 11, 1)).all()
    assert len(nov_rows) == 2
    
    # Add December snapshot to account A only
    add_snap(session, acc_a, date(2024, 12, 31), "11000")
    session.commit()
    
    # Rebuild only account A for December
    rebuild_monthly(session, [acc_a.id], today=date(2024, 12, 1))
    
    # Verify account B now also has a December row (carried forward)
    dec_rows = session.query(MonthlyValue).filter(MonthlyValue.month == date(2024, 12, 1)).all()
    assert len(dec_rows) == 2, f"Expected 2 December rows, got {len(dec_rows)}"
    
    dec_by_acc = {r.account_id: r for r in dec_rows}
    assert dec_by_acc[acc_a.id].value_chf == D("11000")
    assert dec_by_acc[acc_b.id].value_chf == D("20000")  # carried forward
    assert dec_by_acc[acc_b.id].estimated is True
    
    # Verify changes() reports only A's change (1000), not minus B's value
    ch = changes(session, None, today=date(2024, 12, 1))
    assert ch["1m"] is not None, "Expected 1m change to be available"
    assert ch["1m"]["chf"] == D("1000"), f"Expected change of 1000, got {ch['1m']['chf']}"
