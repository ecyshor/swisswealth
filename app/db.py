from __future__ import annotations

from collections.abc import Iterator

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
    if "transaction" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("transaction")}
        if "kind" not in cols:
            with engine.begin() as conn:
                conn.execute(text('ALTER TABLE "transaction" ADD COLUMN kind VARCHAR(16) NOT NULL DEFAULT \'\''))


def get_engine() -> Engine:
    if _engine is None:
        init_engine()
    assert _engine is not None
    return _engine


def get_session() -> Iterator[Session]:
    get_engine()
    with SessionLocal() as session:
        yield session
