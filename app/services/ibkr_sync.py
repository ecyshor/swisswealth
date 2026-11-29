"""Fetch the IBKR Flex statement for a person and merge it into the database."""

from __future__ import annotations

import hashlib
import logging
from datetime import date, timedelta

from sqlalchemy import select

from app import config, crypto, db
from app.importers.ibkr import IbkrFlexImporter
from app.models import Account, AccountOwner, Import, Person, Snapshot
from app.services import ibkr_client
from app.services.imports import merge_result

log = logging.getLogger(__name__)


def sync_person(person_id: int, from_date: date | None = None, to_date: date | None = None) -> str:
    """Fetch + import for one person. Returns a short human-readable summary."""
    with db.SessionLocal() as session:
        person = session.get(Person, person_id)
        if person is None:
            raise ValueError("unknown person")
        if not person.ibkr_token_enc or not person.ibkr_query_id:
            raise ValueError("IBKR token / query id not configured")
        token = crypto.decrypt(person.ibkr_token_enc)
        query_id = person.ibkr_query_id

        if from_date is None and to_date is None:
            # incremental: re-fetch from 30 days before the newest stored API snapshot of this person
            newest = session.execute(
                select(Snapshot.date)
                .join(Account, Account.id == Snapshot.account_id)
                .join(AccountOwner, AccountOwner.account_id == Account.id)
                .where(Account.provider == "ibkr", AccountOwner.person_id == person_id, Snapshot.source == "ibkr_api")
                .order_by(Snapshot.date.desc())
                .limit(1)
            ).scalar_one_or_none()
            if newest is not None:
                from_date = newest - timedelta(days=30)

        data = ibkr_client.fetch_statement(token, query_id, from_date, to_date)
        result = IbkrFlexImporter().parse("flex.xml", data)

        sha = hashlib.sha256(data).hexdigest()
        imp = session.execute(select(Import).where(Import.sha256 == sha)).scalar_one_or_none()
        if imp is None:
            path = config.uploads_dir() / sha
            path.write_bytes(data)
            imp = Import(
                sha256=sha, filename=f"ibkr_flex_{date.today():%Y%m%d}.xml", provider="ibkr",
                stored_path=str(path), status="preview",
            )
            session.add(imp)
            session.flush()

        mapping: dict[int, object] = {}
        for i, pa in enumerate(result.accounts):
            existing = (
                session.execute(select(Account).where(Account.provider == "ibkr", Account.external_ref == pa.external_ref))
                .scalars()
                .first()
            )
            mapping[i] = existing.id if existing else {"account_id": "new", "owners": {person_id: 1}}
        try:
            stats = merge_result(session, result, mapping, imp, source="ibkr_api")
        except Exception:
            session.rollback()
            raise
        imp.status, imp.error = "confirmed", None
        session.commit()
    return ", ".join(f"{k}={v}" for k, v in sorted(stats.items())) or "no changes"


def sync_all() -> None:
    """Scheduled job: sync every person that has a token configured. Never raises."""
    try:
        with db.SessionLocal() as session:
            ids = list(session.execute(select(Person.id).where(Person.ibkr_token_enc.is_not(None))).scalars())
    except Exception:
        log.exception("IBKR scheduled sync: could not list persons")
        return
    for pid in ids:
        try:
            log.info("IBKR sync person %s: %s", pid, sync_person(pid))
        except Exception:
            log.exception("IBKR sync failed for person %s", pid)
