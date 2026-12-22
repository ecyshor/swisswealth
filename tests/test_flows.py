# ruff: noqa: E501
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text

from app import crypto, db
from app.importers.ibkr import IbkrFlexImporter
from app.main import create_app
from app.models import Account, Import, MonthlyValue, Transaction
from app.services import ibkr_client, ibkr_sync
from app.services import imports as svc
from app.services.monthly import rebuild_monthly
from app.services.performance import flows_by_month, performance, performance_periods, tracks_flows
from tests.conftest import add_account, add_person, add_snap
from tests.test_ibkr import flex_xml

D = Decimal


def cash_row(tid: str | None, dt: str, amount: str, ccy: str = "CHF", fx: str | None = "1", lod: str | None = "DETAIL",
             typ: str = "Deposits/Withdrawals", desc: str = "CASH RECEIPTS / ELECTRONIC FUND TRANSFERS") -> str:
    a = f' transactionID="{tid}"' if tid else ""
    a += f' fxRateToBase="{fx}"' if fx else ""
    a += f' levelOfDetail="{lod}"' if lod else ""
    return f'<CashTransaction accountId="U0000001" currency="{ccy}" dateTime="{dt}" amount="{amount}" type="{typ}" description="{desc}"{a} />'


CASH = (
    cash_row("t1", "20240102;101500", "500")
    + cash_row("t2", "20240104", "-100", desc="WITHDRAWAL")
    + cash_row("t3", "20240103;090000", "200", ccy="USD", fx="0.9")
    + cash_row(None, "20240102", "700", lod="SUMMARY")  # summary duplicates are skipped
    + cash_row("t4", "20240103", "12.5", typ="Dividends", desc="ABC DIVIDEND")
    + cash_row("t5", "20240103", "-3", typ="Other Fees", desc="FEE")
)


def test_importer_parses_flows_only():
    [acc] = IbkrFlexImporter().parse("f.xml", flex_xml(cash=CASH)).accounts
    flows = sorted(acc.transactions, key=lambda t: t.date)
    assert [(t.date, t.amount, t.currency, t.kind, t.external_id) for t in flows] == [
        (date(2024, 1, 2), D("500"), "CHF", "flow", "t1"),
        (date(2024, 1, 3), D("180.0"), "CHF", "flow", "t3"),
        (date(2024, 1, 4), D("-100"), "CHF", "flow", "t2"),
    ]
    assert flows[2].description == "WITHDRAWAL"


def test_importer_missing_detail_attr_and_native_currency():
    cash = cash_row("a", "20240102", "50", lod=None, desc="") + cash_row("b", "20240102", "-20", ccy="EUR", fx=None, lod=None, desc="")
    [acc] = IbkrFlexImporter().parse("f.xml", flex_xml(cash=cash)).accounts
    got = {t.external_id: t for t in acc.transactions}
    assert got["a"].description == "Deposit" and got["a"].currency == "CHF"
    assert got["b"].description == "Withdrawal" and got["b"].currency == "EUR" and got["b"].amount == D("-20")


def _import(session, person, data):
    prev = svc.stage_upload(session, "f.xml", data)
    acc = prev.accounts[0]
    return svc.confirm(session, prev.import_row.id, {0: acc.suggested_id or {"account_id": "new", "owners": {person.id: 1}}})


def test_overlapping_statements_do_not_duplicate_flows(session):
    p = add_person(session, "Max")
    session.commit()
    s1 = _import(session, p, flex_xml(cash=CASH))
    assert s1["tx_new"] == 3
    # overlapping statement: t1 repeated with a different time, new t6; different bytes
    cash2 = cash_row("t1", "20240102;101500", "500") + cash_row("t6", "20240105", "50")
    s2 = _import(session, p, flex_xml(cash=cash2))
    assert s2["tx_new"] == 1 and s2["tx_duplicate"] == 1
    assert len(session.execute(select(Transaction)).scalars().all()) == 4


def test_flows_keep_ibkr_series_snapshot_based(session):
    p = add_person(session, "Max")
    session.commit()
    _import(session, p, flex_xml(cash=CASH))
    acc = session.execute(select(Account)).scalar_one()
    assert tracks_flows(acc)
    rebuild_monthly(session, [acc.id], today=date(2024, 1, 31))
    mv = {m.month: m for m in session.execute(select(MonthlyValue)).scalars()}
    assert mv[date(2024, 1, 1)].value_chf == D("1300") and "snapshot" in mv[date(2024, 1, 1)].source_note
    assert mv[date(2023, 12, 1)].value_chf == D("1000.5")


def _tracked(session, shares: dict[int, str], values: dict[date, str], flows: list[tuple[date, str]]):
    acc = add_account(session, "IBKR", shares, provider="ibkr")
    for d, v in values.items():
        add_snap(session, acc, d, v, source="ibkr_api")
    for i, (d, v) in enumerate(flows):
        session.add(Transaction(account_id=acc.id, date=d, amount=D(v), currency="CHF", description="x", kind="flow", dedup_key=f"k{acc.id}-{i}"))
    session.commit()
    rebuild_monthly(session, [acc.id], today=date(2024, 12, 31))
    return acc


VALUES = {date(2023, 12, 31): "100000", date(2024, 12, 31): "115000"}
FLOWS = [(date(2024, 7, 1), "10000")]


def test_performance_math(session):
    p = add_person(session, "Max")
    acc = _tracked(session, {p.id: "1"}, VALUES, FLOWS)
    t = performance(session, None, date(2024, 1, 1), date(2024, 12, 31))["total"]
    assert (t.start_value, t.end_value, t.net_flows, t.gain) == (D(100000), D(115000), D(10000), D(5000))
    weighted = D(10000) * D(183) / D(365)
    assert float(t.gain_pct) == pytest.approx(float(D(5000) / (D(100000) + weighted) * 100), rel=1e-6)
    assert 4.7 < float(t.gain_pct) < 4.8
    assert flows_by_month(session, [acc.id], None) == {date(2024, 7, 1): D(10000)}
    other = add_person(session, "Eva")
    session.commit()
    assert performance(session, other.id, date(2024, 1, 1))["total"] is None


def test_performance_no_denominator_and_periods(session):
    p = add_person(session, "Max")
    _tracked(session, {p.id: "1"}, {date(2024, 1, 31): "0", date(2024, 3, 31): "0"}, [])
    t = performance(session, None, date(2024, 2, 1), date(2024, 3, 31))["total"]
    assert t.gain == 0 and t.gain_pct is None
    per = performance_periods(session, None, today=date(2024, 12, 31))
    assert set(per) == {"ytd", "1y", "all"}


def test_joint_account_halves_flows_and_gain(session):
    a, b = add_person(session, "A"), add_person(session, "B")
    _tracked(session, {a.id: "0.5", b.id: "0.5"}, VALUES, FLOWS)
    full = performance(session, None, date(2024, 1, 1), date(2024, 12, 31))["total"]
    half = performance(session, a.id, date(2024, 1, 1), date(2024, 12, 31))["total"]
    assert half.net_flows == full.net_flows / 2 and half.gain == full.gain / 2
    assert half.start_value == D(50000)
    assert float(half.gain_pct) == pytest.approx(float(full.gain_pct))
    assert flows_by_month(session, None, a.id) == {date(2024, 7, 1): D(5000)}


def test_migration_adds_kind_column(tmp_path):
    url = f"sqlite:///{tmp_path}/old.db"
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(text('CREATE TABLE "transaction" (id INTEGER PRIMARY KEY, account_id INTEGER, date DATE, amount NUMERIC(18,4), currency VARCHAR(3), description VARCHAR, balance_after NUMERIC(18,4), import_id INTEGER, dedup_key VARCHAR(40) UNIQUE)'))
        c.execute(text("INSERT INTO \"transaction\" (account_id, date, amount, currency, description, dedup_key) VALUES (1, '2024-01-01', 5, 'CHF', 'old', 'k')"))
    eng.dispose()
    db.init_engine(url)
    db.init_engine(url)  # idempotent
    cols = {c["name"] for c in inspect(db.get_engine()).get_columns("transaction")}
    assert "kind" in cols
    with db.SessionLocal() as s:
        assert s.execute(select(Transaction.kind)).scalar_one() == ""


# ---------------------------------------------------------------- backfill


def _setup_token(session):
    p = add_person(session, "Max")
    p.ibkr_token_enc, p.ibkr_query_id = crypto.encrypt("secret"), "42"
    session.commit()
    return p


def test_history_backfill_stops_without_statement(session, monkeypatch):
    p = _setup_token(session)
    calls: list[tuple] = []

    def fake(token, query_id, from_date=None, to_date=None, **kw):
        calls.append((from_date, to_date))
        if len(calls) > 3:
            raise ibkr_client.IbkrError("Statement is not available.", "1003")
        n = len(calls)
        return flex_xml(totals=[(f"2024010{n}", str(1000 + n))], cash=cash_row(f"w{n}", f"2024010{n}", "10"))

    monkeypatch.setattr(ibkr_client, "fetch_statement", fake)
    sleeps: list[float] = []
    msg = ibkr_sync.sync_person(p.id, years=6, sleep=sleeps.append)
    assert msg.startswith("3 window(s) fetched") and "tx_new=3" in msg
    assert "stopped: IBKR: no statement for" in msg and "(code 1003: " in msg
    assert len(calls) == 5  # stops only after two consecutive misses
    assert all((td - fd).days == 364 for fd, td in calls[:3])
    assert calls[1][1] == calls[0][0] - timedelta(days=1)
    assert len(sleeps) == 4


def test_history_backfill_stop_reasons(session, monkeypatch):
    p = _setup_token(session)

    # covered N years
    monkeypatch.setattr(ibkr_client, "fetch_statement", lambda *a, **k: flex_xml())
    assert ibkr_sync.sync_person(p.id, years=2, sleep=lambda s: None).endswith("stopped: covered 2 year(s)")

    # two empty windows in a row
    empty = b'<FlexQueryResponse queryName="x" type="AF"><FlexStatements count="1"><FlexStatement accountId="U0000001" fromDate="20240101" toDate="20240105" /></FlexStatements></FlexQueryResponse>'
    monkeypatch.setattr(ibkr_client, "fetch_statement", lambda *a, **k: empty)
    msg = ibkr_sync.sync_person(p.id, years=6, sleep=lambda s: None)
    assert msg.startswith("0 window(s) fetched") and "stopped: empty statement for " in msg

    # a single empty window in the middle does not stop the walk
    seq = iter([flex_xml(), empty, flex_xml(totals=[("20220101", "5")]), empty, empty])
    monkeypatch.setattr(ibkr_client, "fetch_statement", lambda *a, **k: next(seq))
    msg = ibkr_sync.sync_person(p.id, years=6, sleep=lambda s: None)
    assert msg.startswith("2 window(s) fetched") and "stopped: empty statement for " in msg


def test_history_backfill_retries_throttling(session, monkeypatch):
    p = _setup_token(session)
    n = {"c": 0}

    def fake(token, query_id, from_date=None, to_date=None, **kw):
        n["c"] += 1
        if n["c"] <= 2:
            raise ibkr_client.IbkrError("Too many requests", "1018")
        return flex_xml()

    monkeypatch.setattr(ibkr_client, "fetch_statement", fake)
    sleeps: list[float] = []
    msg = ibkr_sync.sync_person(p.id, years=1, sleep=sleeps.append)
    assert msg.startswith("1 window(s) fetched") and sleeps == [10.0, 20.0]

    def boom(*a, **k):
        raise ibkr_client.IbkrError("bad token", "1015")

    monkeypatch.setattr(ibkr_client, "fetch_statement", boom)
    with pytest.raises(ibkr_client.IbkrError):
        ibkr_sync.sync_person(p.id, years=2, sleep=lambda s: None)


# ---------------------------------------------------------------- web


@pytest.fixture()
def flow_client(session):
    p = add_person(session, "Max")
    acc = _tracked(session, {p.id: "1"}, {date(2023, 12, 31): "100000", date(2024, 6, 30): "105000", date(2024, 12, 31): "115000"},
                   [(date(2024, 7, 1), "10000"), (date(2024, 9, 1), "-2000")])
    with TestClient(create_app()) as c:
        yield c, acc, p


def test_account_page_with_flows(flow_client):
    c, acc, p = flow_client
    for params in ({}, {"daily": 1}, {"p": p.id}, {"range": "1y"}):
        r = c.get(f"/accounts/{acc.id}", params=params)
        assert r.status_code == 200, params
        assert "Performance" in r.text and "Deposits" in r.text and "Market gain" in r.text
        assert "net_invested" in r.text and "flow_marks" in r.text
        assert "http://" not in r.text and "https://" not in r.text
    assert "Withdrawal" in c.get(f"/accounts/{acc.id}").text


def test_dashboard_and_summary_with_flows(flow_client):
    c, acc, p = flow_client
    html = c.get("/").text
    assert "Investments this year" in html and "IBKR, VIAC" in html and "https://" not in html
    assert c.get("/", params={"p": p.id}).status_code == 200
    j = c.get("/api/summary").json()
    assert set(j["investments"]) == {"ytd", "1y"}
    assert set(j["investments"]["ytd"]) == {"value_change", "net_deposits", "market_gain", "market_gain_pct"}
    assert c.get("/api/summary", params={"person_id": p.id}).status_code == 200


def test_pages_without_flow_accounts(seeded):
    with TestClient(create_app()) as c:
        assert "Investments" not in c.get("/").text
        inv = c.get("/api/summary").json()["investments"]
        assert inv["ytd"]["market_gain"] is None and inv["1y"]["market_gain_pct"] is None
        assert "Performance" not in c.get(f"/accounts/{seeded['joint'].id}").text


def test_fetch_route_passes_years(session, monkeypatch):
    p = _setup_token(session)
    got = {}
    monkeypatch.setattr(ibkr_sync, "sync_person", lambda pid, years=None: got.update(pid=pid, years=years) or "ok")
    with TestClient(create_app()) as c:
        r = c.post(f"/settings/persons/{p.id}/fetch?years=6", follow_redirects=False)
        assert r.status_code in (302, 303) and got == {"pid": p.id, "years": 6}
        assert "history" in c.get("/settings").text.lower()


# ---------------------------------------------------------------- re-parse stored imports


def test_reparse_restores_flows_and_is_idempotent(session):
    p = _setup_token(session)
    data = flex_xml(cash=CASH)
    ibkr_sync._import_statement(session, p.id, data)
    assert session.execute(select(Transaction)).scalars().all()
    # simulate a file imported before flow transactions were parsed
    for t in session.execute(select(Transaction)).scalars().all():
        session.delete(t)
    session.commit()
    assert not session.execute(select(Transaction)).scalars().all()

    res = svc.reparse_imports(session)
    assert res["files"] == 1 and res["missing"] == 0 and res["failed"] == 0
    assert res["merged"]["tx_new"] == 3
    assert len(session.execute(select(Transaction).where(Transaction.kind == "flow")).scalars().all()) == 3
    assert len(session.execute(select(Account)).scalars().all()) == 1

    again = svc.reparse_imports(session, provider="ibkr")
    assert again["merged"].get("tx_new", 0) == 0 and again["merged"].get("snap_new", 0) == 0
    assert again["merged"]["tx_duplicate"] == 3
    assert svc.reparse_imports(session, provider="viac")["files"] == 0


def test_reparse_unknown_account_skipped_and_missing_file(session):
    p = _setup_token(session)
    ibkr_sync._import_statement(session, p.id, flex_xml(cash=CASH))
    acc = session.execute(select(Account)).scalar_one()
    acc.external_ref = "OTHER"
    session.commit()
    res = svc.reparse_imports(session)
    assert res["merged"]["skipped_accounts"] == 1 and "tx_new" not in res["merged"]
    assert len(session.execute(select(Account)).scalars().all()) == 1

    imp = session.execute(select(Import)).scalar_one()
    from pathlib import Path
    Path(imp.stored_path).unlink()
    res = svc.reparse_imports(session)
    assert res["missing"] == 1 and res["files"] == 1 and res["failed"] == 0


def test_reparse_routes(session):
    p = _setup_token(session)
    ibkr_sync._import_statement(session, p.id, flex_xml(cash=CASH))
    for t in session.execute(select(Transaction)).scalars().all():
        session.delete(t)
    session.commit()
    with TestClient(create_app()) as c:
        assert "Re-parse stored statements" in c.get("/settings").text
        j = c.post("/api/reparse", params={"provider": "ibkr"}).json()
        assert j["files"] == 1 and j["merged"]["tx_new"] == 3 and j["failures"] == []
        r = c.post("/settings/reparse", follow_redirects=False)
        assert r.status_code in (302, 303) and "/settings" in r.headers["location"] and "Re-parse" in r.headers["location"].replace("%20", " ")
