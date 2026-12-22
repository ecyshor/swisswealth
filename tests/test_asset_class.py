from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text

from app import db
from app.importers.ibkr import IbkrFlexImporter
from app.main import create_app
from app.models import Account, MonthlyValue, Snapshot
from app.services import imports as svc
from app.services.assetclass import asset_class, split
from app.services.monthly import rebuild_monthly, series
from app.services.networth import current_totals
from tests.conftest import add_account, add_person, add_snap

D = Decimal


def flex(rows: list[tuple[str, str, str | None]], acc: str = "U0000009", base: str = "CHF") -> bytes:
    body = "\n".join(
        f'<EquitySummaryByReportDateInBase accountId="{acc}" currency="{base}" reportDate="{d}" total="{t}"'
        + (f' cash="{c}"' if c is not None else "") + " />"
        for d, t, c in rows
    )
    return (f'<FlexQueryResponse queryName="x" type="AF"><FlexStatements count="1">'
            f'<FlexStatement accountId="{acc}" fromDate="20240101" toDate="{rows[-1][0]}">'
            f"<EquitySummaryInBase>{body}</EquitySummaryInBase></FlexStatement>"
            f"</FlexStatements></FlexQueryResponse>").encode()


def test_default_classes_and_override():
    def acc(**kw):
        return Account(name="x", **{"provider": "other", "pillar": "free", "asset_class": "", **kw})

    assert asset_class(acc(provider="postfinance")) == "cash"
    assert asset_class(acc(provider="neon")) == "cash"
    assert asset_class(acc()) == "cash"
    assert asset_class(acc(provider="ibkr")) == "securities"
    assert asset_class(acc(provider="viac", pillar="3a")) == "pension"
    assert asset_class(acc(provider="axa", pillar="2")) == "pension"
    assert asset_class(acc(provider="swisslife", pillar="vested")) == "pension"
    assert asset_class(acc(provider="other", pillar="3a")) == "pension"
    assert asset_class(acc(pillar="liability")) is None
    assert asset_class(acc(provider="ibkr", asset_class="cash")) == "cash"
    assert asset_class(acc(provider="postfinance", asset_class="securities")) == "securities"
    assert asset_class(acc(provider="viac", pillar="3a", asset_class="bogus")) == "pension"
    assert asset_class(acc(pillar="liability", asset_class="cash")) is None


def test_split():
    ib = Account(name="x", provider="ibkr", pillar="free", asset_class="")
    assert split(ib, D(100), D(30)) == {"cash": D(30), "securities": D(70), "pension": D(0)}
    assert split(ib, D(100), D(-20))["securities"] == D(120)  # margin
    assert split(ib, D(100), None) == {"cash": D(0), "securities": D(100), "pension": D(0)}
    bank = Account(name="b", provider="neon", pillar="free", asset_class="")
    assert split(bank, D(100), D(30))["cash"] == D(100)
    assert split(Account(name="l", provider="other", pillar="liability", asset_class=""), D(-5), None) == {}


def test_ibkr_parse_cash():
    [acc] = IbkrFlexImporter().parse("f.xml", flex([("20240102", "1000", "250.5"), ("20240103", "1100", None)])).accounts
    assert acc.snapshots[0].cash_native == D("250.5") and acc.snapshots[0].cash_chf == D("250.5")
    assert acc.snapshots[1].cash_native is None
    [usd] = IbkrFlexImporter().parse("f.xml", flex([("20240102", "1000", "250")], base="USD")).accounts
    assert usd.snapshots[0].cash_chf is None and usd.snapshots[0].cash_native == D("250")


def _import(session, data: bytes, person_id: int):
    prev = svc.stage_upload(session, "flex.xml", data)
    return svc.confirm(session, prev.import_row.id, {0: {"account_id": "new", "owners": {person_id: 1}}})


def test_import_stores_cash_and_reparse_fills_it(session):
    p = add_person(session, "Max")
    session.commit()
    old = flex([("20240131", "1000", None), ("20240229", "1100", None)])
    _import(session, old, p.id)
    acc = session.execute(select(Account)).scalar_one()
    assert acc.provider == "ibkr"
    assert all(s.cash_chf is None for s in session.execute(select(Snapshot)).scalars())

    # same values, newly reported cash: existing snapshots get cash_chf, values stay
    new = flex([("20240131", "1000", "100"), ("20240229", "1100", "300")])
    prev = svc.stage_upload(session, "flex2.xml", new)
    assert prev.accounts[0].snap_changed == 2 and prev.accounts[0].snap_unchanged == 0
    stats = svc.confirm(session, prev.import_row.id, {0: {"account_id": acc.id}})
    assert stats["snap_changed"] == 2
    snaps = session.execute(select(Snapshot).order_by(Snapshot.date)).scalars().all()
    assert [(s.value_chf, s.cash_chf) for s in snaps] == [(D("1000"), D("100")), (D("1100"), D("300"))]

    # identical again: nothing to do
    prev = svc.stage_upload(session, "flex3.xml", new + b"\n")
    assert prev.accounts[0].snap_unchanged == 2 and prev.accounts[0].snap_changed == 0

    mv = {m.month: m for m in session.execute(select(MonthlyValue)).scalars()}
    assert mv[date(2024, 2, 1)].cash_chf == D("300") and mv[date(2024, 2, 1)].value_chf == D("1100")


def test_monthly_cash_interpolated_and_unknown(session):
    p = add_person(session, "Max")
    ib = add_account(session, "IB", {p.id: "1"}, provider="ibkr")
    s1 = add_snap(session, ib, date(2024, 1, 31), "1000")
    s1.cash_chf = D("100")
    s2 = add_snap(session, ib, date(2024, 3, 31), "2000")
    s2.cash_chf = D("300")
    nocash = add_account(session, "IB2", {p.id: "1"}, provider="ibkr")
    add_snap(session, nocash, date(2024, 1, 31), "500")
    session.commit()
    rebuild_monthly(session, today=date(2024, 4, 15))
    mv = {(m.account_id, m.month): m for m in session.execute(select(MonthlyValue)).scalars()}
    assert mv[(ib.id, date(2024, 1, 1))].cash_chf == D("100")
    feb = mv[(ib.id, date(2024, 2, 1))]  # 29/60 of the way, estimated
    assert feb.estimated and D("100") < feb.cash_chf < D("300") and D("1000") < feb.value_chf < D("2000")
    assert mv[(ib.id, date(2024, 3, 1))].cash_chf == D("300")
    assert mv[(ib.id, date(2024, 4, 1))].cash_chf == D("300")  # carried forward
    assert mv[(nocash.id, date(2024, 2, 1))].cash_chf is None

    rows = {r["month"]: r for r in series(session, None)}
    mar = rows[date(2024, 3, 1)]["classes"]
    assert mar["cash"] == D("300") and mar["securities"] == D("1700") + D("500")  # IB2: cash unknown -> securities


def test_class_totals_household_and_person(session):
    a, b = add_person(session, "Alice"), add_person(session, "Bob")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="postfinance")
    ib = add_account(session, "IB", {a.id: "0.5", b.id: "0.5"}, provider="ibkr")
    pen = add_account(session, "3a", {b.id: "1"}, provider="viac", pillar="3a", liquid=False)
    mort = add_account(session, "Mortgage", {a.id: "0.5", b.id: "0.5"}, pillar="liability")
    for acc, v in ((bank, "1000"), (ib, "10000"), (pen, "5000"), (mort, "-4000")):
        add_snap(session, acc, date(2024, 5, 31), v)
    ib_snap = session.execute(select(Snapshot).where(Snapshot.account_id == ib.id)).scalar_one()
    ib_snap.cash_chf = D("2000")
    session.commit()
    rebuild_monthly(session, today=date(2024, 5, 31))

    t = current_totals(session, None, today=date(2024, 5, 31))
    assert t.by_class == {"cash": D(3000), "securities": D(8000), "pension": D(5000)}
    assert sum(t.by_class.values()) == t.assets == D(16000) and t.liabilities == D(-4000)
    ta = current_totals(session, a.id, today=date(2024, 5, 31))
    assert ta.by_class == {"cash": D(2000), "securities": D(4000), "pension": D(0)}
    assert sum(ta.by_class.values()) == ta.assets
    tb = current_totals(session, b.id, today=date(2024, 5, 31))
    assert tb.by_class == {"cash": D(1000), "securities": D(4000), "pension": D(5000)}
    assert sum(tb.by_class.values()) == tb.assets

    for scope, tt in ((None, t), (a.id, ta), (b.id, tb)):
        last = series(session, scope)[-1]
        assert last["classes"] == tt.by_class
        assert sum(last["classes"].values()) == last["total"] - last["liabilities"]
        assert last["liabilities"] == tt.liabilities


@pytest.fixture()
def client(session):
    a = add_person(session, "Alice")
    ib = add_account(session, "IB", {a.id: "1"}, provider="ibkr")
    bank = add_account(session, "Bank", {a.id: "1"}, provider="neon")
    for m, v, c in ((1, "1000", "100"), (2, "1200", "400")):
        s = add_snap(session, ib, date(2024, m, 28), v)
        s.cash_chf = D(c)
        add_snap(session, bank, date(2024, m, 28), "500")
    session.commit()
    rebuild_monthly(session, today=date(2024, 3, 10))
    with TestClient(create_app()) as c:
        c.person = a
        yield c


def test_dashboard_history_api_render(client):
    r = client.get("/")
    assert r.status_code == 200 and "By type" in r.text and 'id="bd-type"' in r.text and "Securities" in r.text
    for view in ("accounts", "type"):
        r = client.get("/history", params={"view": view, "range": "all"})
        assert r.status_code == 200 and 'id="c-class-area-data"' in r.text
    r = client.get("/history", params={"view": "type"})
    assert "Securities" in r.text and "Pension" in r.text
    for path in ("/", "/history?view=type"):
        assert client.get(path, params={"p": client.person.id}).status_code == 200

    d = client.get("/api/summary").json()
    assert d["by_class"] == {"cash": 900.0, "securities": 800.0, "pension": 0.0}
    assert sum(d["by_class"].values()) == d["assets"]
    p = client.get("/api/summary", params={"person_id": client.person.id}).json()
    assert p["by_class"] == d["by_class"]


def test_account_form_sets_override(client, session):
    acc = session.execute(select(Account).where(Account.name == "IB")).scalar_one()
    r = client.post("/accounts/save", data={"id": acc.id, "name": "IB", "provider": "ibkr", "pillar": "free",
                                            "currency": "CHF", "asset_class": "cash", "liquid": "on", "active": "on",
                                            f"own_{client.person.id}": "on", f"share_{client.person.id}": "100"},
                    follow_redirects=False)
    assert r.status_code == 303 or r.status_code == 302
    session.expire_all()
    assert session.get(Account, acc.id).asset_class == "cash"
    assert client.get("/api/summary").json()["by_class"] == {"cash": 1700.0, "securities": 0.0, "pension": 0.0}
    assert "Type" in client.get("/accounts").text
    client.post("/accounts/save", data={"id": acc.id, "name": "IB", "provider": "ibkr", "pillar": "free",
                                        "currency": "CHF", "asset_class": "nonsense", "liquid": "on", "active": "on",
                                        f"own_{client.person.id}": "on", f"share_{client.person.id}": "100"})
    session.expire_all()
    assert session.get(Account, acc.id).asset_class == ""


def test_migration_from_old_schema(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE account (id INTEGER PRIMARY KEY, provider VARCHAR(30), name VARCHAR(200), "
                       "currency VARCHAR(3), pillar VARCHAR(10), liquid BOOLEAN, external_ref VARCHAR(100), active BOOLEAN)"))
        c.execute(text("CREATE TABLE snapshot (id INTEGER PRIMARY KEY, account_id INTEGER, date DATE, "
                       "value_native NUMERIC(18,4), value_chf NUMERIC(18,4), source VARCHAR(20), kind VARCHAR(20), "
                       "import_id INTEGER, created_at DATETIME)"))
        c.execute(text("CREATE TABLE monthly_value (account_id INTEGER, month DATE, value_chf NUMERIC(18,4), "
                       "estimated BOOLEAN, source_note VARCHAR, PRIMARY KEY (account_id, month))"))
        c.execute(text("INSERT INTO account VALUES (1, 'ibkr', 'IB', 'CHF', 'free', 1, NULL, 1)"))
        c.execute(text("INSERT INTO snapshot VALUES (1, 1, '2024-01-31', 10, 10, 'upload', 'actual', NULL, '2024-02-01')"))
    db.migrate(engine)
    db.migrate(engine)  # idempotent
    with engine.connect() as c:
        assert c.execute(text("SELECT asset_class FROM account")).scalar_one() == ""
        assert c.execute(text("SELECT cash_chf FROM snapshot")).scalar_one() is None
        assert c.execute(text("SELECT cash_chf FROM monthly_value")).fetchall() == []
