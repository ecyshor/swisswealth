"""Reference importer: CSV with columns date,account,value,currency (ISO dates)."""

from __future__ import annotations

import csv
import io
from datetime import date
from decimal import Decimal, InvalidOperation

from app.importers.base import ImportResult, ParsedAccount, ParsedSnapshot

REQUIRED = {"date", "account", "value", "currency"}


def _rows(data: bytes) -> tuple[set[str], list[dict[str, str]]]:
    text = data.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    fields = {(f or "").strip().lower() for f in (reader.fieldnames or [])}
    rows = [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items()} for r in reader]
    return fields, rows


class GenericCsvImporter:
    provider = "other"

    def detect(self, filename: str, data: bytes) -> bool:
        if not filename.lower().endswith(".csv"):
            return False
        try:
            fields, _ = _rows(data[:4096] if len(data) > 4096 else data)
        except Exception:
            return False
        return REQUIRED <= fields

    def parse(self, filename: str, data: bytes) -> ImportResult:
        _, rows = _rows(data)
        accounts: dict[str, ParsedAccount] = {}
        warnings: list[str] = []
        for n, row in enumerate(rows, start=2):
            try:
                d = date.fromisoformat(row["date"])
                v = Decimal(row["value"].replace("'", ""))
            except (ValueError, InvalidOperation, KeyError):
                warnings.append(f"line {n}: skipped (invalid date/value)")
                continue
            name = row["account"]
            ccy = (row["currency"] or "CHF").upper()
            acc = accounts.get(name)
            if acc is None:
                acc = accounts[name] = ParsedAccount(
                    provider="other",
                    external_ref=name,
                    name=name,
                    currency=ccy,
                    pillar="free",
                    liquid=True,
                    snapshots=[],
                    transactions=[],
                )
            acc.snapshots.append(ParsedSnapshot(date=d, value_native=v, currency=ccy))
        return ImportResult(provider="other", accounts=list(accounts.values()), warnings=warnings)
