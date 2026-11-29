"""Upload -> detect -> preview -> confirm/merge pipeline."""

from __future__ import annotations

import hashlib
import io
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import config
from app import importers as importer_registry
from app.importers.base import ImportResult, ParsedAccount, ParsedSnapshot, ParsedTransaction
from app.models import (
    Account,
    AccountOwner,
    FxRate,
    Import,
    Position,
    Snapshot,
    Transaction,
    to_chf,
    validate_shares,
)
from app.services.monthly import rebuild_monthly

Q = Decimal("0.0001")


@dataclass
class AccountPreview:
    index: int
    parsed: ParsedAccount
    candidates: list[Account]
    suggested_id: int | None
    snap_new: int = 0
    snap_changed: int = 0
    snap_unchanged: int = 0
    snap_skipped: int = 0
    tx_new: int = 0
    tx_duplicate: int = 0


@dataclass
class Preview:
    import_row: Import
    duplicate: bool = False
    accounts: list[AccountPreview] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ helpers


def dedup_keys(account_id: int | str, txs: list[ParsedTransaction]) -> list[str]:
    """sha1(account, date, amount, description, running index among identical rows that day)."""
    seen: Counter[tuple] = Counter()
    keys = []
    for t in txs:
        if t.kind == "flow" and t.external_id:  # provider id is stable across overlapping statements
            keys.append(hashlib.sha1("|".join([str(account_id), "flow", t.external_id]).encode()).hexdigest())
            continue
        base = (t.date.isoformat(), format(Decimal(t.amount).normalize(), "f"), t.description)
        idx = seen[base]
        seen[base] += 1
        raw = "|".join([str(account_id), *base, str(idx)])
        keys.append(hashlib.sha1(raw.encode()).hexdigest())
    return keys


def _pending_fx(result: ImportResult) -> dict[str, list[tuple[date, Decimal]]]:
    out: dict[str, list[tuple[date, Decimal]]] = {}
    for d, ccy, rate in result.fx_rates:
        out.setdefault(ccy.upper(), []).append((d, Decimal(rate)))
    for v in out.values():
        v.sort()
    return out


def _snap_chf(session: Session, snap: ParsedSnapshot, pending: dict[str, list[tuple[date, Decimal]]]) -> Decimal:
    if snap.value_chf is not None:
        return Decimal(snap.value_chf).quantize(Q)
    ccy = snap.currency.upper()
    if ccy == "CHF":
        return Decimal(snap.value_native).quantize(Q)
    earlier = [r for d, r in pending.get(ccy, []) if d <= snap.date]
    if earlier:
        return (Decimal(snap.value_native) * earlier[-1]).quantize(Q)
    return to_chf(session, snap.value_native, ccy, snap.date)


def _cash_chf(session: Session, snap: ParsedSnapshot, pending: dict[str, list[tuple[date, Decimal]]]) -> Decimal | None:
    if snap.cash_native is None:
        return None
    try:
        return _snap_chf(session, ParsedSnapshot(snap.date, snap.cash_native, snap.currency, snap.cash_chf), pending)
    except ValueError:
        return None


def _newest_of_import(session: Session, import_id: int | None, fallback: date) -> date:
    if import_id is None:
        return fallback
    d = session.execute(
        select(func.max(Snapshot.date)).where(Snapshot.import_id == import_id, Snapshot.kind == "actual")
    ).scalar_one_or_none()
    return d or fallback


def _classify(
    session: Session, account_id: int | None, snap: ParsedSnapshot, chf: Decimal, newest: date,
    cash: Decimal | None = None,
) -> str:
    """new | changed | unchanged | skipped"""
    if account_id is None:
        return "new"
    ex = session.execute(
        select(Snapshot).where(
            Snapshot.account_id == account_id, Snapshot.date == snap.date, Snapshot.kind == snap.kind
        )
    ).scalar_one_or_none()
    if ex is None:
        return "new"
    if ex.source == "manual":
        return "skipped"
    if Decimal(ex.value_chf) == chf:
        if cash is not None and (ex.cash_chf is None or Decimal(ex.cash_chf) != cash):
            return "changed"  # same value, newly known cash part
        return "unchanged"
    if newest >= _newest_of_import(session, ex.import_id, ex.date):
        return "changed"
    return "skipped"


def _candidates(session: Session, parsed: ParsedAccount) -> tuple[list[Account], int | None]:
    accs = session.execute(select(Account).where(Account.provider == parsed.provider)).scalars().all()
    if parsed.external_ref:
        exact = [a for a in accs if a.external_ref == parsed.external_ref]
        if exact:
            return exact, exact[0].id
    return list(accs), None


def _newest_snapshot_date(parsed: ParsedAccount, all_accounts: list[ParsedAccount]) -> date:
    dates = [s.date for s in parsed.snapshots if s.kind == "actual"]
    return max(dates) if dates else date.min


def build_preview(session: Session, imp: Import, result: ImportResult) -> Preview:
    pending = _pending_fx(result)
    prev = Preview(import_row=imp, warnings=list(result.warnings))
    for i, pa in enumerate(result.accounts):
        cands, sugg = _candidates(session, pa)
        ap = AccountPreview(index=i, parsed=pa, candidates=cands, suggested_id=sugg)
        newest = _newest_snapshot_date(pa, result.accounts)
        for s in pa.snapshots:
            try:
                chf = _snap_chf(session, s, pending)
            except ValueError as e:
                prev.warnings.append(f"{pa.name}: {s.date}: {e}")
                ap.snap_skipped += 1
                continue
            attr = f"snap_{_classify(session, sugg, s, chf, newest, _cash_chf(session, s, pending))}"
            setattr(ap, attr, getattr(ap, attr) + 1)
        keys = dedup_keys(sugg if sugg is not None else "new", pa.transactions)
        existing = set()
        if sugg is not None and keys:
            existing = set(session.execute(select(Transaction.dedup_key).where(Transaction.dedup_key.in_(keys))).scalars())
        ap.tx_duplicate = sum(1 for k in keys if k in existing)
        ap.tx_new = len(keys) - ap.tx_duplicate
        prev.accounts.append(ap)
    return prev


MAX_ZIP_MEMBERS = 500
MAX_ZIP_BYTES = 200 * 1024 * 1024


def expand_upload(filename: str, data: bytes) -> list[tuple[str, bytes]]:
    """A .zip upload becomes one (name, bytes) per member (one level, no directories/hidden files); other files pass through."""
    if not (filename.lower().endswith(".zip") and zipfile.is_zipfile(io.BytesIO(data))):
        return [(filename, data)]
    out: list[tuple[str, bytes]] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_ZIP_MEMBERS or sum(i.file_size for i in infos) > MAX_ZIP_BYTES:
            raise ValueError("zip archive too large")
        for info in infos:
            base = info.filename.replace("\\", "/").rsplit("/", 1)[-1]
            if not base or base.startswith(".") or "__MACOSX" in info.filename:
                continue
            content = zf.read(info)
            if content:
                out.append((base, content))
    return out


def stage_upload(session: Session, filename: str, data: bytes) -> Preview:
    sha = hashlib.sha256(data).hexdigest()
    imp = session.execute(select(Import).where(Import.sha256 == sha)).scalar_one_or_none()
    if imp is not None and imp.status == "confirmed":
        return Preview(import_row=imp, duplicate=True)
    path = config.uploads_dir() / sha
    path.write_bytes(data)
    if imp is None:
        imp = Import(sha256=sha, filename=filename, stored_path=str(path), status="preview")
        session.add(imp)
    else:
        imp.filename, imp.stored_path, imp.status, imp.error = filename, str(path), "preview", None
    session.flush()
    matches = importer_registry.detect(filename, data)
    if not matches:
        imp.status, imp.error = "failed", "No importer recognised this file"
        session.commit()
        return Preview(import_row=imp)
    importer = matches[0]
    imp.provider = importer.provider
    try:
        result = importer.parse(filename, data)
    except Exception as e:  # parser bugs / malformed files must not 500
        imp.status, imp.error = "failed", f"{type(e).__name__}: {e}"
        session.commit()
        return Preview(import_row=imp)
    imp.provider = result.provider
    prev = build_preview(session, imp, result)
    session.commit()
    return prev


def reparse(imp: Import) -> ImportResult:
    data = Path(imp.stored_path).read_bytes()
    matches = importer_registry.detect(imp.filename, data)
    if not matches:
        raise ValueError("no importer recognises the stored file")
    return matches[0].parse(imp.filename, data)


# ------------------------------------------------------------------ merge


def _resolve_mapping(m: Any) -> tuple[Any, dict[int, Decimal]]:
    if isinstance(m, dict):
        return m.get("account_id"), {int(k): Decimal(str(v)) for k, v in (m.get("owners") or {}).items()}
    return m, {}


def _create_account(session: Session, pa: ParsedAccount, owners: dict[int, Decimal]) -> Account:
    if owners:
        if not validate_shares(list(owners.values())):
            raise ValueError(f"owner shares for '{pa.name}' must sum to 1")
    else:
        from app.models import Person

        pids = list(session.execute(select(Person.id)).scalars())
        if len(pids) == 1:
            owners = {pids[0]: Decimal(1)}
    acc = Account(
        provider=pa.provider, name=pa.name, currency=pa.currency, pillar=pa.pillar,
        liquid=pa.liquid, external_ref=pa.external_ref, active=True,
    )
    session.add(acc)
    session.flush()
    for pid, share in owners.items():
        session.add(AccountOwner(account_id=acc.id, person_id=pid, share=share))
    session.flush()
    return acc


def merge_result(
    session: Session, result: ImportResult, mapping: dict[int, Any], imp: Import | None, source: str = "upload"
) -> dict[str, int]:
    """Merge a parsed result into the DB. Returns counters; caller commits."""
    stats = Counter()
    for d, ccy, rate in result.fx_rates:
        row = session.get(FxRate, (d, ccy.upper()))
        if row is None:
            session.add(FxRate(date=d, ccy=ccy.upper(), rate_to_chf=rate))
        else:
            row.rate_to_chf = rate
    session.flush()
    pending = _pending_fx(result)
    touched: set[int] = set()
    import_id = imp.id if imp else None
    for i, pa in enumerate(result.accounts):
        target, owners = _resolve_mapping(mapping.get(i))
        if target in (None, "", "skip"):
            stats["accounts_skipped"] += 1
            continue
        if target == "new":
            acc = _create_account(session, pa, owners)
            stats["accounts_created"] += 1
        else:
            acc = session.get(Account, int(target))
            if acc is None:
                raise ValueError(f"unknown account {target}")
        touched.add(acc.id)
        newest = _newest_snapshot_date(pa, result.accounts)
        for s in pa.snapshots:
            chf = _snap_chf(session, s, pending)
            cash = _cash_chf(session, s, pending)
            verdict = _classify(session, acc.id, s, chf, newest, cash)
            if verdict in ("unchanged", "skipped"):
                stats[f"snap_{verdict}"] += 1
                continue
            if verdict == "new":
                snap = Snapshot(account_id=acc.id, date=s.date, kind=s.kind)
                session.add(snap)
            else:
                snap = session.execute(
                    select(Snapshot).where(
                        Snapshot.account_id == acc.id, Snapshot.date == s.date, Snapshot.kind == s.kind
                    )
                ).scalar_one()
                if s.positions or Decimal(snap.value_chf) != chf:  # a cash-only update keeps the positions
                    snap.positions.clear()
            snap.value_native, snap.value_chf, snap.cash_chf = Decimal(s.value_native), chf, cash
            snap.source, snap.import_id = source, import_id
            session.flush()
            for p in s.positions:
                try:
                    pchf = _snap_chf(session, ParsedSnapshot(s.date, p.value_native, p.currency), pending)
                except ValueError:
                    pchf = Decimal(p.value_native)
                session.add(
                    Position(
                        snapshot_id=snap.id, symbol=p.symbol, isin=p.isin, name=p.name, quantity=p.quantity,
                        value_native=p.value_native, currency=p.currency, value_chf=pchf,
                    )
                )
            stats[f"snap_{verdict}"] += 1
        keys = dedup_keys(acc.id, pa.transactions)
        existing: set[str] = set()
        if keys:
            existing = set(
                session.execute(select(Transaction.dedup_key).where(Transaction.dedup_key.in_(keys))).scalars()
            )
        for t, k in zip(pa.transactions, keys, strict=True):
            if k in existing:
                stats["tx_duplicate"] += 1
                continue
            existing.add(k)
            session.add(
                Transaction(
                    account_id=acc.id, date=t.date, amount=t.amount, currency=t.currency,
                    description=t.description, balance_after=t.balance_after, kind=t.kind,
                    import_id=import_id, dedup_key=k,
                )
            )
            stats["tx_new"] += 1
    session.flush()
    rebuild_monthly(session, touched)
    return dict(stats)


def confirm(session: Session, import_id: int, mapping: dict[int, Any]) -> dict[str, int]:
    imp = session.get(Import, import_id)
    if imp is None:
        raise ValueError("unknown import")
    if imp.status == "confirmed":
        return {"already_confirmed": 1}
    if imp.status == "failed":
        raise ValueError(imp.error or "import failed")
    result = reparse(imp)
    try:
        stats = merge_result(session, result, mapping, imp)
    except Exception:
        session.rollback()
        raise
    imp.status = "confirmed"
    session.commit()
    return stats


def discard(session: Session, import_id: int) -> None:
    imp = session.get(Import, import_id)
    if imp and imp.status != "confirmed":
        session.delete(imp)
        session.commit()


# ------------------------------------------------------------------ re-parse stored files


def reparse_imports(session: Session, provider: str | None = None) -> dict[str, Any]:
    """Re-read every confirmed stored file with the current importers and merge it again.

    Accounts are mapped by provider + external_ref to existing ones only (unknown ones are skipped, never
    created). Idempotent: merging identical data is a no-op. Each merge rebuilds the affected monthly values.
    """
    q = select(Import).where(Import.status == "confirmed").order_by(Import.uploaded_at, Import.id)
    if provider:
        q = q.where(Import.provider == provider)
    totals: Counter[str] = Counter()
    failures: list[dict[str, str]] = []
    files = missing = failed = 0
    for imp in list(session.execute(q).scalars()):
        files += 1
        name, imp_id, prov, stored = imp.filename, imp.id, imp.provider, imp.stored_path
        if not stored or not Path(stored).is_file():
            missing += 1
            continue
        try:
            result = reparse(imp)
            mapping: dict[int, Any] = {}
            for i, pa in enumerate(result.accounts):
                acc = None
                if pa.external_ref:
                    acc = session.execute(
                        select(Account).where(Account.provider == pa.provider, Account.external_ref == pa.external_ref)
                    ).scalars().first()
                if acc is None:
                    totals["skipped_accounts"] += 1
                    mapping[i] = "skip"
                else:
                    mapping[i] = acc.id
            stats = merge_result(
                session, result, mapping, session.get(Import, imp_id), source="ibkr_api" if prov == "ibkr" else "upload"
            )
            session.commit()
            for k, v in stats.items():
                if k != "accounts_skipped":
                    totals[k] += v
        except Exception as e:
            session.rollback()
            failed += 1
            if len(failures) < 20:
                failures.append({"filename": name, "error": f"{type(e).__name__}: {e}"})
    return {"files": files, "merged": dict(totals), "missing": missing, "failed": failed, "failures": failures}


def format_reparse(res: dict[str, Any]) -> str:
    merged = ", ".join(f"{k}={v}" for k, v in sorted(res["merged"].items())) or "no changes"
    return f"{res['files']} file(s), {merged}, missing={res['missing']}, failed={res['failed']}"
