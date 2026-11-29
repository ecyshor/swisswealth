"""AXA Stiftung BVG pension fund certificate (Vorsorgeausweis), English / German / French.

The real certificates are scanned images without a text layer, so parsing falls back to OCR (`tesseract` binary).
Text-layer PDFs are parsed directly. Per certificate: every "retirement assets as at <date>" line becomes an actual
snapshot (current value plus the prior year-end that newer certificates repeat), the projected retirement capital
(with interest, as of the retirement date) becomes a projection snapshot.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from app.importers.base import ImportResult, ParsedAccount, ParsedSnapshot, register
from app.importers.pdfutil import MONEY, is_pdf, parse_date, parse_money, pdf_pages, text_or_ocr_pages

PROVIDER = "axa"
DATE = r"\d{1,2}\.\d{1,2}\.\d{4}"
_FILENAME = re.compile(r"Pensionfundcertificate_(\d+)_(\d{4}-\d{2}-\d{2})", re.I)
_MARKER = re.compile(r"pension fund certificate|vorsorgeausweis|certificat de pr[ée]voyance", re.I)

_ASSETS = re.compile(
    rf"(?:retirement assets|altersguthaben|avoir de vieillesse)\s*(?:as at|per|am|au)\s+({DATE})"
    rf"((?:\s+{MONEY})+)\s*$", re.I | re.M)
_VESTED = re.compile(
    rf"(?:vested benefits|freiz[üu]gigkeitsleistung|prestation de sortie)\s*(?:as at|per|am|au)\s+({DATE})((?:\s+{MONEY})+)\s*$",
    re.I | re.M)
# new layout: "or retirement capital a b total"; old layout: "by retirement at age 65 on <date> <capital> <pension>"
_PROJ_NEW = re.compile(
    rf"(?:or retirement capital|bzw\.? alterskapital|ou capital de vieillesse)((?:\s+{MONEY})+)\s*$", re.I | re.M)
_PROJ_OLD = re.compile(rf"by retirement at age 65 on ({DATE})\s+({MONEY})\s+{MONEY}\s*$", re.I | re.M)
_RET_DATE = re.compile(
    rf"(?:retirement at age 65 on|conversion rate on retirement on|retirement age reached on|pensionierung am|"
    rf"retraite au)\s+({DATE})"
    rf"|^\s*(?:Retirement|Pensionierung|Retraite)\s+({DATE})", re.I | re.M)
_BIRTH = re.compile(rf"(?:date of birth|geburtsdatum|date de naissance)\s+({DATE})", re.I)
_CONTRACT = re.compile(r"(?:contract no\.?|vertrags?-?nr\.?|contrat no\.?)\s*\d+/(\d+)", re.I)
_EMPLOYER = re.compile(r"AXA (?:Foundation|Stiftung|Fondation)\s+(.+?(?:GmbH|AG|SA|Sàrl|Ltd|Inc\.?))\s*$", re.I | re.M)


def _total(tail: str) -> Decimal:
    return parse_money(re.findall(MONEY, tail)[-1])


def _is_axa_text(pages: list[str]) -> bool:
    t = "\n".join(pages)
    return "axa" in t.lower() and bool(_MARKER.search(t))


class AxaPensionCertificatePdfImporter:
    provider = PROVIDER

    def detect(self, filename: str, data: bytes) -> bool:
        if not filename.lower().endswith(".pdf") or not is_pdf(data):
            return False
        if _FILENAME.search(filename):
            return True
        try:
            return _is_axa_text(pdf_pages(data, 1))
        except Exception:
            return False

    def parse(self, filename: str, data: bytes) -> ImportResult:
        pages, ocr = text_or_ocr_pages(data)
        text = "\n".join(pages)
        warnings: list[str] = []
        if ocr:
            warnings.append("scanned certificate read via OCR: please verify the values")

        fm = _FILENAME.search(filename)
        cm = _CONTRACT.search(text)
        policy = fm.group(1) if fm else (cm.group(1) if cm else None)
        if not policy:
            raise ValueError("AXA certificate: contract number not found")

        snaps: dict[tuple[date, str], ParsedSnapshot] = {}

        def add(d: date, v: Decimal, kind: str) -> None:
            snaps[(d, kind)] = ParsedSnapshot(date=d, value_native=v, currency="CHF", value_chf=v, kind=kind)

        for m in _ASSETS.finditer(text):
            add(parse_date(m.group(1)), _total(m.group(2)), "actual")
        if not any(k == "actual" for _, k in snaps):
            for m in _VESTED.finditer(text):  # same amount as the retirement assets in practice
                add(parse_date(m.group(1)), _total(m.group(2)), "actual")
            if snaps:
                warnings.append("retirement assets not found, used vested benefits instead")
        if not snaps:
            raise ValueError("AXA certificate: no retirement assets found")

        proj_value: Decimal | None = None
        proj_date: date | None = None
        if m := _PROJ_NEW.search(text):
            proj_value = _total(m.group(1))
        elif m := _PROJ_OLD.search(text):
            proj_value, proj_date = parse_money(m.group(2)), parse_date(m.group(1))
        if proj_value is not None:
            if proj_date is None:
                if r := _RET_DATE.search(text):
                    proj_date = parse_date(r.group(1) or r.group(2))
                elif b := _BIRTH.search(text):
                    bd = parse_date(b.group(1))
                    proj_date = date(bd.year + 65, bd.month, min(bd.day, 28))
            if proj_date is not None:
                add(proj_date, proj_value, "projection")
            else:
                warnings.append("projected retirement capital found but no retirement date: projection skipped")

        e = _EMPLOYER.search(text)
        name = f"AXA BVG {e.group(1).strip()}" if e else "AXA BVG"
        acc = ParsedAccount(provider=PROVIDER, external_ref=policy, name=name, currency="CHF", pillar="2", liquid=False,
                            snapshots=sorted(snaps.values(), key=lambda s: (s.kind, s.date)))
        return ImportResult(provider=PROVIDER, accounts=[acc], warnings=warnings)


register(AxaPensionCertificatePdfImporter())
