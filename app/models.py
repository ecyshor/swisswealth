from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    select,
)
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from app.db import Base

MONEY = Numeric(18, 4, asdecimal=True)


class Person(Base):
    __tablename__ = "person"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    color: Mapped[str] = mapped_column(String(20), default="#3b82f6")
    birth_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ibkr_token_enc: Mapped[str | None] = mapped_column(String, nullable=True)
    ibkr_query_id: Mapped[str | None] = mapped_column(String(50), nullable=True)


class Account(Base):
    __tablename__ = "account"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(30), default="other")  # ibkr|viac|postfinance|neon|axa|swisslife|other
    name: Mapped[str] = mapped_column(String(200))
    currency: Mapped[str] = mapped_column(String(3), default="CHF")
    pillar: Mapped[str] = mapped_column(String(10), default="free")  # free|3a|2|vested|liability (negative values)
    liquid: Mapped[bool] = mapped_column(Boolean, default=True)
    external_ref: Mapped[str | None] = mapped_column(String(100), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    asset_class: Mapped[str] = mapped_column(String(16), default="", server_default="")  # ""=auto|cash|securities|pension

    owners: Mapped[list[AccountOwner]] = relationship(
        back_populates="account", cascade="all, delete-orphan", lazy="selectin"
    )


class AccountOwner(Base):
    __tablename__ = "account_owner"
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id", ondelete="CASCADE"), primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id", ondelete="CASCADE"), primary_key=True)
    share: Mapped[Decimal] = mapped_column(Numeric(7, 6, asdecimal=True), default=Decimal("1"))

    account: Mapped[Account] = relationship(back_populates="owners")


def validate_shares(shares: list[Decimal]) -> bool:
    """True if shares are all positive and sum to 1 (+-0.0001)."""
    if not shares or any(s <= 0 for s in shares):
        return False
    return abs(sum(shares, Decimal(0)) - 1) <= Decimal("0.0001")


class Import(Base):
    __tablename__ = "import"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    filename: Mapped[str] = mapped_column(String(300))
    provider: Mapped[str | None] = mapped_column(String(30), nullable=True)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    status: Mapped[str] = mapped_column(String(20), default="preview")  # preview|confirmed|failed
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    stored_path: Mapped[str | None] = mapped_column(String, nullable=True)


class Snapshot(Base):
    __tablename__ = "snapshot"
    __table_args__ = (UniqueConstraint("account_id", "date", "kind"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id", ondelete="CASCADE"), index=True)
    date: Mapped[date] = mapped_column(Date)
    value_native: Mapped[Decimal] = mapped_column(MONEY)
    value_chf: Mapped[Decimal] = mapped_column(MONEY)
    source: Mapped[str] = mapped_column(String(20), default="manual")  # ibkr_api|upload|manual
    kind: Mapped[str] = mapped_column(String(20), default="actual")  # actual|projection
    cash_chf: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)  # cash part of the value (IBKR)
    import_id: Mapped[int | None] = mapped_column(ForeignKey("import.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    positions: Mapped[list[Position]] = relationship(cascade="all, delete-orphan")


class Position(Base):
    __tablename__ = "position"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("snapshot.id", ondelete="CASCADE"), index=True)
    symbol: Mapped[str | None] = mapped_column(String(50), nullable=True)
    isin: Mapped[str | None] = mapped_column(String(20), nullable=True)
    name: Mapped[str] = mapped_column(String(300))
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(24, 8, asdecimal=True), nullable=True)
    value_native: Mapped[Decimal] = mapped_column(MONEY)
    currency: Mapped[str] = mapped_column(String(3), default="CHF")
    value_chf: Mapped[Decimal] = mapped_column(MONEY)


class Transaction(Base):
    __tablename__ = "transaction"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id", ondelete="CASCADE"), index=True)
    date: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(MONEY)
    currency: Mapped[str] = mapped_column(String(3), default="CHF")
    description: Mapped[str] = mapped_column(String, default="")
    balance_after: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    kind: Mapped[str] = mapped_column(String(16), default="", server_default="")  # "flow" = deposit/withdrawal
    import_id: Mapped[int | None] = mapped_column(ForeignKey("import.id"), nullable=True)
    dedup_key: Mapped[str] = mapped_column(String(40), unique=True)


class FxRate(Base):
    __tablename__ = "fx_rate"
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    ccy: Mapped[str] = mapped_column(String(3), primary_key=True)
    rate_to_chf: Mapped[Decimal] = mapped_column(Numeric(18, 8, asdecimal=True))


class MonthlyValue(Base):
    __tablename__ = "monthly_value"
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id", ondelete="CASCADE"), primary_key=True)
    month: Mapped[date] = mapped_column(Date, primary_key=True)  # first of month
    value_chf: Mapped[Decimal] = mapped_column(MONEY)
    cash_chf: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)  # None = unknown
    estimated: Mapped[bool] = mapped_column(Boolean, default=False)
    source_note: Mapped[str] = mapped_column(String, default="")


def to_chf(session: Session, amount: Decimal, ccy: str, on: date) -> Decimal:
    """Convert using the nearest earlier FxRate (falls back to earliest later rate). CHF -> 1."""
    ccy = ccy.upper()
    if ccy == "CHF":
        return Decimal(amount)
    row = session.execute(
        select(FxRate).where(FxRate.ccy == ccy, FxRate.date <= on).order_by(FxRate.date.desc()).limit(1)
    ).scalar_one_or_none()
    if row is None:
        row = session.execute(
            select(FxRate).where(FxRate.ccy == ccy).order_by(FxRate.date.asc()).limit(1)
        ).scalar_one_or_none()
    if row is None:
        raise ValueError(f"no FX rate for {ccy}")
    return (Decimal(amount) * row.rate_to_chf).quantize(Decimal("0.0001"))
