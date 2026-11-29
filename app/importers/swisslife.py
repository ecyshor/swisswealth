"""Swiss Life Sammelstiftung BVG pension certificate (Vorsorgeausweis), German, text-layer PDFs.

Two layouts exist: the old "Persönlicher Vorsorgeausweis" (amounts like `12'345.67`) and the new "Vorsorgeausweis <name>"
(amounts like `12 345.67`). Per certificate every "Altersguthaben am <date>" row (the existing balance plus the
projected balance at the end of the year) becomes an actual snapshot with the Total column as value (same semantics as
AXA: retirement assets), and every "Im Alter NN am <date>" row becomes a projection (capital column). Customer portal
downloads may be "Couvert" bundles with several documents, possibly several certificates: all of them are read.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from app.importers.base import ImportResult, ParsedAccount, ParsedSnapshot, register
from app.importers.pdfutil import is_pdf, parse_date, parse_money, pdf_pages

PROVIDER = "swisslife"
DATE = r"\d{1,2}\.\d{1,2}\.\d{4}"
# 12'345.67  12 345.67  345.67  (thousands separated by apostrophe or (non-breaking) space)
_AMOUNT = r"\d{1,3}(?:['’  ]\d{3})*\.\d{2}"
_AMOUNTS = re.compile(rf"(?<![\d.'’])({_AMOUNT})(?!\d)")

_ASSETS = re.compile(rf"Altersguthaben am\s+({DATE})([^\n]*)", re.I)
_PROJ = re.compile(rf"Im Alter\s+(\d{{2}})\s+am\s+({DATE})([^\n]*)", re.I)
_CONTRACT = re.compile(r"Vertrag(?:/Vorsorgeart)?\s+([0-9A-Z]*\d[0-9A-Z]*)\b")


def _amounts(tail: str) -> list[Decimal]:
    return [parse_money(a.replace(" ", " ")) for a in _AMOUNTS.findall(tail)]


def _is_swisslife_text(text: str) -> bool:
    return "swiss life" in text.lower() and "vorsorgeausweis" in text.lower()


class SwissLifePensionCertificatePdfImporter:
    provider = PROVIDER

    def detect(self, filename: str, data: bytes) -> bool:
        if not filename.lower().endswith(".pdf") or not is_pdf(data):
            return False
        try:
            return _is_swisslife_text("\n".join(pdf_pages(data, 8)))
        except Exception:
            return False

    def parse(self, filename: str, data: bytes) -> ImportResult:
        pages = pdf_pages(data)
        if not any(p.strip() for p in pages):
            raise ValueError("Swiss Life certificate: no text layer found")
        text = "\n".join(pages)
        fallback = _CONTRACT.search(text)
        warnings: list[str] = []
        snaps: dict[str, dict[tuple[date, str], ParsedSnapshot]] = {}

        for page in pages:
            assets = [m for m in _ASSETS.finditer(page) if _amounts(m.group(2))]
            projs = [m for m in _PROJ.finditer(page) if _amounts(m.group(3))]
            if not assets and not projs:
                continue
            cm = _CONTRACT.search(page) or fallback
            if not cm:
                raise ValueError("Swiss Life certificate: contract number not found")
            bucket = snaps.setdefault(cm.group(1), {})

            def add(d: date, v: Decimal, kind: str, bucket=bucket) -> None:
                bucket[(d, kind)] = ParsedSnapshot(date=d, value_native=v, currency="CHF", value_chf=v, kind=kind)

            for m in assets:  # some rows are the balance projected to a later date (e.g. next 01.01)
                d = parse_date(m.group(1))
                add(d, _amounts(m.group(2))[-1], "actual" if d <= date.today() else "projection")
            for m in projs:
                add(parse_date(m.group(2)), _amounts(m.group(3))[0], "projection")

        if not any(k == "actual" for b in snaps.values() for _, k in b):
            raise ValueError("Swiss Life certificate: no retirement assets found")
        accounts = [
            ParsedAccount(provider=PROVIDER, external_ref=ref, name="Swiss Life BVG", currency="CHF", pillar="2",
                          liquid=False, snapshots=sorted(b.values(), key=lambda s: (s.kind, s.date)))
            for ref, b in snaps.items()
        ]
        return ImportResult(provider=PROVIDER, accounts=accounts, warnings=warnings)


register(SwissLifePensionCertificatePdfImporter())
