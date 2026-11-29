"""Importer contract. Providers implement `Importer` and call `register()`."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Protocol


@dataclass
class ParsedPosition:
    symbol: str | None
    isin: str | None
    name: str
    quantity: Decimal | None
    value_native: Decimal
    currency: str


@dataclass
class ParsedSnapshot:
    date: date
    value_native: Decimal
    currency: str = "CHF"
    value_chf: Decimal | None = None  # if None, pipeline converts via FxRate
    kind: str = "actual"  # or "projection"
    cash_native: Decimal | None = None  # cash part of the value, if the provider reports it
    cash_chf: Decimal | None = None  # if None (and cash_native set), pipeline converts via FxRate
    positions: list[ParsedPosition] = field(default_factory=list)


@dataclass
class ParsedTransaction:
    date: date
    amount: Decimal
    currency: str
    description: str
    balance_after: Decimal | None = None
    kind: str = ""  # "flow" = external money movement (deposit > 0 / withdrawal < 0)
    external_id: str | None = None  # provider transaction id, used for stable dedup


@dataclass
class ParsedAccount:
    """One file may contain several accounts (e.g. VIAC 2 portfolios, IBKR multi)."""

    provider: str
    external_ref: str | None
    name: str
    currency: str
    pillar: str
    liquid: bool
    snapshots: list[ParsedSnapshot] = field(default_factory=list)
    transactions: list[ParsedTransaction] = field(default_factory=list)


@dataclass
class ImportResult:
    provider: str
    accounts: list[ParsedAccount]
    fx_rates: list[tuple[date, str, Decimal]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class Importer(Protocol):
    provider: str

    def detect(self, filename: str, data: bytes) -> bool: ...

    def parse(self, filename: str, data: bytes) -> ImportResult: ...


REGISTRY: list[Importer] = []


def register(imp: Importer) -> Importer:
    if not any(type(i) is type(imp) for i in REGISTRY):
        REGISTRY.append(imp)
    return imp


def detect(filename: str, data: bytes) -> list[Importer]:
    return [i for i in REGISTRY if i.detect(filename, data)]
