"""Synthetic (fake data) PDFs mimicking the Swiss Life BVG certificate layouts."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app import importers
from app.importers.swisslife import SwissLifePensionCertificatePdfImporter
from tests.test_viac_axa import AXA_DE, AXA_EN, make_pdf, report

D = Decimal

NEW = [
    ["Swiss Life Sammelstiftung 2. Säule", "Muster Test AG, Zürich",
     "Vorsorgeausweis Max Muster", "erstellt am 10.12.2025",
     "Erstellungsgrund: Lohnänderung gültig ab 01.01.2026",
     "Vertrag/Vorsorgeart 12A3B4/Basisvorsorge", "Alle Beträge in CHF",
     "Altersguthaben obligatorischer Teil Total",
     "Vorhandenes Altersguthaben am 01.07.2025 20 000.00 50 000.00",
     "Altersguthaben am 01.01.2026 (inkl. Alters- und Zinsgutschriften) 21 000.00 1 052 000.50",
     "Freizügigkeitsanspruch am 01.01.2026 (inkl. Alters- und Zinsgutschriften) 21 000.00 52 000.00",
     "Kapital oder Rente",
     "Im Alter 64 am 01.01.2055 300 000.00 15 000.00",
     "Im Alter 65 am 01.01.2056 310 500.25 16 000.00"],
    ["Vertrag 12A3B4 | Max Muster", "Maximal mögliche Einzahlung per 01.01.2026 12 345.00"],
]
OLD = [
    ["###PDFSplit:AAAA,BBBB,CCC,01.01.2021,DDDD###", "Swiss Life Sammelstiftung 2. Säule",
     "Persönlicher Vorsorgeausweis gültig ab 01.01.2022", "Erstellungsgrund: Jahresaktualisierung",
     "Allgemeine Vertrag 99Z9Z9 Gemeldeter Jahreslohn 100'000.00",
     "Altersguthaben Altersguthaben am 01.01.2022 1'000.00 20'000.50",
     "Freizügigkeitsanspruch am 01.01.2022 1'000.00 20'000.50",
     "VoraussichtlicheIm Alter 65 am 01.01.2056 400'000.00 20'000.00",
     "Leistungen Im Alter 64 am 01.01.2055 390'000.00 19'000.00"],
    ["Vertrag 99Z9Z9 Versicherten Nr. 1", "Erstellt von Swiss Life am 17.12.2021"],
]
BUNDLE = [
    *OLD,
    [*NEW[0][:5], "Vertrag/Vorsorgeart 77Y7Y7/Basisvorsorge",
     "Vorhandenes Altersguthaben am 01.07.2025 20 000.00 60 000.00",
     "Im Alter 65 am 01.01.2056 500 000.00 15 000.00"],
]


def test_new_layout_space_thousands():
    data = make_pdf(NEW)
    imp = SwissLifePensionCertificatePdfImporter()
    assert imp.detect("Pension_certificate_12A3B4.pdf", data)
    assert not imp.detect("other.pdf", make_pdf([["hello"]]))
    r = imp.parse("x.pdf", data)
    (a,) = r.accounts
    assert (a.provider, a.external_ref, a.name, a.pillar, a.liquid, a.currency) == (
        "swisslife", "12A3B4", "Swiss Life BVG", "2", False, "CHF")
    assert [(s.date, s.kind, s.value_native) for s in a.snapshots] == [
        (date(2025, 7, 1), "actual", D("50000.00")), (date(2026, 1, 1), "actual", D("1052000.50")),
        (date(2055, 1, 1), "projection", D("300000.00")), (date(2056, 1, 1), "projection", D("310500.25"))]
    assert r.warnings == []


def test_old_layout_apostrophe_thousands_and_prefixes():
    (a,) = SwissLifePensionCertificatePdfImporter().parse("x.pdf", make_pdf(OLD)).accounts
    assert a.external_ref == "99Z9Z9"
    assert [(s.date, s.kind, s.value_native) for s in a.snapshots] == [
        (date(2022, 1, 1), "actual", D("20000.50")),  # same date twice (Altersguthaben/Freizügigkeit): one value
        (date(2055, 1, 1), "projection", D("390000.00")), (date(2056, 1, 1), "projection", D("400000.00"))]


def test_bundle_with_two_certificates():
    data = make_pdf(BUNDLE)
    r = SwissLifePensionCertificatePdfImporter().parse("couvert.pdf", data)
    assert [a.external_ref for a in r.accounts] == ["99Z9Z9", "77Y7Y7"]
    assert [s.value_native for s in r.accounts[1].snapshots] == [D("60000.00"), D("500000.00")]


def test_registry_is_exclusive():
    sl = make_pdf(NEW)
    assert [i.provider for i in importers.detect("a.pdf", sl)] == ["swisslife"]
    assert [i.provider for i in importers.detect("Pension_certificate_x.pdf", make_pdf(OLD))] == ["swisslife"]
    for name, other in (("Pensionfundcertificate_999999_2026-03-01.pdf", make_pdf(AXA_EN)), ("z.pdf", make_pdf(AXA_DE)),
                        ("2026-01-11_Reporting_20.pdf", report("31.12.2025", "1'000.00"))):
        assert "swisslife" not in [i.provider for i in importers.detect(name, other)]
    assert "axa" not in [i.provider for i in importers.detect("Pension_certificate_12A3B4.pdf", sl)]
