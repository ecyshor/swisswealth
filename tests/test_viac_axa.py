"""Synthetic (fake data) PDFs mimicking the VIAC and AXA layouts."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from decimal import Decimal

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app import importers
from app.importers.axa import AxaPensionCertificatePdfImporter
from app.importers.viac import ViacDepositPdfImporter, ViacReportingPdfImporter, ViacTaxCertificatePdfImporter
from app.models import Account, Snapshot
from app.services import imports as svc

D = Decimal


def make_pdf(pages: list[list[str]]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    for lines in pages:
        y = 800
        for line in lines:
            c.setFont("Helvetica", 7)
            c.drawString(20, y, line)
            y -= 12
        c.showPage()
    c.save()
    return buf.getvalue()


def viac_reporting(as_of: str, rows: dict[str, tuple[str, str, list[str]]]) -> bytes:
    """rows: number -> (name, balance, position lines)."""
    foot = "Terzo Pension Foundation of WIR Bank | Auberg 1 | E-Mail info@viac.ch | www.viac.ch"
    pages = [[f"Reporting as of {as_of}", "Pillar 3a", "Contract 3.000.000.000", "Client Max Muster", foot]]
    ov = ["Portfolio overview", "Number Name Strategy Deposits Return Return Balance"]
    for num, (name, bal, _) in rows.items():
        ov.append(f"{num} {name} Individual Strategy 0.00 5.00% 100.00 {bal}")
    ov.append("Total 0.00 5.00% 100.00 999.00")
    pages.append(ov)
    for num, (name, bal, pos) in rows.items():
        pages.append([f'Reporting Portfolio {num} "{name}"', f"as of {as_of}", "Mandate Pillar 3a"])
        pages.append(["Portfolio details", f"{num} {name} Individual Strategy 0.00 5.00% 100.00 {bal}"])
        pages.append([f'Securities overview "{name}"', "Asset class FX Quantity Name ISIN Initial price Price Return Share Share",
                      "Liquidity", *pos])
    return make_pdf(pages)


POS = [
    "3a Account CHF 100.00 0.30% Interest 10.00% 100.00",
    "Switzerland CHF 2.00 UBS SMI CH0033782431 400.00 450.00 12.50% 90.00% 900.00",
]


def report(as_of: str, bal: str) -> bytes:
    return viac_reporting(as_of, {"3.000.000.000.01": ("Alpha", bal, POS)})


def test_viac_reporting_two_portfolios_with_positions():
    data = viac_reporting("31.12.2025", {
        "3.000.000.000.01": ("Alpha", "1'000.00", POS),
        "3.000.000.000.02": ("beta", "1'000.00", POS),
    })
    imp = ViacReportingPdfImporter()
    assert imp.detect("2026-01-11_Reporting_20.pdf", data)
    assert not ViacTaxCertificatePdfImporter().detect("x.pdf", data)
    assert not ViacDepositPdfImporter().detect("x.pdf", data)
    res = imp.parse("r.pdf", data)
    assert res.warnings == []
    a, b = res.accounts
    assert (a.external_ref, a.name, a.pillar, a.liquid) == ("3.000.000.000.01", "VIAC Alpha", "3a", False)
    assert b.name == "VIAC beta"
    s = a.snapshots[0]
    assert s.date == date(2025, 12, 31) and s.value_native == D("1000.00") and s.kind == "actual"
    assert [(p.isin, p.value_native) for p in s.positions] == [(None, D("100.00")), ("CH0033782431", D("900.00"))]
    assert s.positions[1].quantity == D("2.00")


def viac_deposit(amount: str = "7'258.00", day: str = "26.11.2026", pf: str | None = "3.000.000.000.02",
                 layout: str = "amount", ref: str | None = None, lang: str = "en", ptype: str | None = None) -> bytes:
    """Synthetic deposit confirmation. layout: 'amount' = "Incoming payment: Amount CHF x", 'plain' = no "Amount"."""
    inc = f"Incoming payment: Amount CHF {amount}" if layout == "amount" else f"Incoming payment: CHF {amount}"
    credit = f"Credit: Value date {day} CHF {amount}"
    title = "Deposit 3a"
    if lang == "de":
        inc = inc.replace("Incoming payment", "Eingehende Zahlung")
        credit, title = f"Gutschrift: Valuta {day} CHF {amount}", "Einzahlung 3a"
    lines = ["Terzo Pension Foundation www.viac.ch"]
    if pf:
        lines.append(f"Portfolio {pf}")
    lines += [f"Basel, {day}", title, f"Credit from {day}:", inc]
    if ptype:
        lines.append(f"Payment type: {ptype}")
    if ref:
        lines.append(f"Reference number {ref}")
    lines.append(credit)
    return make_pdf([lines])


def test_viac_tax_certificate_is_informational_and_deposit_is_a_flow():
    tax = make_pdf([[
        "Terzo Vorsorgestiftung der WIR Bank support@viac.ch",
        "Bescheinigung über Vorsorgebeiträge Art. 81 Abs. 3 BVG, Art. 8 BVV 3",
        "3.000.000.000.01 2025 7'258",
    ]])
    imp = ViacTaxCertificatePdfImporter()
    name = "2026-01-01_Tax certificate_2025_3.000.000.000.01_26.pdf"
    assert imp.detect(name, tax)
    r = imp.parse(name, tax)
    assert r.accounts == [] and "7258" in r.warnings[0] and "2025" in r.warnings[0]

    dep = make_pdf([["Terzo Pension Foundation www.viac.ch", "Portfolio 3.000.000.000.02", "Basel, 26.11.2026", "Deposit 3a",
                     "Credit from 26.11.2026:", "Incoming payment: CHF 7'258.00", "Credit: Value date 26.11.2026 CHF 7'258.00"]])
    assert ViacDepositPdfImporter().detect("d.pdf", dep) and not ViacReportingPdfImporter().detect("d.pdf", dep)
    r = ViacDepositPdfImporter().parse("d.pdf", dep)
    (a,) = r.accounts
    assert (a.provider, a.external_ref, a.snapshots) == ("viac", "3.000.000.000.02", [])
    (t,) = a.transactions
    assert (t.date, t.amount, t.currency, t.kind) == (date(2026, 11, 26), D("7258.00"), "CHF", "flow")
    assert t.description == "Deposit 3a"
    assert t.external_id is None


def test_viac_deposit_layouts_reference_and_german():
    imp = ViacDepositPdfImporter()
    plain = viac_deposit(layout="plain", ref="12 345 678", ptype="QR")
    assert imp.detect("d.pdf", plain)
    (t,) = imp.parse("d.pdf", plain).accounts[0].transactions
    assert t.amount == D("7258.00") and t.external_id == "viac-12345678" and t.description == "Deposit 3a QR"
    de = viac_deposit(lang="de", day="03.01.2027", amount="500.00")
    assert imp.detect("d.pdf", de)
    (t,) = imp.parse("d.pdf", de).accounts[0].transactions
    assert (t.date, t.amount) == (date(2027, 1, 3), D("500.00"))
    no_pf = imp.parse("d.pdf", viac_deposit(pf=None))
    assert no_pf.accounts == [] and no_pf.warnings


def test_viac_history_backfill_and_idempotent(session):
    files = [("a.pdf", report("31.12.2023", "1'000.00")), ("b.pdf", report("30.06.2024", "1'200.00")),
             ("c.pdf", report("31.12.2024", "1'500.00"))]
    # newest first, to prove order does not matter for adding history
    for name, data in reversed(files):
        pv = svc.stage_upload(session, name, data)
        acc = session.query(Account).first()
        svc.confirm(session, pv.import_row.id, {0: acc.id if acc else "new"})
    assert session.query(Account).count() == 1
    snaps = session.query(Snapshot).order_by(Snapshot.date).all()
    assert [(s.date, s.value_chf) for s in snaps] == [
        (date(2023, 12, 31), D("1000")), (date(2024, 6, 30), D("1200")), (date(2024, 12, 31), D("1500"))]
    for name, data in files:  # re-import of the same files is flagged as duplicate
        assert svc.stage_upload(session, name, data).duplicate
    assert session.query(Snapshot).count() == 3
    acc = session.query(Account).one()  # re-merging the parsed content changes nothing
    res = ViacReportingPdfImporter().parse("a.pdf", files[0][1])
    stats = svc.merge_result(session, res, {0: acc.id}, None)
    session.commit()
    assert "snap_new" not in stats and session.query(Snapshot).count() == 3


AXA_EN = [
    ["Basis Arbeitnehmer", "Pension fund certificate", "Valid with effect from 01.03.2026 Contract no. 2/999999 PIN",
     "AXA Foundation Muster Test (Switzerland) GmbH", "Date of birth 27.12.1990 Retirement 01.01.2056",
     "Retirement assets Mandatory Extra-mandatory Total",
     "Retirement assets as at 01.01.2026 20'000.00 30'000.00 50'000.00",
     "Your retirement assets as at 01.03.2026 21'000.00 31'000.00 52'000.00",
     "Projected benefits on retirement portion portion Total",
     "or retirement capital 400'000.00 500'000.00 900'000.00",
     "Current conversion rate on retirement on 01.01.2056: Mandatory portion and extra-mandatory portion 5.2%"],
    ["Vested benefits as at 01.03.2026 21'000.00 31'000.00 52'000.00"],
]
AXA_DE = [
    ["Vorsorgeausweis AXA", "Gültig ab 01.01.2025 Vertrag Nr. 2/999999", "Geburtsdatum 27.12.1990",
     "Altersguthaben per 01.01.2025 20'000.00 30'000.00 50'000.00",
     "bzw. Alterskapital 400'000.00 500'000.00 900'000.00"],
]


def test_axa_english_certificate():
    data = make_pdf(AXA_EN)
    imp = AxaPensionCertificatePdfImporter()
    assert imp.detect("Pensionfundcertificate_999999_2026-03-01.pdf", data)
    assert not imp.detect("other.pdf", make_pdf([["hello"]]))
    r = imp.parse("Pensionfundcertificate_999999_2026-03-01.pdf", data)
    a = r.accounts[0]
    assert (a.provider, a.external_ref, a.pillar, a.liquid) == ("axa", "999999", "2", False)
    assert a.name == "AXA BVG Muster Test (Switzerland) GmbH"
    got = [(s.date, s.kind, s.value_native) for s in a.snapshots]
    assert got == [(date(2026, 1, 1), "actual", D("50000")), (date(2026, 3, 1), "actual", D("52000")),
                   (date(2056, 1, 1), "projection", D("900000"))]
    assert r.warnings == []


def test_axa_german_certificate_birth_date_fallback():
    data = make_pdf(AXA_DE)
    imp = AxaPensionCertificatePdfImporter()
    assert imp.detect("zeugnis.pdf", data)  # content-based detection without the usual filename
    r = imp.parse("Pensionfundcertificate_999999_2025-01-01.pdf", data)
    got = [(s.date, s.kind, s.value_native) for s in r.accounts[0].snapshots]
    assert got == [(date(2025, 1, 1), "actual", D("50000")), (date(2055, 12, 27), "projection", D("900000"))]


def test_axa_registered_and_exclusive():
    data = make_pdf(AXA_EN)
    found = importers.detect("Pensionfundcertificate_999999_2026-03-01.pdf", data)
    assert [type(i).__name__ for i in found] == ["AxaPensionCertificatePdfImporter"]


def test_zip_upload_expands_members(session):
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("2024-12-31_Reporting_1.pdf", report("31.12.2024", "1'500.00"))
        zf.writestr("sub/2024-06-30_Reporting_2.pdf", report("30.06.2024", "1'200.00"))
        zf.writestr("__MACOSX/._junk", b"x")
        zf.writestr("empty/", b"")
    members = svc.expand_upload("documents.zip", zbuf.getvalue())
    assert [n for n, _ in members] == ["2024-12-31_Reporting_1.pdf", "2024-06-30_Reporting_2.pdf"]
    assert svc.expand_upload("a.pdf", b"%PDF") == [("a.pdf", b"%PDF")]
    previews = [svc.stage_upload(session, n, d) for n, d in members]
    assert all(p.import_row.provider == "viac" and p.accounts for p in previews)
