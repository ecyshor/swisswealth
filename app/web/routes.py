from __future__ import annotations

import csv
import importlib
import io
import zipfile
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import crypto
from app.db import get_session
from app.models import Account, AccountOwner, Import, Person, Snapshot, validate_shares
from app.services import imports as imp_svc
from app.services.monthly import rebuild_monthly, series
from app.services.networth import changes, current_totals

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

PILLARS = {"free": "Free assets", "3a": "Pillar 3a", "2": "Pillar 2 (BVG)", "vested": "Vested benefits",
           "liability": "Liability"}
PROVIDERS = ["ibkr", "viac", "postfinance", "neon", "axa", "other"]
PALETTE = ["#2563eb", "#16a34a", "#d97706", "#9333ea", "#dc2626", "#0891b2", "#be185d", "#65a30d"]


# ----------------------------------------------------------------- filters


def fmt_chf(v) -> str:
    if v is None:
        return "–"
    n = int(Decimal(v).quantize(Decimal(1)))
    return f"{n:,}".replace(",", "'")


def fmt_signed(v) -> str:
    if v is None:
        return "–"
    n = int(Decimal(v).quantize(Decimal(1)))
    return ("+" if n > 0 else "") + f"{n:,}".replace(",", "'")


def fmt_pct(v) -> str:
    if v is None:
        return "–"
    v = Decimal(v)
    return f"{'+' if v > 0 else ''}{v:.1f}%"


def sign_class(v) -> str:
    if v is None or Decimal(v) == 0:
        return ""
    return "pos" if Decimal(v) > 0 else "neg"


templates.env.filters.update(chf=fmt_chf, signed=fmt_signed, pct=fmt_pct, sign=sign_class)
templates.env.globals.update(PILLARS=PILLARS, PROVIDERS=PROVIDERS)


# ----------------------------------------------------------------- helpers


def _scope(request: Request, session: Session) -> int | None:
    raw = request.query_params.get("p")
    if raw is None:
        raw = request.cookies.get("p", "")
    if raw and raw.isdigit() and session.get(Person, int(raw)):
        return int(raw)
    return None


def render(request: Request, session: Session, name: str, **ctx) -> HTMLResponse:
    persons = session.execute(select(Person).order_by(Person.id)).scalars().all()
    scope = _scope(request, session)
    ctx.update(persons=persons, scope=scope, scope_person=next((p for p in persons if p.id == scope), None),
               page=name.removesuffix(".html"), msg=request.query_params.get("msg"))
    resp = templates.TemplateResponse(request, name, ctx)
    if "p" in request.query_params:
        resp.set_cookie("p", str(scope or ""), max_age=365 * 86400, samesite="lax")
    return resp


def go(url: str, msg: str | None = None) -> RedirectResponse:
    if msg:
        url += ("&" if "?" in url else "?") + "msg=" + quote(msg)
    return RedirectResponse(url, status_code=303)


def parse_owners(form, prefix: str, persons: list[Person]) -> dict[int, Decimal]:
    owners: dict[int, Decimal] = {}
    for p in persons:
        if form.get(f"{prefix}own_{p.id}"):
            try:
                pct = Decimal(str(form.get(f"{prefix}share_{p.id}") or "0").replace(",", "."))
            except InvalidOperation as e:
                raise ValueError("invalid share") from e
            owners[p.id] = pct / 100
    if owners and not validate_shares(list(owners.values())):
        raise ValueError("owner shares must sum to 100%")
    return owners


def _color(i: int) -> str:
    return PALETTE[i % len(PALETTE)]


# --------------------------------------------------------------- dashboard


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, session: Session = Depends(get_session)):
    scope = _scope(request, session)
    totals = current_totals(session, scope)
    ch = changes(session, scope)
    rows = series(session, scope)
    labels = [r["month"].strftime("%Y-%m") for r in rows]
    datasets = []
    if scope is None:
        persons = session.execute(select(Person).order_by(Person.id)).scalars().all()
        assigned = [Decimal(0)] * len(rows)
        for p in persons:
            ps = {r["month"]: r["total"] for r in series(session, p.id)}
            data = [float(ps.get(r["month"], 0)) for r in rows]
            assigned = [a + Decimal(str(d)) for a, d in zip(assigned, data, strict=True)]
            datasets.append({"label": p.name, "data": data, "color": p.color})
        rest = [float(r["total"] - a) for r, a in zip(rows, assigned, strict=True)]
        if any(abs(x) > 0.5 for x in rest):
            datasets.append({"label": "Unassigned", "data": rest, "color": "#9ca3af"})
    else:
        acc = {a.id: a for a in session.execute(select(Account)).scalars()}
        for i, (key, label) in enumerate(PILLARS.items()):
            data = [
                float(sum((v[0] for aid, v in r["values"].items() if acc[aid].pillar == key), Decimal(0)))
                for r in rows
            ]
            if any(data):
                datasets.append({"label": label, "data": data, "color": _color(i)})
    area = {"labels": labels, "datasets": datasets}
    # doughnuts show assets only; liabilities (negative) are listed separately on the dashboard
    pos = {k: v for k, v in totals.by_pillar.items() if k != "liability"}
    pillar = {"labels": [PILLARS.get(k, k) for k in pos], "values": [float(v) for v in pos.values()]}
    prov = {k: v for k, v in totals.by_provider.items() if v > 0}
    provider = {"labels": list(prov), "values": [float(v) for v in prov.values()]}
    return render(request, session, "dashboard.html", totals=totals, ch=ch, area=area, pillar=pillar,
                  provider=provider, liquid={"labels": ["Liquid", "Locked"],
                                             "values": [float(totals.liquid), float(totals.locked)]})


# ----------------------------------------------------------------- history

RANGES = {"1y": 12, "3y": 36, "5y": 60, "all": None}


def _history_data(request: Request, session: Session, rng: str):
    scope = _scope(request, session)
    rows = series(session, scope)
    accs = {a.id: a for a in session.execute(select(Account).where(Account.active.is_(True))).scalars()}
    used = sorted({aid for r in rows for aid in r["values"]}, key=lambda i: (list(PILLARS).index(accs[i].pillar)
                  if accs[i].pillar in PILLARS else 9, accs[i].name))
    return scope, rows, accs, used


@router.get("/history", response_class=HTMLResponse)
def history(request: Request, range: str = "3y", session: Session = Depends(get_session)):
    rng = range if range in RANGES else "3y"
    scope, rows, accs, used = _history_data(request, session, rng)
    # yearly subtotals computed on the full series
    year_end: dict[int, dict] = {}
    for r in rows:
        year_end[r["month"].year] = r
    years = {}
    prev_total = None
    for y in sorted(year_end):
        t = year_end[y]["total"]
        years[y] = {"year": y, "total": t, "delta": None if prev_total is None else t - prev_total,
                    "pct": None if not prev_total else (t - prev_total) / prev_total * 100,
                    "month": year_end[y]["month"]}
        prev_total = t
    n = RANGES[rng]
    shown = rows[-n:] if n else rows
    entries = []
    for r in reversed(shown):
        entries.append({"kind": "month", "r": r})
        if r["month"].month == 1 or r is shown[0]:
            y = r["month"].year
            if y in years:
                entries.append({"kind": "year", "y": years[y]})
    groups = []
    for aid in used:
        pk = accs[aid].pillar
        if groups and groups[-1]["pillar"] == pk:
            groups[-1]["n"] += 1
        else:
            groups.append({"pillar": pk, "label": PILLARS.get(pk, pk), "n": 1})
    bars = {"labels": [r["month"].strftime("%Y-%m") for r in shown],
            "values": [float(r["delta"]) if r["delta"] is not None else 0 for r in shown]}
    return render(request, session, "history.html", entries=entries, accs=accs, used=used, groups=groups,
                  bars=bars, rng=rng, ranges=list(RANGES))


@router.get("/history.csv")
def history_csv(request: Request, session: Session = Depends(get_session)):
    scope, rows, accs, used = _history_data(request, session, "all")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["month", *[accs[a].name for a in used], "total", "delta_chf", "delta_pct"])
    for r in rows:
        w.writerow([r["month"].strftime("%Y-%m"), *[f"{r['values'][a][0]:.2f}" if a in r["values"] else "" for a in used],
                    f"{r['total']:.2f}", "" if r["delta"] is None else f"{r['delta']:.2f}",
                    "" if r["delta_pct"] is None else f"{r['delta_pct']:.2f}"])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="history.csv"'})


# ---------------------------------------------------------------- accounts


@router.get("/accounts", response_class=HTMLResponse)
def accounts(request: Request, session: Session = Depends(get_session)):
    accs = session.execute(select(Account).order_by(Account.id)).scalars().all()
    snaps = {a.id: session.execute(select(Snapshot).where(Snapshot.account_id == a.id)
                                   .order_by(Snapshot.date.desc()).limit(20)).scalars().all() for a in accs}
    persons = {p.id: p for p in session.execute(select(Person)).scalars()}
    return render(request, session, "accounts.html", accs=accs, snaps=snaps, pmap=persons, today=date.today())


@router.post("/accounts/save")
async def account_save(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    persons = session.execute(select(Person)).scalars().all()
    try:
        owners = parse_owners(form, "", persons)
        name = str(form.get("name", "")).strip()
        if not name:
            raise ValueError("name required")
        aid = form.get("id")
        acc = session.get(Account, int(aid)) if aid else Account()
        if acc is None:
            raise ValueError("unknown account")
        acc.name = name
        acc.provider = str(form.get("provider") or "other")
        acc.currency = str(form.get("currency") or "CHF").upper()[:3]
        acc.pillar = str(form.get("pillar") or "free")
        acc.liquid = bool(form.get("liquid"))
        acc.active = bool(form.get("active")) if aid else True
        acc.external_ref = str(form.get("external_ref") or "").strip() or None
        if not aid:
            session.add(acc)
        session.flush()
        for o in list(acc.owners):
            session.delete(o)
        session.flush()
        acc.owners.clear()
        for pid, share in owners.items():
            session.add(AccountOwner(account_id=acc.id, person_id=pid, share=share))
        session.commit()
    except ValueError as e:
        session.rollback()
        return go("/accounts", f"Error: {e}")
    return go("/accounts", "Saved")


@router.post("/accounts/{account_id}/delete")
def account_delete(account_id: int, session: Session = Depends(get_session)):
    acc = session.get(Account, account_id)
    if acc:
        from sqlalchemy import delete as sa_delete

        from app.models import MonthlyValue, Transaction

        for m in (Snapshot, Transaction, MonthlyValue):
            session.execute(sa_delete(m).where(m.account_id == account_id))
        session.delete(acc)
        session.commit()
    return go("/accounts", "Account deleted")


@router.post("/accounts/{account_id}/snapshot")
def snapshot_add(account_id: int, d: str = Form(..., alias="date"), value: str = Form(...),
                 currency: str = Form("CHF"), session: Session = Depends(get_session)):
    from app.models import to_chf

    acc = session.get(Account, account_id)
    try:
        if acc is None:
            raise ValueError("unknown account")
        day = date.fromisoformat(d)
        native = Decimal(value.replace("'", "").replace(",", "."))
        chf = to_chf(session, native, currency, day)
    except (ValueError, InvalidOperation) as e:
        return go("/accounts", f"Error: {e}")
    snap = session.execute(select(Snapshot).where(Snapshot.account_id == account_id, Snapshot.date == day,
                                                   Snapshot.kind == "actual")).scalar_one_or_none()
    if snap is None:
        snap = Snapshot(account_id=account_id, date=day, kind="actual")
        session.add(snap)
    snap.value_native, snap.value_chf, snap.source, snap.import_id = native, chf, "manual", None
    session.commit()
    rebuild_monthly(session, [account_id])
    return go("/accounts", "Snapshot saved")


@router.post("/snapshots/{snapshot_id}/delete")
def snapshot_delete(snapshot_id: int, session: Session = Depends(get_session)):
    snap = session.get(Snapshot, snapshot_id)
    if snap:
        aid = snap.account_id
        session.delete(snap)
        session.commit()
        rebuild_monthly(session, [aid])
    return go("/accounts", "Snapshot deleted")


# ------------------------------------------------------------------ import


def _import_ctx(session: Session) -> dict:
    hist = session.execute(select(Import).order_by(Import.uploaded_at.desc()).limit(50)).scalars().all()
    return {"history": hist}


@router.get("/import", response_class=HTMLResponse)
def import_page(request: Request, session: Session = Depends(get_session)):
    return render(request, session, "import.html", previews=[], **_import_ctx(session))


@router.post("/import/upload", response_class=HTMLResponse)
def import_upload(request: Request, files: list[UploadFile] = File(...),
                        session: Session = Depends(get_session)):
    previews = []
    for f in files:
        data = f.file.read()  # sync handler: parsing (OCR) runs in the threadpool, not on the event loop
        if not data:
            continue
        try:
            members = imp_svc.expand_upload(f.filename or "upload", data)
        except (ValueError, zipfile.BadZipFile):
            members = [(f.filename or "upload", data)]
        for name, content in members:
            previews.append(imp_svc.stage_upload(session, name, content))
    return render(request, session, "_previews.html", previews=previews)


@router.post("/import/{import_id}/confirm", response_class=HTMLResponse)
async def import_confirm(request: Request, import_id: int, session: Session = Depends(get_session)):
    form = await request.form()
    persons = session.execute(select(Person)).scalars().all()
    mapping: dict[int, dict] = {}
    try:
        i = 0
        while f"map_{i}" in form:
            val = str(form[f"map_{i}"])
            if val == "new":
                mapping[i] = {"account_id": "new", "owners": parse_owners(form, f"a{i}_", persons)}
            elif val.isdigit():
                mapping[i] = {"account_id": int(val)}
            i += 1
        stats = imp_svc.confirm(session, import_id, mapping)
        text = "Imported: " + ", ".join(f"{k}={v}" for k, v in stats.items())
    except (ValueError, KeyError) as e:
        session.rollback()
        text = f"Error: {e}"
    imp = session.get(Import, import_id)
    return render(request, session, "_confirmed.html", imp=imp, text=text)


@router.post("/import/{import_id}/discard", response_class=HTMLResponse)
def import_discard(import_id: int, session: Session = Depends(get_session)):
    imp_svc.discard(session, import_id)
    return HTMLResponse("<p class='muted'>Discarded.</p>")


# ---------------------------------------------------------------- settings


@router.get("/settings", response_class=HTMLResponse)
def settings(request: Request, session: Session = Depends(get_session)):
    try:
        importlib.import_module("app.services.ibkr_sync")
        has_ibkr = True
    except ImportError:
        has_ibkr = False
    return render(request, session, "settings.html", has_ibkr=has_ibkr)


@router.post("/settings/persons/save")
def person_save(pid: str = Form(""), name: str = Form(...), color: str = Form("#2563eb"),
                birth_year: str = Form(""), session: Session = Depends(get_session)):
    p = session.get(Person, int(pid)) if pid else Person()
    if p is None or not name.strip():
        return go("/settings", "Error: invalid person")
    p.name, p.color = name.strip(), color
    p.birth_year = int(birth_year) if birth_year.strip().isdigit() else None
    if not pid:
        session.add(p)
    session.commit()
    return go("/settings", "Saved")


@router.post("/settings/persons/{person_id}/delete")
def person_delete(person_id: int, session: Session = Depends(get_session)):
    p = session.get(Person, person_id)
    if p:
        from sqlalchemy import delete as sa_delete

        session.execute(sa_delete(AccountOwner).where(AccountOwner.person_id == person_id))
        session.delete(p)
        session.commit()
    return go("/settings", "Person deleted")


@router.post("/settings/persons/{person_id}/ibkr")
def person_ibkr(person_id: int, token: str = Form(""), query_id: str = Form(""),
                session: Session = Depends(get_session)):
    p = session.get(Person, person_id)
    if p is None:
        return go("/settings", "Error: unknown person")
    if token.strip():
        p.ibkr_token_enc = crypto.encrypt(token.strip())
    p.ibkr_query_id = query_id.strip() or None
    session.commit()
    return go("/settings", "IBKR settings saved")


@router.post("/settings/persons/{person_id}/fetch")
def person_fetch(person_id: int):
    try:
        mod = importlib.import_module("app.services.ibkr_sync")
    except ImportError:
        return go("/settings", "IBKR sync is not installed")
    try:
        res = mod.sync_person(person_id)
    except Exception as e:
        return go("/settings", f"IBKR fetch failed: {e}")
    return go("/settings", f"IBKR fetch done: {res}" if res else "IBKR fetch done")


@router.get("/export/snapshots.csv")
def export_snapshots(session: Session = Depends(get_session)):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["account", "provider", "date", "kind", "source", "value_native", "value_chf"])
    q = select(Snapshot, Account).join(Account, Account.id == Snapshot.account_id).order_by(Account.id, Snapshot.date)
    for s, a in session.execute(q).all():
        w.writerow([a.name, a.provider, s.date, s.kind, s.source, s.value_native, s.value_chf])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="snapshots.csv"'})



# ---------------------------------------------------------------- JSON API (scripts, agents)


@router.get("/api/accounts")
def api_accounts(session: Session = Depends(get_session)):
    """Accounts with the date of their latest actual snapshot, so a caller knows what to fetch next."""
    out = []
    for a in session.execute(select(Account).order_by(Account.provider, Account.name)).scalars():
        last = session.execute(
            select(Snapshot.date).where(Snapshot.account_id == a.id, Snapshot.kind == "actual")
            .order_by(Snapshot.date.desc()).limit(1)
        ).scalar_one_or_none()
        out.append({"id": a.id, "provider": a.provider, "name": a.name, "pillar": a.pillar,
                    "external_ref": a.external_ref, "active": a.active,
                    "last_snapshot": last.isoformat() if last else None})
    return out


@router.post("/api/import")
def api_import(files: list[UploadFile] = File(...), person_id: int | None = Form(None),
                     session: Session = Depends(get_session)):
    """Upload and confirm in one step. Accounts matching an existing one (provider + external ref) are merged
    into it; unknown accounts are created owned 100% by `person_id`, or left in preview if none is given."""
    if person_id is not None and session.get(Person, person_id) is None:
        return Response('{"detail": "unknown person_id"}', status_code=400, media_type="application/json")
    results = []
    for f in files:
        data = f.file.read()  # sync handler: parsing (OCR) runs in the threadpool, not on the event loop
        if not data:
            continue
        try:
            members = imp_svc.expand_upload(f.filename or "upload", data)
        except (ValueError, zipfile.BadZipFile):
            members = [(f.filename or "upload", data)]
        for name, content in members:
            prev = imp_svc.stage_upload(session, name, content)
            imp = prev.import_row
            row = {"file": name, "import_id": imp.id, "provider": imp.provider, "warnings": prev.warnings}
            if prev.duplicate:
                row["status"] = "duplicate"
            elif imp.status == "failed":
                row.update(status="failed", error=imp.error)
            elif not prev.accounts:
                imp_svc.discard(session, imp.id)
                row["status"] = "no_accounts"
            elif any(ap.suggested_id is None for ap in prev.accounts) and person_id is None:
                row["status"] = "needs_review"  # new account: confirm on the Import page or pass person_id
            else:
                mapping = {ap.index: ({"account_id": ap.suggested_id} if ap.suggested_id is not None
                                      else {"account_id": "new", "owners": {person_id: "1"}})
                           for ap in prev.accounts}
                try:
                    row.update(status="imported", stats=imp_svc.confirm(session, imp.id, mapping))
                except (ValueError, KeyError) as e:
                    session.rollback()
                    row.update(status="failed", error=str(e))
            results.append(row)
    return {"results": results}
