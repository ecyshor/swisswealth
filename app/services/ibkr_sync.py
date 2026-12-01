"""Fetch the IBKR Flex statement for a person and merge it into the database."""

from __future__ import annotations

import hashlib
import logging
import time
from collections import Counter
from datetime import date, timedelta

from sqlalchemy import select

from app import config, crypto, db
from app.importers.ibkr import IbkrFlexImporter
from app.models import Account, AccountOwner, Import, Person, Snapshot
from app.services import ibkr_client
from app.services.imports import merge_result

log = logging.getLogger(__name__)


NO_STATEMENT = {"1003"}  # "statement is not available" for the requested period
THROTTLED = "1018"  # too many requests for this token
WINDOW_DAYS = 365
PAUSE = 5.0  # seconds between history windows (IBKR throttles Flex requests)
RETRIES = 5


def _fetch_retrying(token: str, query_id: str, fd: date | None, td: date | None, sleep) -> bytes:
    delay = 10.0
    for attempt in range(RETRIES):
        try:
            return ibkr_client.fetch_statement(token, query_id, fd, td)
        except ibkr_client.IbkrError as e:
            if e.code != THROTTLED or attempt == RETRIES - 1:
                raise
            sleep(delay)
            delay *= 2
    raise AssertionError("unreachable")  # pragma: no cover


def _import_statement(session, person_id: int, data: bytes) -> Counter:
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
    return Counter(stats)


def _is_empty(data: bytes) -> bool:
    res = IbkrFlexImporter().parse("flex.xml", data)
    return not any(a.snapshots or a.transactions for a in res.accounts)


def _fmt(stats: Counter) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(stats.items())) or "no changes"


def sync_person(
    person_id: int, from_date: date | None = None, to_date: date | None = None, years: int | None = None,
    sleep=time.sleep,
) -> str:
    """Fetch + import for one person. Returns a short human-readable summary.

    With `years`, walk back from today in windows of at most 365 days (Flex limit) until that many years are
    covered or IBKR has no statement for a window. Imports are idempotent, so this can be re-run safely.
    """
    with db.SessionLocal() as session:
        person = session.get(Person, person_id)
        if person is None:
            raise ValueError("unknown person")
        if not person.ibkr_token_enc or not person.ibkr_query_id:
            raise ValueError("IBKR token / query id not configured")
        token = crypto.decrypt(person.ibkr_token_enc)
        query_id = person.ibkr_query_id

        if years:
            total: Counter = Counter()
            windows, end, misses = 0, date.today() - timedelta(days=1), 0
            reason = ""
            n_windows = max(1, int(years))
            for i in range(n_windows):
                start = end - timedelta(days=WINDOW_DAYS - 1)
                if i:
                    sleep(PAUSE)
                span = f"{start:%Y-%m-%d}-{end:%Y-%m-%d}"
                data = b""
                try:
                    data = _fetch_retrying(token, query_id, start, end, sleep)
                except ibkr_client.IbkrError as e:
                    if e.code not in NO_STATEMENT:
                        raise
                    miss = f"IBKR: no statement for {span} (code {e.code}: {e})"
                else:
                    miss = f"empty statement for {span}" if _is_empty(data) else ""
                if miss:
                    misses += 1
                    reason = miss
                    log.info("IBKR history person %s: %s", person_id, miss)
                    if misses >= 2:
                        break
                else:
                    misses = 0
                    total += _import_statement(session, person_id, data)
                    windows += 1
                end = start - timedelta(days=1)
            else:
                reason = f"covered {n_windows} year(s)"
            log.info("IBKR history person %s: stopped: %s", person_id, reason)
            return f"{windows} window(s) fetched, {_fmt(total)}; stopped: {reason}"

        if from_date is None and to_date is None:
            # incremental: if we have a newest snapshot, fetch from 30 days before it up to
            # min(yesterday, from_date + 365 days) to catch up one window per run without gaps.
            # IBKR has no statement for the current day.
            # If no snapshot exists, leave both None to use the query's default period.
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
                to_date = min(date.today() - timedelta(days=1), from_date + timedelta(days=365))
                # Ensure from_date <= to_date (edge case: newest snapshot is very recent)
                if from_date > to_date:
                    from_date = to_date

        data = ibkr_client.fetch_statement(token, query_id, from_date, to_date)
        return _fmt(_import_statement(session, person_id, data))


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
