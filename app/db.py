from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app import config


class Base(DeclarativeBase):
    pass


_engine: Engine | None = None
SessionLocal: sessionmaker[Session] = sessionmaker(autoflush=False, expire_on_commit=False)


def make_engine(url: str) -> Engine:
    engine = create_engine(url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _rec):  # pragma: no cover
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    return engine


def init_engine(url: str | None = None) -> Engine:
    """(Re)bind the global engine/sessionmaker and create all tables."""
    global _engine
    from app import models  # noqa: F401  (register tables)

    _engine = make_engine(url or config.db_url())
    SessionLocal.configure(bind=_engine)
    Base.metadata.create_all(_engine)
    migrate(_engine)
    return _engine


def migrate(engine: Engine) -> None:
    """Idempotent in-place schema upgrades for databases created by older versions."""
    insp = inspect(engine)
    for table, col, ddl in (
        ("account", "asset_class", "VARCHAR(16) NOT NULL DEFAULT ''"),
        ("snapshot", "cash_chf", "NUMERIC(18, 4)"),
        ("monthly_value", "cash_chf", "NUMERIC(18, 4)"),
    ):
        if table in insp.get_table_names() and col not in {c["name"] for c in insp.get_columns(table)}:
            with engine.begin() as conn:
                conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN {col} {ddl}'))
    if "transaction" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("transaction")}
        if "kind" not in cols:
            with engine.begin() as conn:
                conn.execute(text('ALTER TABLE "transaction" ADD COLUMN kind VARCHAR(16) NOT NULL DEFAULT \'\''))
        _rekey_viac_flows(engine)


def _rekey_viac_flows(engine: Engine) -> None:
    """VIAC deposits were first keyed by their reference number, which is per portfolio, not per deposit."""
    from app.importers.base import ParsedTransaction
    from app.services.imports import dedup_keys

    q = text('SELECT t.id, t.account_id, t.date, t.amount, t.description, t.dedup_key FROM "transaction" t '
             "JOIN account a ON a.id = t.account_id WHERE t.kind = 'flow' AND a.provider = 'viac'")
    with engine.begin() as conn:
        for tid, acc, day, amount, desc, key in conn.execute(q).all():
            day = date.fromisoformat(str(day))
            pt = ParsedTransaction(date=day, amount=Decimal(str(amount)), currency="CHF", description=desc, kind="flow")
            new = dedup_keys(acc, [pt])[0]
            if new != key:
                conn.execute(text('UPDATE "transaction" SET dedup_key = :k WHERE id = :i'), {"k": new, "i": tid})


def get_engine() -> Engine:
    if _engine is None:
        init_engine()
    assert _engine is not None
    return _engine


def get_session() -> Iterator[Session]:
    get_engine()
    with SessionLocal() as session:
        yield session
