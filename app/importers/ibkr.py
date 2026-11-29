"""Interactive Brokers Activity Flex Query (XML) importer.

The daily EquitySummaryInBase NAV is the source of truth; open positions are attached to the
snapshot on the statement's last date. Conversion rates feed the FX table.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from lxml import etree

from app.importers.base import (
    ImportResult,
    ParsedAccount,
    ParsedPosition,
    ParsedSnapshot,
    ParsedTransaction,
    register,
)


def _date(s: str | None) -> date | None:
    s = (s or "").strip()
    if not s:
        return None
    s = s.split(";")[0].split(",")[0].strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _dec(s: str | None) -> Decimal | None:
    try:
        return Decimal((s or "").strip())
    except InvalidOperation:
        return None


def _parse_xml(data: bytes) -> etree._Element:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
    return etree.fromstring(data, parser)


class IbkrFlexImporter:
    provider = "ibkr"

    def detect(self, filename: str, data: bytes) -> bool:
        head = data[:4096].lstrip(b"\xef\xbb\xbf").lstrip()
        return head.startswith(b"<") and b"<FlexQueryResponse" in head

    def parse(self, filename: str, data: bytes) -> ImportResult:
        root = _parse_xml(data)
        if etree.QName(root).localname != "FlexQueryResponse":
            raise ValueError("not a FlexQueryResponse document")
        warnings: list[str] = []
        accounts: dict[str, ParsedAccount] = {}
        fx: dict[tuple[date, str], Decimal] = {}

        for st in root.iter("FlexStatement"):
            acc_id = st.get("accountId") or ""
            if not acc_id:
                warnings.append("FlexStatement without accountId skipped")
                continue
            to_date = _date(st.get("toDate"))
            rows = st.findall("./EquitySummaryInBase/EquitySummaryByReportDateInBase")
            base = next((r.get("currency") for r in rows if r.get("currency")), None) or "CHF"
            base = base.upper()
            acc = accounts.get(acc_id)
            if acc is None:
                acc = accounts[acc_id] = ParsedAccount(
                    provider="ibkr", external_ref=acc_id, name=f"IBKR {acc_id[-4:]}", currency=base,
                    pillar="free", liquid=True,
                )
            by_date: dict[date, ParsedSnapshot] = {s.date: s for s in acc.snapshots}
            for r in rows:
                d, total = _date(r.get("reportDate")), _dec(r.get("total"))
                if d is None or total is None:
                    warnings.append(f"{acc_id}: skipped summary row with invalid date/total")
                    continue
                cash = _dec(r.get("cash"))
                by_date[d] = ParsedSnapshot(
                    date=d, value_native=total, currency=base, value_chf=total if base == "CHF" else None,
                    cash_native=cash, cash_chf=cash if base == "CHF" else None,
                )

            positions = self._positions(st, acc_id, warnings)
            if positions and by_date:
                pos_date = to_date
                if pos_date is None or pos_date not in by_date:
                    cands = [d for d in by_date if to_date is None or d <= to_date]
                    pos_date = max(cands) if cands else max(by_date)
                by_date[pos_date].positions = positions
            acc.snapshots = [by_date[d] for d in sorted(by_date)]
            self._flows(st, acc, base, warnings)

            for cr in st.iter("ConversionRate"):
                d, rate = _date(cr.get("reportDate")), _dec(cr.get("rate"))
                frm, to = (cr.get("fromCurrency") or "").upper(), (cr.get("toCurrency") or "").upper()
                if d and rate and to == "CHF" and frm and frm != "CHF":
                    fx[(d, frm)] = rate

        fx_rates = [(d, c, r) for (d, c), r in sorted(fx.items())]
        return ImportResult(provider="ibkr", accounts=list(accounts.values()), fx_rates=fx_rates, warnings=warnings)

    @staticmethod
    def _flows(st: etree._Element, acc: ParsedAccount, base: str, warnings: list[str]) -> None:
        """Deposits/withdrawals (external money movements) as kind="flow" transactions.

        Other cash transaction types (dividends, taxes, interest, fees) are part of the investment result.
        """
        elems = [
            e for e in st.findall("./CashTransactions/CashTransaction")
            if (e.get("type") or "").strip().lower() == "deposits/withdrawals"
        ]
        detail = [e for e in elems if (e.get("levelOfDetail") or "DETAIL").upper() != "SUMMARY"]
        seen_ids = {t.external_id for t in acc.transactions if t.external_id}
        for e in detail or elems:
            tid = (e.get("transactionID") or "").strip() or None
            if tid and tid in seen_ids:
                continue
            d = _date(e.get("dateTime")) or _date(e.get("reportDate")) or _date(e.get("settleDate"))
            amount = _dec(e.get("amount"))
            if d is None or amount is None:
                warnings.append(f"{acc.external_ref}: skipped deposit/withdrawal row with invalid date/amount")
                continue
            ccy = (e.get("currency") or base).upper()
            fx = _dec(e.get("fxRateToBase"))
            if fx is not None and fx > 0:
                amount, ccy = (amount * fx).quantize(Decimal("0.0001")), base
            # no fxRateToBase: keep the native currency, the pipeline converts with the FX table
            if tid:
                seen_ids.add(tid)
            desc = (e.get("description") or "").strip() or ("Deposit" if amount >= 0 else "Withdrawal")
            acc.transactions.append(
                ParsedTransaction(date=d, amount=amount, currency=ccy, description=desc, kind="flow", external_id=tid)
            )

    @staticmethod
    def _positions(st: etree._Element, acc_id: str, warnings: list[str]) -> list[ParsedPosition]:
        elems = st.findall("./OpenPositions/OpenPosition")
        summary = [e for e in elems if (e.get("levelOfDetail") or "SUMMARY").upper() == "SUMMARY"]
        out: list[ParsedPosition] = []
        for e in summary or elems:
            value = _dec(e.get("positionValue"))
            if value is None:
                warnings.append(f"{acc_id}: position {e.get('symbol')} skipped (no positionValue)")
                continue
            ccy = (e.get("currency") or "CHF").upper()
            out.append(
                ParsedPosition(
                    symbol=e.get("symbol") or None,
                    isin=e.get("isin") or e.get("securityID") or None,
                    name=e.get("description") or e.get("symbol") or "?",
                    quantity=_dec(e.get("position")),
                    value_native=value,
                    currency=ccy,
                )
            )
        return out


register(IbkrFlexImporter())
