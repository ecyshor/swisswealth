# ruff: noqa: E501
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app import crypto, importers
from app.importers.ibkr import IbkrFlexImporter
from app.models import Account, AccountOwner, FxRate, Import, Position, Snapshot
from app.services import ibkr_client, ibkr_sync
from app.services import imports as svc
from tests.conftest import add_person

D = Decimal


def flex_xml(acc="U0000001", base="CHF", to_date="20240105", totals=None, extra_acc: str | None = None,
             cash: str = "") -> bytes:
    totals = totals or [("20231229", "1000.5"), ("20240102", "1100"), ("20240103", "1200.25"),
                        ("20240104", "1150"), ("20240105", "1300")]

    def stmt(a: str) -> str:
        rows = "\n".join(
            f'<EquitySummaryByReportDateInBase accountId="{a}" currency="{base}" reportDate="{d}" total="{t}" />'
            for d, t in totals
        )
        return f"""<FlexStatement accountId="{a}" fromDate="20240101" toDate="{to_date}" period="" whenGenerated="20240106;010101">
<EquitySummaryInBase>
{rows}
</EquitySummaryInBase>
<OpenPositions>
<OpenPosition accountId="{a}" currency="USD" symbol="ABC" description="ABC INC" isin="US0000000001" reportDate="{to_date}" position="10" positionValue="1000" levelOfDetail="SUMMARY" />
<OpenPosition accountId="{a}" currency="EUR" symbol="XYZ" description="XYZ AG" isin="DE0000000002" reportDate="{to_date}" position="5" positionValue="200" levelOfDetail="SUMMARY" />
<OpenPosition accountId="{a}" currency="USD" symbol="ABC" description="ABC INC" isin="US0000000001" reportDate="{to_date}" position="10" positionValue="1000" levelOfDetail="DETAIL" />
</OpenPositions>
{f"<CashTransactions>{cash}</CashTransactions>" if cash else ""}
<ConversionRates>
<ConversionRate reportDate="20240104" fromCurrency="USD" toCurrency="CHF" rate="0.9" />
<ConversionRate reportDate="20240105" fromCurrency="USD" toCurrency="CHF" rate="0.91" />
<ConversionRate reportDate="20240105" fromCurrency="EUR" toCurrency="CHF" rate="0.95" />
<ConversionRate reportDate="20240105" fromCurrency="CHF" toCurrency="CHF" rate="1" />
<ConversionRate reportDate="20240105" fromCurrency="CHF" toCurrency="USD" rate="1.1" />
</ConversionRates>
</FlexStatement>"""

    stmts = stmt(acc) + (stmt(extra_acc) if extra_acc else "")
    return f'<FlexQueryResponse queryName="x" type="AF"><FlexStatements count="1">{stmts}</FlexStatements></FlexQueryResponse>'.encode()


def test_detect():
    imp = IbkrFlexImporter()
    assert imp.detect("a.xml", flex_xml())
    assert not imp.detect("a.xml", b"<other/>")
    assert not imp.detect("a.csv", b"date,account,value,currency\n")
    assert [i.provider for i in importers.detect("flex.xml", flex_xml())] == ["ibkr"]


def test_parse_single_account():
    res = IbkrFlexImporter().parse("f.xml", flex_xml())
    assert res.provider == "ibkr"
    [acc] = res.accounts
    assert acc.external_ref == "U0000001" and acc.name == "IBKR 0001"
    assert acc.currency == "CHF" and acc.pillar == "free" and acc.liquid
    assert [s.date for s in acc.snapshots] == [date(2023, 12, 29), date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)]
    assert acc.snapshots[0].value_native == D("1000.5") and acc.snapshots[0].value_chf == D("1000.5")
    last = acc.snapshots[-1]
    assert [p.symbol for p in last.positions] == ["ABC", "XYZ"]  # summary level only
    assert last.positions[0].quantity == D("10") and last.positions[0].currency == "USD"
    assert all(not s.positions for s in acc.snapshots[:-1])
    fx = {(d, c): r for d, c, r in res.fx_rates}
    assert fx[(date(2024, 1, 5), "USD")] == D("0.91") and fx[(date(2024, 1, 5), "EUR")] == D("0.95")
    assert not any(c == "CHF" for _, c, _ in res.fx_rates)


def test_parse_multi_account_and_dedup():
    data = flex_xml(extra_acc="U0000002")
    res = IbkrFlexImporter().parse("f.xml", data)
    assert [a.external_ref for a in res.accounts] == ["U0000001", "U0000002"]
    # same statement repeated for an account: dates stay unique
    data2 = flex_xml(extra_acc="U0000001")
    [acc] = IbkrFlexImporter().parse("f.xml", data2).accounts
    assert len({s.date for s in acc.snapshots}) == len(acc.snapshots) == 5


def test_non_chf_base_leaves_value_chf_none():
    [acc] = IbkrFlexImporter().parse("f.xml", flex_xml(base="USD")).accounts
    assert acc.currency == "USD"
    assert all(s.value_chf is None and s.currency == "USD" for s in acc.snapshots)


def test_pipeline_import_and_reimport_idempotent(session):
    person = add_person(session, "Max Muster")
    session.commit()
    data = flex_xml()
    prev = svc.stage_upload(session, "flex.xml", data)
    assert prev.accounts[0].snap_new == 5
    stats = svc.confirm(session, prev.import_row.id, {0: {"account_id": "new", "owners": {person.id: 1}}})
    assert stats["snap_new"] == 5 and stats["accounts_created"] == 1
    assert session.execute(select(FxRate).where(FxRate.ccy == "USD")).scalars().all()
    pos = session.execute(select(Position)).scalars().all()
    assert len(pos) == 2
    usd = next(p for p in pos if p.currency == "USD")
    assert usd.value_chf == D("910.0000")

    # second file with overlapping dates, different bytes -> no snapshot changes
    data2 = flex_xml(to_date="20240105") + b"\n"
    prev2 = svc.stage_upload(session, "flex2.xml", data2)
    acc = prev2.accounts[0]
    assert acc.suggested_id is not None
    assert (acc.snap_new, acc.snap_changed, acc.snap_unchanged) == (0, 0, 5)
    stats2 = svc.confirm(session, prev2.import_row.id, {0: acc.suggested_id})
    assert stats2.get("snap_new", 0) == 0 and stats2["snap_unchanged"] == 5
    assert len(session.execute(select(Snapshot)).scalars().all()) == 5


XML_OK_SEND = b"""<FlexStatementResponse timestamp="x"><Status>Success</Status>
<ReferenceCode>1234567890</ReferenceCode><Url>https://example.test/GetStatement</Url></FlexStatementResponse>"""


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_client_success():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path.endswith("SendRequest"):
            return httpx.Response(200, content=XML_OK_SEND)
        return httpx.Response(200, content=flex_xml())

    out = ibkr_client.fetch_statement("tok", "42", date(2024, 1, 1), date(2024, 1, 31), client=_client(handler))
    assert out.startswith(b"<FlexQueryResponse")
    q = dict(seen[0].url.params)
    assert q == {"t": "tok", "q": "42", "v": "3", "fd": "20240101", "td": "20240131"}
    assert seen[0].headers["user-agent"] == "swisswealth/1.0"
    assert dict(seen[1].url.params) == {"t": "tok", "q": "1234567890", "v": "3"}
    assert str(seen[1].url).startswith("https://example.test/GetStatement")


def test_client_retries_1019_then_succeeds():
    calls = {"n": 0}
    sleeps: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("SendRequest"):
            return httpx.Response(200, content=XML_OK_SEND)
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(200, content=b"<FlexStatementResponse><Status>Warn</Status>"
                                  b"<ErrorCode>1019</ErrorCode><ErrorMessage>in progress</ErrorMessage></FlexStatementResponse>")
        return httpx.Response(200, content=flex_xml())

    out = ibkr_client.fetch_statement("t", "q", client=_client(handler), sleep=sleeps.append)
    assert out.startswith(b"<FlexQueryResponse") and calls["n"] == 3 and len(sleeps) == 2


def test_client_gives_up_waiting():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("SendRequest"):
            return httpx.Response(200, content=XML_OK_SEND)
        return httpx.Response(200, content=b"<FlexStatementResponse><Status>Warn</Status>"
                              b"<ErrorCode>1019</ErrorCode><ErrorMessage>in progress</ErrorMessage></FlexStatementResponse>")

    with pytest.raises(ibkr_client.IbkrError) as ei:
        ibkr_client.fetch_statement("t", "q", client=_client(handler), sleep=lambda s: None, max_wait=5)
    assert ei.value.code == "1019"


def test_client_error_code():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<FlexStatementResponse><Status>Fail</Status>"
                              b"<ErrorCode>1015</ErrorCode><ErrorMessage>Token is invalid.</ErrorMessage></FlexStatementResponse>")

    with pytest.raises(ibkr_client.IbkrError, match="1015.*Token is invalid"):
        ibkr_client.fetch_statement("bad", "q", client=_client(handler))


def test_sync_person(session, monkeypatch):
    p = add_person(session, "Max Muster")
    p.ibkr_token_enc, p.ibkr_query_id = crypto.encrypt("secret"), "42"
    session.commit()
    got = {}

    def fake(token, query_id, from_date=None, to_date=None, **kw):
        got.update(token=token, query_id=query_id, from_date=from_date, to_date=to_date)
        return flex_xml()

    monkeypatch.setattr(ibkr_client, "fetch_statement", fake)
    msg = ibkr_sync.sync_person(p.id)
    assert "snap_new=5" in msg and "accounts_created=1" in msg
    assert got["token"] == "secret" and got["query_id"] == "42" and got["from_date"] is None and got["to_date"] is None

    session.expire_all()
    acc = session.execute(select(Account).where(Account.external_ref == "U0000001")).scalar_one()
    owners = session.execute(select(AccountOwner).where(AccountOwner.account_id == acc.id)).scalars().all()
    assert [(o.person_id, o.share) for o in owners] == [(p.id, D(1))]
    imp = session.execute(select(Import)).scalar_one()
    assert imp.status == "confirmed" and imp.provider == "ibkr"
    assert {s.source for s in session.execute(select(Snapshot)).scalars()} == {"ibkr_api"}

    # second run: maps to existing account, incremental from_date, nothing new
    msg2 = ibkr_sync.sync_person(p.id)
    assert "snap_new" not in msg2 and "accounts_created" not in msg2
    assert got["from_date"] == date(2024, 1, 5) - timedelta(days=30)
    # to_date should be from_date + 365 days (or yesterday if smaller, but flex_xml uses 2024 dates)
    assert got["to_date"] == got["from_date"] + timedelta(days=365)
    assert len(session.execute(select(Account)).scalars().all()) == 1


def test_sync_all_never_raises(session, monkeypatch):
    p = add_person(session, "Max Muster")
    p.ibkr_token_enc, p.ibkr_query_id = crypto.encrypt("secret"), "42"
    session.commit()

    def boom(*a, **k):
        raise ibkr_client.IbkrError("nope", "1")

    monkeypatch.setattr(ibkr_client, "fetch_statement", boom)
    ibkr_sync.sync_all()  # must not raise
    with pytest.raises(ibkr_client.IbkrError):
        ibkr_sync.sync_person(p.id)


def test_sync_requires_config(session):
    p = add_person(session, "Max Muster")
    session.commit()
    with pytest.raises(ValueError):
        ibkr_sync.sync_person(p.id)


def test_scheduler_disabled_by_env(monkeypatch):
    from app.scheduler import start_scheduler, stop_scheduler

    monkeypatch.setenv("SWISSWEALTH_DISABLE_SCHEDULER", "1")
    s = start_scheduler()
    assert not s.running
    stop_scheduler(s)
    monkeypatch.delenv("SWISSWEALTH_DISABLE_SCHEDULER")
    s = start_scheduler()
    try:
        assert s.running and s.get_job("ibkr_sync") is not None
    finally:
        stop_scheduler(s)


def test_fetch_statement_only_from_date_fills_to_date():
    """When only from_date is provided, to_date should be set to yesterday."""
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path.endswith("SendRequest"):
            return httpx.Response(200, content=XML_OK_SEND)
        return httpx.Response(200, content=flex_xml())

    from_date = date(2024, 1, 1)
    ibkr_client.fetch_statement("tok", "42", from_date=from_date, client=_client(handler))
    q = dict(seen[0].url.params)
    # to_date should be yesterday, from_date should be the provided date
    assert "fd" in q
    assert "td" in q
    assert q["fd"] == "20240101"
    # td should be yesterday's date in yyyyMMdd format
    assert q["td"] == (date.today() - timedelta(days=1)).strftime("%Y%m%d")


def test_fetch_statement_only_to_date_fills_from_date():
    """When only to_date is provided, from_date should be set to to_date - 365 days."""
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path.endswith("SendRequest"):
            return httpx.Response(200, content=XML_OK_SEND)
        return httpx.Response(200, content=flex_xml())

    to_date = date(2024, 12, 31)
    ibkr_client.fetch_statement("tok", "42", to_date=to_date, client=_client(handler))
    q = dict(seen[0].url.params)
    # from_date should be to_date - 365 days
    assert "fd" in q
    assert "td" in q
    assert q["td"] == "20241231"
    expected_from = to_date - timedelta(days=365)
    assert q["fd"] == expected_from.strftime("%Y%m%d")


def test_sync_person_incremental_sets_both_dates(session, monkeypatch):
    """In incremental mode, sync_person should set both from_date and to_date."""
    p = add_person(session, "Max Muster")
    p.ibkr_token_enc, p.ibkr_query_id = crypto.encrypt("secret"), "42"
    session.commit()
    got = {}

    def fake(token, query_id, from_date=None, to_date=None, **kw):
        got.update(token=token, query_id=query_id, from_date=from_date, to_date=to_date)
        return flex_xml()

    monkeypatch.setattr(ibkr_client, "fetch_statement", fake)
    # First run: no existing snapshots, both dates should be None
    ibkr_sync.sync_person(p.id)
    assert got["from_date"] is None and got["to_date"] is None

    session.expire_all()
    # The first run imported data with snapshots dated in flex_xml (2023-12-29 to 2024-01-05)
    # Second run: incremental mode should set both dates based on newest snapshot
    ibkr_sync.sync_person(p.id)
    # from_date should be newest snapshot (2024-01-05) - 30 days
    expected_from = date(2024, 1, 5) - timedelta(days=30)
    assert got["from_date"] == expected_from
    # to_date should be min(yesterday, from_date + 365)
    assert got["to_date"] == min(date.today() - timedelta(days=1), expected_from + timedelta(days=365))


def test_sync_person_history_first_window_ends_yesterday(session, monkeypatch):
    """In history mode, the first window must end on yesterday."""
    p = add_person(session, "Max Muster")
    p.ibkr_token_enc, p.ibkr_query_id = crypto.encrypt("secret"), "42"
    session.commit()
    calls = []

    def fake(token, query_id, from_date=None, to_date=None, **kw):
        calls.append((from_date, to_date))
        return flex_xml()

    monkeypatch.setattr(ibkr_client, "fetch_statement", fake)
    # Run with years=1 to trigger history mode
    ibkr_sync.sync_person(p.id, years=1)
    # First call should have to_date = yesterday
    assert len(calls) >= 1
    assert calls[0][1] == date.today() - timedelta(days=1)
