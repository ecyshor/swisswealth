from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app import db
from app.models import Account, AccountOwner, Person, Snapshot
from app.services.monthly import rebuild_monthly

os.environ.setdefault("SWISSWEALTH_DISABLE_SCHEDULER", "1")


@pytest.fixture()
def session(tmp_path, monkeypatch) -> Iterator[Session]:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SECRET_KEY", raising=False)
    db.init_engine()
    with db.SessionLocal() as s:
        yield s


def add_person(s: Session, name: str, color: str = "#2563eb") -> Person:
    p = Person(name=name, color=color)
    s.add(p)
    s.flush()
    return p


def add_account(s: Session, name: str, owners: dict[int, str], **kw) -> Account:
    a = Account(name=name, **{"provider": "other", "pillar": "free", "liquid": True, **kw})
    s.add(a)
    s.flush()
    for pid, share in owners.items():
        s.add(AccountOwner(account_id=a.id, person_id=pid, share=Decimal(share)))
    s.flush()
    return a


def add_snap(s: Session, acc: Account, d: date, v: str, source: str = "manual", import_id=None) -> Snapshot:
    snap = Snapshot(account_id=acc.id, date=d, value_native=Decimal(v), value_chf=Decimal(v), source=source,
                    import_id=import_id)
    s.add(snap)
    s.flush()
    return snap


@pytest.fixture()
def seeded(session):
    a = add_person(session, "Alice", "#2563eb")
    b = add_person(session, "Bob", "#16a34a")
    sole_a = add_account(session, "A cash", {a.id: "1"})
    sole_b = add_account(session, "B 3a", {b.id: "1"}, pillar="3a", liquid=False)
    joint = add_account(session, "Joint", {a.id: "0.5", b.id: "0.5"})
    for acc, vals in ((sole_a, ["1000", "1500"]), (sole_b, ["2000", "2200"]), (joint, ["4000", "4400"])):
        add_snap(session, acc, date(2024, 1, 31), vals[0])
        add_snap(session, acc, date(2024, 6, 30), vals[1])
    session.commit()
    rebuild_monthly(session, today=date(2024, 8, 15))
    return {"a": a, "b": b, "sole_a": sole_a, "sole_b": sole_b, "joint": joint}
