"""VIAC (Terzo Vorsorgestiftung der WIR Bank) pillar 3a PDFs.

* Reporting (half-yearly / yearly portfolio report): one snapshot per portfolio at the reporting date, with positions.
* Deposit confirmation: one external deposit (Transaction.kind="flow") for the portfolio, no snapshot. Flows never
  drive the monthly series (monthly.py ignores them for balances, it only adds them to the estimate between
  reportings), so emitting them is safe and lets the app split deposits from market gain.
* Tax certificate: contributions only, no balance. Reported as informational warnings and produces no accounts.
"""

from __future__ import annotations

import re
from decimal import Decimal

from app.importers.base import (
    ImportResult,
    ParsedAccount,
    ParsedPosition,
    ParsedSnapshot,
    ParsedTransaction,
    register,
)
from app.importers.pdfutil import MONEY, is_pdf, parse_date, parse_money, pdf_pages

PROVIDER = "viac"
PORTFOLIO_NO = r"\d\.\d{3}\.\d{3}\.\d{3}\.\d{2}"
DATE = r"\d{1,2}\.\d{1,2}\.\d{4}"
_QUOTE_O, _QUOTE_C = "\"“«„", "\"”»“"

_REPORT_DATE = re.compile(rf"Reporting\s+(?:as of|per|au|zum)\s+({DATE})|Reporting date\s+({DATE})", re.I)
_PF_NAME = re.compile(rf"Portfolio\s+({PORTFOLIO_NO})\s+[{_QUOTE_O}]([^{_QUOTE_C}]+)[{_QUOTE_C}]")
_OVERVIEW_ROW = re.compile(rf"^({PORTFOLIO_NO})\s+(.+?)\s+({MONEY})\s+({MONEY})%\s+({MONEY})\s+({MONEY})\s*$")
_SEC_HEADER = re.compile(rf"Securities overview\s+[{_QUOTE_O}]([^{_QUOTE_C}]+)[{_QUOTE_C}]")
_POSITION = re.compile(
    rf"(?:^|\s)(?P<fx>[A-Z]{{3}})\s+(?P<qty>{MONEY})\s+(?P<name>.+?)\s+(?P<isin>[A-Z]{{2}}[A-Z0-9]{{9}}\d)\s+"
    rf"{MONEY}\s+{MONEY}\s+{MONEY}%\s+{MONEY}%\s+(?P<value>{MONEY})\s*$"
)
_LIQUIDITY = re.compile(
    rf"^(?P<name>3a Account)\s+(?P<fx>[A-Z]{{3}})\s+(?P<qty>{MONEY})\s+.*?\s+{MONEY}%\s+(?P<value>{MONEY})\s*$"
)


def _text(data: bytes, max_pages: int | None = None) -> str:
    return "\n".join(pdf_pages(data, max_pages))


def _is_viac(text: str) -> bool:
    return "viac.ch" in text.lower()


class ViacReportingPdfImporter:
    provider = PROVIDER

    def detect(self, filename: str, data: bytes) -> bool:
        if not filename.lower().endswith(".pdf") or not is_pdf(data):
            return False
        try:
            t = _text(data, 2)
        except Exception:
            return False
        return _is_viac(t) and bool(_REPORT_DATE.search(t)) and "Bescheinigung" not in t

    def parse(self, filename: str, data: bytes) -> ImportResult:
        pages = pdf_pages(data)
        full = "\n".join(pages)
        m = _REPORT_DATE.search(full)
        if not m:
            raise ValueError("VIAC reporting: reporting date not found")
        ref_date = parse_date(m.group(1) or m.group(2))
        names = {num: name.strip() for num, name in _PF_NAME.findall(full)}
        by_name = {n: num for num, n in names.items()}

        balances: dict[str, Decimal] = {}
        for line in full.splitlines():
            r = _OVERVIEW_ROW.match(line.strip())
            if r and r.group(1) not in balances:
                balances[r.group(1)] = parse_money(r.group(6))
        if not balances:
            raise ValueError("VIAC reporting: portfolio overview not found")

        positions: dict[str, list[ParsedPosition]] = {}
        for page in pages:
            h = _SEC_HEADER.search(page)
            num = by_name.get(h.group(1).strip()) if h else None
            if num is None:
                continue
            for line in page.splitlines():
                line = line.strip()
                p = _POSITION.search(line)
                if p:
                    positions.setdefault(num, []).append(ParsedPosition(
                        symbol=None, isin=p["isin"], name=p["name"].strip(), quantity=parse_money(p["qty"]),
                        value_native=parse_money(p["value"]), currency="CHF"))
                    continue
                q = _LIQUIDITY.match(line)
                if q:
                    positions.setdefault(num, []).append(ParsedPosition(
                        symbol=None, isin=None, name=q["name"], quantity=parse_money(q["qty"]),
                        value_native=parse_money(q["value"]), currency=q["fx"]))

        warnings: list[str] = []
        accounts: list[ParsedAccount] = []
        for num, bal in balances.items():
            pos = positions.get(num, [])
            if pos and abs(sum(p.value_native for p in pos) - bal) > Decimal("2"):
                warnings.append(f"{num}: positions do not add up to the portfolio balance (parsed {len(pos)} positions)")
            name = names.get(num)
            accounts.append(ParsedAccount(
                provider=PROVIDER, external_ref=num, name=f"VIAC {name}" if name else f"VIAC {num}",
                currency="CHF", pillar="3a", liquid=False,
                snapshots=[ParsedSnapshot(date=ref_date, value_native=bal, currency="CHF", value_chf=bal, positions=pos)],
            ))
        return ImportResult(provider=PROVIDER, accounts=accounts, warnings=warnings)


class ViacTaxCertificatePdfImporter:
    provider = PROVIDER

    def detect(self, filename: str, data: bytes) -> bool:
        if not filename.lower().endswith(".pdf") or not is_pdf(data):
            return False
        try:
            t = _text(data, 1)
        except Exception:
            return False
        return _is_viac(t) and "Art. 81 Abs. 3 BVG" in t

    def parse(self, filename: str, data: bytes) -> ImportResult:
        text = _text(data)
        year = None
        if m := re.search(r"Tax certificate_(\d{4})_", filename):
            year = m.group(1)
        elif m := re.search(r"Ann[ée]e\s+(20\d\d)", text):
            year = m.group(1)
        warnings = []
        for line in text.splitlines():
            r = re.match(rf"^({PORTFOLIO_NO})(?:\s+(20\d\d))?\s+({MONEY})\s*$", line.strip())
            if r:
                y = r.group(2) or year or "?"
                warnings.append(
                    f"VIAC tax certificate {y}: 3a contribution CHF {parse_money(r.group(3))} to portfolio {r.group(1)} "
                    "(informational, the certificate contains no balance)")
        if not warnings:
            warnings.append("VIAC tax certificate: no 3a contribution found")
        return ImportResult(provider=PROVIDER, accounts=[], warnings=warnings)


class ViacDepositPdfImporter:
    provider = PROVIDER

    def detect(self, filename: str, data: bytes) -> bool:
        if not filename.lower().endswith(".pdf") or not is_pdf(data):
            return False
        try:
            t = _text(data, 1)
        except Exception:
            return False
        return _is_viac(t) and bool(re.search(r"Deposit 3a|Einzahlung 3a", t)) and bool(re.search(r"Credit:|Gutschrift:", t))

    def parse(self, filename: str, data: bytes) -> ImportResult:
        text = _text(data)
        pf = re.search(rf"Portfolio\s+({PORTFOLIO_NO})", text)
        cr = re.search(rf"(?:Credit|Gutschrift):\s*(?:Value date|Valuta)\s+({DATE})\s+CHF\s+({MONEY})", text)
        if not cr:
            raise ValueError("VIAC deposit confirmation: credit line not found")
        day, amount = parse_date(cr.group(1)), parse_money(cr.group(2))
        if pf is None:
            msg = (f"VIAC deposit confirmation: CHF {amount} on {day}: portfolio number not found, nothing imported "
                   "(the next reporting carries the value)")
            return ImportResult(provider=PROVIDER, accounts=[], warnings=[msg])
        ref = re.search(r"(?:Reference number|Referenznummer)[ \t]*:?[ \t]*([\d ]*\d)", text)
        kind = re.search(r"(?:Payment type|Incoming payment from|Zahlungsart)[ \t]*:[ \t]*(?:Deposit[ \t]+)?(\w+)", text)
        desc = "Deposit 3a" + (f" {kind.group(1)}" if kind else "")
        tx = ParsedTransaction(
            date=day, amount=amount, currency="CHF", description=desc, kind="flow",
            external_id=("viac-" + ref.group(1).replace(" ", "")) if ref else None)
        acc = ParsedAccount(
            provider=PROVIDER, external_ref=pf.group(1), name=f"VIAC {pf.group(1)}", currency="CHF", pillar="3a",
            liquid=False, snapshots=[], transactions=[tx])
        return ImportResult(provider=PROVIDER, accounts=[acc])


register(ViacReportingPdfImporter())
register(ViacTaxCertificatePdfImporter())
register(ViacDepositPdfImporter())
