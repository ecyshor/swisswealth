"""PostFinance importers with synthetic fixtures (fake names / IBAN / round amounts)."""

from __future__ import annotations

import calendar
import io
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.importers import detect
from app.importers.generic_csv import GenericCsvImporter
from app.importers.postfinance import (
    Camt053Importer,
    PostFinanceCsvImporter,
    PostFinanceInterestPdfImporter,
    PostFinanceStatementPdfImporter,
    parse_amount,
)
from app.models import Account, MonthlyValue, Snapshot, Transaction
from app.services import imports as svc
from app.services.monthly import rebuild_monthly, series
from app.services.networth import current_totals
from tests.conftest import add_account, add_snap

D = Decimal
IBAN = "CH00 0000 0000 0000 0000 0"
IBAN_N = "CH0000000000000000000"
COUNTERPARTY = "CH1111111111111111111"

# column geometry of the real layout (points, from the top-left)
X_DATE, X_TEXT, X_CREDIT, X_DEBIT, X_VALUE, X_BAL = 65, 119, 354, 434, 449, 564


def _fmt(v: Decimal) -> str:
    s = f"{abs(v):,.2f}".replace(",", " ")
    return s


@dataclass
class Bk:
    day: date
    text: str
    amount: Decimal
    balance: Decimal | None = None
    details: list[str] = field(default_factory=list)
    minus_suffix: bool = False  # print debit as "45.00-"


def make_statement(opening_date: date, opening: Decimal, bookings: list[list[Bk]], period_end: date,
                   *, label: str = "Account statement", counterparty_on_first_page: bool = True) -> bytes:
    """`bookings` is one list per page. Reproduces header block, table header, opening/closing rows, Total."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    H = A4[1]
    c.setFont("Helvetica", 8)

    def put(x, top, s, right=False):
        (c.drawRightString if right else c.drawString)(x, H - top, s)

    start = opening_date + timedelta(days=1)
    npages = len(bookings)
    prev_day: date | None = None
    total_c = sum((b.amount for p in bookings for b in p if b.amount > 0), D(0))
    total_d = -sum((b.amount for p in bookings for b in p if b.amount < 0), D(0))
    running = opening
    for pi, page in enumerate(bookings):
        put(62, 61, f"{label} {start:%d.%m.%Y} - {period_end:%d.%m.%Y}")
        put(354, 72 if pi else 360, "IBAN " + IBAN + (" CHF" if pi == 0 else ""))
        put(354, 84, f"Page {pi + 1} / {npages}")
        if pi == 0:
            put(62, 20, "PostFinance Ltd")
            put(62, 203, "Max Muster")
            if counterparty_on_first_page:  # a booking-detail IBAN printed above the real one must not win
                put(119, 250, COUNTERPARTY)
        hdr = 404 if pi == 0 else 104
        for x, t, right in ((X_DATE, "Date", False), (X_TEXT, "Text", False), (X_CREDIT, "Credit", True),
                            (X_DEBIT, "Debit", True), (X_VALUE, "Value", False), (X_BAL, "Balance", True)):
            put(x, hdr, t, right)
        top = hdr + 22
        if pi == 0:
            put(X_DATE, top, f"{opening_date:%d.%m.%y}")
            put(X_TEXT, top, "Account balance")
            put(X_BAL, top, _fmt(opening), True)
            top += 22
        for b in page:
            if b.day != prev_day:
                put(X_DATE, top, f"{b.day:%d.%m.%y}")
                prev_day = b.day
            put(X_TEXT, top, b.text)
            amt = _fmt(b.amount) + ("-" if b.minus_suffix and b.amount < 0 else "")
            put(X_CREDIT if b.amount > 0 else X_DEBIT, top, amt, True)
            put(X_VALUE, top, f"{b.day:%d.%m.%y}")
            running += b.amount
            if b.balance is not None:
                assert b.balance == running
                put(X_BAL, top, _fmt(b.balance), True)
            for line in b.details:
                top += 11
                put(X_TEXT, top, line)
            top += 22
        if pi == npages - 1:
            put(X_TEXT, top, "Total")
            put(X_CREDIT, top, _fmt(total_c), True)
            put(X_DEBIT, top, _fmt(total_d), True)
            top += 11
            put(X_DATE, top, f"{period_end:%d.%m.%y}")
            put(X_TEXT, top, "Account balance")
            put(X_BAL, top, _fmt(running), True)
            top += 22
            put(62, top, "Please check the account statement. It will be deemed to be approved.")
        put(518, 809, f"Page {pi + 1} / {npages}")
        c.showPage()
    c.save()
    return buf.getvalue()


def sample_statement() -> bytes:
    d = date
    p1 = [
        Bk(d(2025, 3, 3), "PF PAY PURCHASE OF 20.00", D("-20.00"), D("9980.00"), ["Shop AG", "ORDER ID 1"]),
        Bk(d(2025, 3, 4), "CREDIT", D("1234.50"), None, ["MAILER:", "ACME AG"]),
        Bk(d(2025, 3, 4), "DEBIT", D("-7056.00"), D("4158.50"), ["Mietverwaltung", COUNTERPARTY]),
    ]
    p2 = [
        Bk(d(2025, 3, 18), "TWINT PURCHASE FROM 4.60", D("-4.60"), None, ["SBB"]),
        Bk(d(2025, 3, 18), "DEBIT", D("-45.00"), D("4108.90"), ["Kiosk"], minus_suffix=True),
        Bk(d(2025, 3, 28), "CREDIT", D("9000.00"), D("13108.90"), ["Salary"]),
    ]
    return make_statement(d(2025, 2, 28), D("10000.00"), [p1, p2], d(2025, 3, 31))


# ---------------------------------------------------------------- statement PDF


def test_parse_amount_formats():
    assert parse_amount("1'234.56") == D("1234.56")
    assert parse_amount("1’234.56") == D("1234.56")
    assert parse_amount("1 234.56") == D("1234.56")
    assert parse_amount("-1'234.56") == D("-1234.56")
    assert parse_amount("1'234.56-") == D("-1234.56")


def test_statement_pdf_parse():
    data = sample_statement()
    name = "REP_P_CH0000000000000000000_1_0_2025040100000000.pdf"
    assert [type(i) for i in detect(name, data)] == [PostFinanceStatementPdfImporter]
    res = PostFinanceStatementPdfImporter().parse(name, data)
    assert res.warnings == []
    (acc,) = res.accounts
    assert (acc.provider, acc.external_ref, acc.name, acc.currency) == ("postfinance", IBAN_N, "PostFinance 0000", "CHF")
    assert (acc.pillar, acc.liquid) == ("free", True)
    assert [(s.date, s.value_native) for s in acc.snapshots] == [
        (date(2025, 2, 28), D("10000.00")), (date(2025, 3, 31), D("13108.90"))]
    assert len(acc.transactions) == 6
    assert [t.amount for t in acc.transactions] == [D("-20.00"), D("1234.50"), D("-7056.00"), D("-4.60"), D("-45.00"),
                                                    D("9000.00")]
    assert acc.transactions[2].balance_after == D("4158.50") and acc.transactions[1].balance_after is None
    assert "ACME AG" in acc.transactions[1].description
    assert all(t.date.year == 2025 for t in acc.transactions)
    assert sum(t.amount for t in acc.transactions) == D("3108.90")


def test_statement_pdf_not_matched_by_others():
    data = sample_statement()
    assert not PostFinanceInterestPdfImporter().detect("x.pdf", data)
    assert not PostFinanceCsvImporter().detect("x.pdf", data)
    assert not Camt053Importer().detect("x.pdf", data)
    assert not GenericCsvImporter().detect("x.csv", data)
    assert not PostFinanceStatementPdfImporter().detect("x.pdf", b"not a pdf")


def test_statement_pdf_german_labels():
    d = date
    data = make_statement(d(2025, 2, 28), D("100.00"), [[Bk(d(2025, 3, 3), "ZAHLUNG", D("-10.00"), D("90.00"))]],
                          d(2025, 3, 31), label="Kontoauszug")
    # labels in the table header are English in the fixture; the statement title is what detection needs
    assert PostFinanceStatementPdfImporter().detect("x.pdf", data)


# ---------------------------------------------------------------- interest PDF


def make_text_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setFont("Helvetica", 9)
    y = A4[1] - 60
    for ln in lines:
        c.drawString(60, y, ln)
        y -= 14
    c.save()
    return buf.getvalue()


def test_interest_pdf():
    data = make_text_pdf([
        "PostFinance Ltd", "Private account", "Interest Statement 01.01.2025 - 31.12.2025 Date: 01.01.2026",
        "IBAN " + IBAN + " CHF", "Date Text Credit Debit Balance", "31.12.2025 Account balance 8 074.00",
        "Credit Interest", "31.12.2025 Interest credited account balance 8 074.00"])
    name = "TAX_P_CH0000000000000000000_1_0_2026010100000000.pdf"
    assert [type(i) for i in detect(name, data)] == [PostFinanceInterestPdfImporter]
    res = PostFinanceInterestPdfImporter().parse(name, data)
    (acc,) = res.accounts
    assert acc.external_ref == IBAN_N and res.warnings == []
    assert [(s.date, s.value_native) for s in acc.snapshots] == [(date(2025, 12, 31), D("8074.00"))]


def test_interest_pdf_without_balance_warns():
    data = make_text_pdf(["PostFinance Ltd", "Interest Statement 01.01.2025 - 31.12.2025", "IBAN " + IBAN + " CHF"])
    res = PostFinanceInterestPdfImporter().parse("TAX_P_x.pdf", data)
    assert res.accounts[0].snapshots == [] and res.warnings


# ---------------------------------------------------------------- CSV

CSV_DE = (
    "Buchungsart:;Alle Buchungen\n"
    "Konto:;CH00 0000 0000 0000 0000 0\n"
    "Währung:;CHF\n"
    "Datum von:;01.01.2025\n"
    "Datum bis:;28.02.2025\n"
    "\n"
    "Buchungsdatum;Avisierungstext;Gutschrift in CHF;Lastschrift in CHF;Valuta;Saldo in CHF\n"
    "28.02.2025;\"Zahlung Müller AG\";;-50.00;28.02.2025;1'950.00\n"
    "15.02.2025;\"Lohn\";1000.00;;15.02.2025;2000.00\n"
    "31.01.2025;\"Gebühr\";;-10.00;31.01.2025;1000.00\n"
    "10.01.2025;\"Einzahlung\";1010.00;;10.01.2025;1010.00\n"
    "\n"
    "Disclaimer:;Dies ist ein Testexport\n"
)


def test_csv_german_latin1_descending():
    data = CSV_DE.encode("latin-1")
    assert [type(i) for i in detect("export.csv", data)] == [PostFinanceCsvImporter]
    res = PostFinanceCsvImporter().parse("export.csv", data)
    assert res.warnings == []
    (acc,) = res.accounts
    assert acc.external_ref == IBAN_N and acc.currency == "CHF"
    assert [t.amount for t in acc.transactions] == [D("1010.00"), D("-10.00"), D("1000.00"), D("-50.00")]
    assert acc.transactions[3].description == "Zahlung Müller AG"
    assert [(s.date, s.value_native) for s in acc.snapshots] == [
        (date(2025, 1, 31), D("1000.00")), (date(2025, 2, 28), D("1950.00"))]


def test_csv_french_utf8_bom():
    text = (
        "Type de mouvement:;Tous\nCompte:;CH0000000000000000000\nDevise:;CHF\n\n"
        "Date de comptabilisation;Texte d'avis;Crédit en CHF;Débit en CHF;Valeur;Solde en CHF\n"
        "05.03.2025;Achat;;20.00;05.03.2025;80.00\n"
    )
    data = text.encode("utf-8-sig")
    assert [type(i) for i in detect("e.csv", data)] == [PostFinanceCsvImporter]
    (acc,) = PostFinanceCsvImporter().parse("e.csv", data).accounts
    assert acc.transactions[0].amount == D("-20.00") and acc.snapshots[0].value_native == D("80.00")


def test_csv_not_detected_for_other_csv():
    assert not PostFinanceCsvImporter().detect("a.csv", b"date,account,value,currency\n2024-01-31,A,1,CHF\n")


# ---------------------------------------------------------------- camt.053

CAMT = """<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.04">
 <BkToCstmrStmt><GrpHdr><MsgId>X</MsgId><CreDtTm>2025-04-01T00:00:00</CreDtTm></GrpHdr>
  <Stmt><Id>1</Id>
   <Acct><Id><IBAN>{iban}</IBAN></Id><Ccy>CHF</Ccy><Svcr><FinInstnId><BIC>{bic}</BIC></FinInstnId></Svcr></Acct>
   <Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="CHF">1000.00</Amt><CdtDbtInd>CRDT</CdtDbtInd>
        <Dt><Dt>2025-03-01</Dt></Dt></Bal>
   <Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp><Amt Ccy="CHF">1150.00</Amt><CdtDbtInd>CRDT</CdtDbtInd>
        <Dt><Dt>2025-03-31</Dt></Dt></Bal>
   <Ntry><Amt Ccy="CHF">200.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Sts>BOOK</Sts><BookgDt><Dt>2025-03-05</Dt></BookgDt>
     <NtryDtls><TxDtls><RltdPties><Dbtr><Nm>Erika Muster</Nm></Dbtr></RltdPties>
       <RmtInf><Ustrd>Rechnung 1</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry>
   <Ntry><Amt Ccy="CHF">50.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><Sts>BOOK</Sts><BookgDt><Dt>2025-03-20</Dt></BookgDt>
     <AddtlNtryInf>Einkauf</AddtlNtryInf></Ntry>
  </Stmt></BkToCstmrStmt></Document>"""


def test_camt053_postfinance():
    data = CAMT.format(iban=IBAN_N.replace("CH00", "CH93"), bic="POFICHBEXXX").encode()
    assert [type(i) for i in detect("a.xml", data)] == [Camt053Importer]
    res = Camt053Importer().parse("a.xml", data)
    assert res.provider == "postfinance"
    (acc,) = res.accounts
    assert acc.provider == "postfinance" and acc.name == "PostFinance 0000"
    assert [(s.date, s.value_native) for s in acc.snapshots] == [
        (date(2025, 2, 28), D("1000.00")), (date(2025, 3, 31), D("1150.00"))]
    assert [t.amount for t in acc.transactions] == [D("200.00"), D("-50.00")]
    assert "Erika Muster" in acc.transactions[0].description and acc.transactions[1].description == "Einkauf"
    assert sum(t.amount for t in acc.transactions) == acc.snapshots[1].value_native - acc.snapshots[0].value_native


def test_camt053_other_bank_and_negative_balance():
    data = CAMT.format(iban="DE89370400440532013000", bic="COBADEFFXXX").replace(
        '<Amt Ccy="CHF">1150.00</Amt><CdtDbtInd>CRDT', '<Amt Ccy="CHF">1150.00</Amt><CdtDbtInd>DBIT').encode()
    res = Camt053Importer().parse("a.xml", data)
    assert res.provider == "other" and res.accounts[0].provider == "other"
    assert res.accounts[0].snapshots[-1].value_native == D("-1150.00")


# ---------------------------------------------------------------- pipeline / idempotency / series


def test_pipeline_idempotent(session):
    data = sample_statement()
    name = "REP_P_CH0000000000000000000_1_0_2025040100000000.pdf"
    pv = svc.stage_upload(session, name, data)
    assert pv.import_row.status == "preview" and pv.accounts[0].snap_new == 2
    svc.confirm(session, pv.import_row.id, {0: "new"})
    acc = session.query(Account).one()
    assert acc.provider == "postfinance" and acc.external_ref == IBAN_N
    assert session.query(Transaction).count() == 6
    res = svc.reparse(pv.import_row)
    stats = svc.merge_result(session, res, {0: acc.id}, pv.import_row)
    session.commit()
    assert stats.get("tx_duplicate") == 6 and "tx_new" not in stats and stats.get("snap_unchanged") == 2
    assert session.query(Transaction).count() == 6 and session.query(Snapshot).count() == 2
    # a later statement auto-matches the same account via IBAN
    pv2 = svc.stage_upload(session, name.replace("2025040100", "2025050100"), sample_statement_next())
    assert pv2.accounts[0].suggested_id == acc.id


def sample_statement_next() -> bytes:
    d = date
    return make_statement(d(2025, 3, 31), D("13108.90"), [[Bk(d(2025, 4, 2), "DEBIT", D("-100.00"), D("13008.90"))]],
                          d(2025, 4, 30))


def month_end(y: int, m: int) -> date:
    return date(y, m, calendar.monthrange(y, m)[1])


def test_24_monthly_statements_continuity(session):
    bal = D("5000.00")
    y, m = 2023, 1
    n = 0
    for i in range(24):
        prev_end = month_end(y, m) - timedelta(days=calendar.monthrange(y, m)[1])
        inc, out = D(1000 + 100 * i), D(300 + 10 * i)
        b1 = bal + inc
        b2 = b1 - out
        bks = [Bk(date(y, m, 5), "CREDIT", inc, b1, ["Salary"]), Bk(date(y, m, 20), "DEBIT", -out, b2, ["Rent"])]
        data = make_statement(prev_end, bal, [bks], month_end(y, m))
        name = f"REP_P_{IBAN_N}_1_0_{y}{m:02d}0100000000.pdf"
        pv = svc.stage_upload(session, name, data)
        assert pv.import_row.status == "preview", pv.import_row.error
        mapping = {0: "new"} if i == 0 else {0: session.query(Account).one().id}
        svc.confirm(session, pv.import_row.id, mapping)
        bal = b2
        n += 1
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    assert n == 24
    last_month = date(2024, 12, 1)
    rebuild_monthly(session, today=month_end(2024, 12))
    session.commit()
    mv = {r.month: r for r in session.query(MonthlyValue).all()}
    months = sorted(mv)
    assert months[0] <= date(2022, 12, 1) and months[-1] == last_month
    assert all(not mv[mm].estimated for mm in months)
    assert mv[last_month].value_chf == bal
    assert session.query(Snapshot).count() == 25  # opening of month 1 + one closing per month (openings dedupe)
    rows = series(session, None)
    assert [r["month"] for r in rows] == months and len({r["month"] for r in rows}) == len(months)


# ---------------------------------------------------------------- liabilities (core)


def test_liabilities_in_net_worth(session):
    from app.web.routes import PILLARS

    assert PILLARS["liability"] == "Liability"
    cash = add_account(session, "Cash", {}, pillar="free")
    p3 = add_account(session, "3a", {}, pillar="3a", liquid=False)
    card = add_account(session, "Card", {}, pillar="liability")
    loan = add_account(session, "Loan", {}, pillar="liability", liquid=False)
    for acc, v in ((cash, "10000"), (p3, "5000"), (card, "-800"), (loan, "-3000")):
        add_snap(session, acc, date(2025, 1, 31), v)
    session.commit()
    t = current_totals(session, None, today=date(2025, 2, 1))
    assert t.total == D("11200")  # assets - liabilities
    assert t.assets == D("15000") and t.liabilities == D("-3800")
    assert t.liquid == D("10000") and t.locked == D("5000")  # liabilities are neither
    assert t.by_pillar["liability"] == D("-3800")
    rebuild_monthly(session, today=date(2025, 2, 15))
    assert series(session, None)[0]["total"] == D("11200")


def test_dashboard_renders_with_liability(session):
    from fastapi.testclient import TestClient

    from app.main import create_app

    cash = add_account(session, "Cash", {}, pillar="free")
    card = add_account(session, "Card", {}, pillar="liability")
    add_snap(session, cash, date(2025, 1, 31), "1000")
    add_snap(session, card, date(2025, 1, 31), "-200")
    session.commit()
    rebuild_monthly(session, today=date(2025, 2, 15))
    with TestClient(create_app()) as client:
        r = client.get("/")
        assert r.status_code == 200 and "Liabilit" in r.text
        assert "Liability" in client.get("/accounts").text


@pytest.mark.parametrize("name", ["PostFinanceStatementPdfImporter", "PostFinanceInterestPdfImporter",
                                  "PostFinanceCsvImporter", "Camt053Importer"])
def test_registered(name):
    from app.importers import REGISTRY

    assert any(type(i).__name__ == name for i in REGISTRY)
