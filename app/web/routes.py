from __future__ import annotations

import csv
import importlib
import io
import re
import zipfile
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import crypto
from app.db import get_session
from app.models import (
    Account,
    AccountOwner,
    Import,
    MonthlyValue,
    Person,
    Snapshot,
    Transaction,
    validate_shares,
)
from app.services import imports as imp_svc
from app.services.assetclass import CLASS_COLORS, CLASS_LABELS, CLASSES, asset_class
from app.services.monthly import FLOW_PROVIDERS, month_end, rebuild_monthly, series
from app.services.networth import changes, current_totals, deltas, latest_actual
from app.services.performance import flow_items, flows_by_month, performance, performance_periods, tracks_flows
from app.services.savings import SavingsYear, savings_months, savings_years, untracked_accounts

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

PILLARS = {"free": "Free assets", "3a": "Pillar 3a", "2": "Pillar 2 (BVG)", "vested": "Vested benefits",
           "liability": "Liability"}
PROVIDERS = ["ibkr", "viac", "postfinance", "neon", "axa", "swisslife", "other"]
PROVIDER_NAMES = {"ibkr": "IBKR", "viac": "VIAC", "postfinance": "PostFinance", "neon": "Neon", "axa": "AXA",
                  "swisslife": "Swiss Life", "other": "Other"}
# fixed colours per entity (CSS custom properties or hex), readable in light and dark mode
PILLAR_COLORS = {"free": "--cash", "3a": "--pension", "2": "#b0762a", "vested": "#5b7a8c", "liability": "--neg"}
PROVIDER_COLORS = {"ibkr": "#c0562f", "viac": "#2f8f83", "postfinance": "#c9a227", "neon": "#c2588f",
                   "axa": "#a33b3b", "swisslife": "#4a6fa8", "other": "#8a8f98"}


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


def fmt_pct_unsigned(v) -> str:
    if v is None:
        return "–"
    return f"{Decimal(v):.1f}%"


def css_color(v) -> str:
    """'--cash' -> 'var(--cash)' for inline styles; hex values pass through."""
    s = str(v)
    return f"var({s})" if s.startswith("--") else s


def provider_name(v) -> str:
    return PROVIDER_NAMES.get(str(v), str(v))


def sign_class(v) -> str:
    if v is None or Decimal(v) == 0:
        return ""
    return "pos" if Decimal(v) > 0 else "neg"


templates.env.filters.update(chf=fmt_chf, signed=fmt_signed, pct=fmt_pct, pctu=fmt_pct_unsigned, sign=sign_class,
                             css_color=css_color, provider_name=provider_name)
ASSET_CLASS_CHOICES = {"": "Automatic", **CLASS_LABELS}
templates.env.globals.update(PILLARS=PILLARS, PROVIDERS=PROVIDERS, CLASS_LABELS=CLASS_LABELS,
                             ASSET_CLASS_CHOICES=ASSET_CLASS_CHOICES)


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
    page = name.removesuffix(".html")
    if page == "account":  # /accounts/<id> highlights the Accounts nav entry
        page = "accounts"
    ctx.update(persons=persons, scope=scope, scope_person=next((p for p in persons if p.id == scope), None),
               page=page, msg=request.query_params.get("msg"))
    resp = templates.TemplateResponse(request, name, ctx)
    if "p" in request.query_params:
        resp.set_cookie("p", str(scope or ""), max_age=365 * 86400, samesite="lax")
    return resp


def go(url: str, msg: str | None = None) -> RedirectResponse:
    if msg:
        url += ("&" if "?" in url else "?") + "msg=" + quote(msg)
    return RedirectResponse(url, status_code=303)


def safe_next(url: str) -> str:
    """Only allow redirects back to our own account pages."""
    return url if url == "/accounts" or re.fullmatch(r"/accounts/\d+", url) else "/accounts"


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


# --------------------------------------------------------------- dashboard


def _savings_chart(ms) -> dict:
    """Chart data for the 'savings' kind: stacked buckets plus the saved total per month."""
    fmt = "%b" if len({m.month.year for m in ms}) == 1 else "%b %Y"
    return {
        "labels": [m.month.strftime(fmt) for m in ms],
        "cash": [float(m.cash) for m in ms],
        "securities": [float(m.securities) for m in ms],
        "pension": [float(m.pension) for m in ms],
        "saved": [float(m.saved) for m in ms],
        "complete": [m.complete for m in ms],
    }


def _year_span(y: SavingsYear) -> str:
    if y.first is None or y.last is None:
        return "–"
    if y.first == y.last:
        return y.first.strftime("%b")
    return f"{y.first.strftime('%b')} to {y.last.strftime('%b')}"


def _default_year(years: list[SavingsYear]) -> int | None:
    """Latest year with complete months; falls back to the last year with data."""
    for y in reversed(years):
        if y.count > 0:
            return y.year
    return years[-1].year if years else None


def _year_chart_data(years: list[SavingsYear]) -> dict | None:
    """'Saved per year' chart: only years with complete months, never faded; None if fewer than 2."""
    ys = [y for y in years if y.count > 0]
    if len(ys) < 2:
        return None
    return {
        "labels": [str(y.year) for y in ys],
        "cash": [float(y.cash) for y in ys],
        "securities": [float(y.securities) for y in ys],
        "pension": [float(y.pension) for y in ys],
        "saved": [float(y.saved) for y in ys],
        "complete": [True] * len(ys),
    }


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, session: Session = Depends(get_session)):
    scope = _scope(request, session)
    today = date.today()
    totals = current_totals(session, scope, today)
    ch = changes(session, scope, today)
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
            datasets.append({"label": "Unassigned", "data": rest, "color": "--muted"})
    else:
        acc = {a.id: a for a in session.execute(select(Account)).scalars()}
        for key, label in PILLARS.items():
            data = [
                float(sum((v[0] for aid, v in r["values"].items() if acc[aid].pillar == key), Decimal(0)))
                for r in rows
            ]
            if any(data):
                datasets.append({"label": label, "data": data, "color": PILLAR_COLORS.get(key, "--muted")})
    area = {"labels": labels, "datasets": datasets}

    # savings: latest year with complete months, and the last 12 months for the chart
    months = savings_months(session, scope, today)
    years = savings_years(months)
    sav_year = next((y for y in reversed(years) if y.count > 0), None)
    sav_span = ""
    if sav_year is not None and sav_year.first is not None and sav_year.last is not None:
        f, last = sav_year.first, sav_year.last
        sav_span = f"{f.strftime('%B')} to {last.strftime('%B')}" if f != last else f.strftime("%B")
    recent = months[-12:]
    savings_chart = _savings_chart(recent) if recent else None

    # breakdowns (assets only; percent of assets)
    assets = totals.assets

    def pct(v: Decimal) -> Decimal | None:
        return (v / assets * 100) if assets else None

    type_rows = [{"label": CLASS_LABELS[c], "value": totals.by_class[c], "pct": pct(totals.by_class[c]),
                  "color": CLASS_COLORS[c]} for c in CLASSES]
    pillar_rows = sorted(
        ({"label": PILLARS.get(k, k), "value": v, "pct": pct(v), "color": PILLAR_COLORS.get(k, "--muted")}
         for k, v in totals.by_pillar.items() if k != "liability" and v > 0),
        key=lambda r: -r["value"],
    )
    provider_rows = sorted(
        ({"label": PROVIDER_NAMES.get(k, k), "value": v, "pct": pct(v), "color": PROVIDER_COLORS.get(k, "--muted")}
         for k, v in totals.by_provider.items() if v > 0),
        key=lambda r: -r["value"],
    )
    access_rows = [
        {"label": "Available now", "value": totals.liquid, "pct": pct(totals.liquid), "color": "--accent"},
        {"label": "Locked", "value": totals.locked, "pct": pct(totals.locked), "color": "#5b7a8c"},
    ]

    inv = performance(session, scope, date(today.year, 1, 1))["total"]
    return render(request, session, "dashboard.html", totals=totals, ch=ch, area=area, inv=inv,
                  inv_providers=[x.upper() for x in FLOW_PROVIDERS], type_rows=type_rows, pillar_rows=pillar_rows,
                  provider_rows=provider_rows, access_rows=access_rows, sav_year=sav_year, sav_span=sav_span,
                  savings_chart=savings_chart)


# --------------------------------------------------------------- savings


@router.get("/savings", response_class=HTMLResponse)
def savings_page(request: Request, year: str = "", session: Session = Depends(get_session)):
    scope = _scope(request, session)
    today = date.today()
    months = savings_months(session, scope, today)
    years = savings_years(months)
    default = _default_year(years)
    try:
        wanted = int(year)
    except ValueError:
        wanted = default
    if wanted not in {y.year for y in years}:
        wanted = default
    sel = next((y for y in years if y.year == wanted), None)
    return render(request, session, "savings.html", years=years, sel=sel, spans={y.year: _year_span(y) for y in years},
                  year_chart=_year_chart_data(years), month_chart=_savings_chart(sel.months) if sel else None,
                  untracked=untracked_accounts(session, scope),
                  note_incomplete=any(not m.complete for m in months),
                  note_money=any(m.money_in is None for m in months))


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
    view = "type" if request.query_params.get("view") == "type" else "accounts"
    class_area = {"labels": [r["month"].strftime("%Y-%m") for r in shown],
                  "datasets": [{"label": CLASS_LABELS[c], "color": CLASS_COLORS[c],
                                "data": [float(r["classes"][c]) for r in shown]} for c in CLASSES]}
    has_liab = any(r["liabilities"] for r in shown)
    bars = {"labels": [r["month"].strftime("%Y-%m") for r in shown],
            "values": [float(r["delta"]) if r["delta"] is not None else 0 for r in shown]}
    return render(request, session, "history.html", entries=entries, accs=accs, used=used, groups=groups,
                  bars=bars, rng=rng, ranges=list(RANGES), view=view, class_area=class_area, has_liab=has_liab,
                  classes=CLASSES)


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
        cls = str(form.get("asset_class") or "")
        acc.asset_class = cls if cls in CLASSES else ""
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

        for m in (Snapshot, Transaction, MonthlyValue):
            session.execute(sa_delete(m).where(m.account_id == account_id))
        session.delete(acc)
        session.commit()
    return go("/accounts", "Account deleted")


@router.post("/accounts/{account_id}/snapshot")
def snapshot_add(account_id: int, d: str = Form(..., alias="date"), value: str = Form(...),
                 currency: str = Form("CHF"), next_url: str = Form("/accounts", alias="next"),
                 session: Session = Depends(get_session)):
    from app.models import to_chf

    back = safe_next(next_url)

    acc = session.get(Account, account_id)
    try:
        if acc is None:
            raise ValueError("unknown account")
        day = date.fromisoformat(d)
        native = Decimal(value.replace("'", "").replace(",", "."))
        chf = to_chf(session, native, currency, day)
    except (ValueError, InvalidOperation) as e:
        return go(back, f"Error: {e}")
    snap = session.execute(select(Snapshot).where(Snapshot.account_id == account_id, Snapshot.date == day,
                                                   Snapshot.kind == "actual")).scalar_one_or_none()
    if snap is None:
        snap = Snapshot(account_id=account_id, date=day, kind="actual")
        session.add(snap)
    snap.value_native, snap.value_chf, snap.source, snap.import_id = native, chf, "manual", None
    session.commit()
    rebuild_monthly(session, [account_id])
    return go(back, "Snapshot saved")


@router.post("/snapshots/{snapshot_id}/delete")
def snapshot_delete(snapshot_id: int, next_url: str = Form("/accounts", alias="next"),
                    session: Session = Depends(get_session)):
    snap = session.get(Snapshot, snapshot_id)
    if snap:
        aid = snap.account_id
        session.delete(snap)
        session.commit()
        rebuild_monthly(session, [aid])
    return go(safe_next(next_url), "Snapshot deleted")


# ------------------------------------------------------- account timeline

MAX_POINTS = 1500
SNAP_PAGE = 50


def _downsample(items: list, limit: int = MAX_POINTS) -> list:
    """Evenly thin a list to at most `limit` items, always keeping the first and the last."""
    n = len(items)
    if n <= limit:
        return items
    idx = sorted({round(i * (n - 1) / (limit - 1)) for i in range(limit)})
    return [items[i] for i in idx]


def _net_invested(session: Session, acc: Account, scope: int | None, share: Decimal, mvs: list,
                  labels: list[str], values: list, daily: bool) -> tuple[list, list]:
    """Stepped "net invested" series (first value + cumulative flows) and flow markers per chart label."""
    if not mvs:
        return [], []
    base_month = mvs[0].month
    base = Decimal(mvs[0].value_chf) * share
    base_end = month_end(base_month)
    flows = [(d, v) for d, v in flow_items(session, [acc.id], scope).get(acc.id, []) if d > base_end]
    inv: list[float | None] = []
    marks: list[dict | None] = [None] * len(labels)
    for i, lab in enumerate(labels):
        if values[i] is None:  # projection-only label
            inv.append(None)
            continue
        cut = date.fromisoformat(lab) if daily else month_end(date.fromisoformat(lab + "-01"))
        inv.append(float((base + sum((v for d, v in flows if d <= cut), Decimal(0))).quantize(Decimal("0.01"))))
    real = [i for i, v in enumerate(values) if v is not None]
    if real:
        for d, v in flows:
            key = d.isoformat() if daily else d.strftime("%Y-%m")
            idx = next((i for i in real if labels[i] >= key), None) if daily else (
                labels.index(key) if key in labels and values[labels.index(key)] is not None else None)
            if idx is None:
                continue
            m = marks[idx] or {"amount": 0.0, "text": []}
            m["amount"] += float(v)
            m["text"].append(f"{d.isoformat()} {'+' if v > 0 else ''}{int(v):,}".replace(",", "'"))
            marks[idx] = m
    return inv, marks


@router.get("/accounts/{account_id}", response_class=HTMLResponse)
def account_page(account_id: int, request: Request, rng_q: str = Query("all", alias="range"),
                 daily: int = 0, snaps: str = "",
                 session: Session = Depends(get_session)):
    acc = session.get(Account, account_id)
    if acc is None:
        raise HTTPException(status_code=404, detail="Account not found")
    rng = rng_q if rng_q in RANGES else "all"
    scope = _scope(request, session)
    share = Decimal(1) if scope is None else sum((Decimal(o.share) for o in acc.owners if o.person_id == scope),
                                                  Decimal(0))
    q = Decimal("0.01")

    mvs = session.execute(select(MonthlyValue).where(MonthlyValue.account_id == acc.id)
                          .order_by(MonthlyValue.month)).scalars().all()
    tracked = tracks_flows(acc)
    fm = flows_by_month(session, [acc.id], scope) if tracked else {}
    months: list[dict] = []
    prev: Decimal | None = None
    for m in mvs:
        v = (Decimal(m.value_chf) * share).quantize(q)
        d = None if prev is None else v - prev
        pct = None if not prev or d is None else d / prev * 100
        fl = fm.get(m.month, Decimal(0)).quantize(q) if tracked else None
        months.append({"month": m.month, "value": v, "estimated": bool(m.estimated), "note": m.source_note,
                       "delta": d, "pct": pct, "flow": fl,
                       "market": (d - fl) if tracked and d is not None else None})
        prev = v
    ch = deltas({m["month"]: m["value"] for m in months}, months[-1]["month"]) if months else None

    latest = latest_actual(session, acc.id)
    latest_value = Decimal(latest.value_chf) * share if latest else None

    n = RANGES[rng]
    shown = months[-n:] if n else months
    start = shown[0]["month"] if shown else None

    actual = session.execute(select(Snapshot).where(Snapshot.account_id == acc.id, Snapshot.kind == "actual")
                             .order_by(Snapshot.date)).scalars().all()
    proj = session.execute(select(Snapshot).where(Snapshot.account_id == acc.id, Snapshot.kind == "projection")
                           .order_by(Snapshot.date)).scalars().all()
    dense = len(actual) > len(months) + 1
    use_daily = bool(daily) and bool(actual)

    def fmt_key(d: date) -> str:
        return d.isoformat() if use_daily else d.strftime("%Y-%m")

    if use_daily:
        pts = _downsample([s for s in actual if start is None or s.date >= start])
        labels = [s.date.isoformat() for s in pts]
        values: list[float | None] = [float((Decimal(s.value_chf) * share).quantize(q)) for s in pts]
        est = [False] * len(pts)
        notes = [s.source for s in pts]
    else:
        labels = [m["month"].strftime("%Y-%m") for m in shown]
        values = [float(m["value"]) for m in shown]
        est = [m["estimated"] for m in shown]
        notes = [m["note"] for m in shown]
    pvals: dict[str, float] = {}
    for s in proj:
        if start is None or s.date >= start:
            pvals[fmt_key(s.date)] = float((Decimal(s.value_chf) * share).quantize(q))
    for k in sorted(pvals):
        if k not in labels:
            labels.append(k)
            values.append(None)
            est.append(False)
            notes.append("")
    order = sorted(range(len(labels)), key=lambda i: labels[i])
    labels, values, est, notes = ([x[i] for i in order] for x in (labels, values, est, notes))
    chart = {"labels": labels, "values": values, "estimated": est, "notes": notes,
             "projection": [pvals.get(k) for k in labels] if pvals else [], "daily": use_daily}
    bars = {"labels": [m["month"].strftime("%Y-%m") for m in shown],
            "values": [float(m["delta"]) if m["delta"] is not None else 0 for m in shown]}
    perf = None
    if tracked:
        bars["flows"] = [float(m["flow"]) for m in shown]
        bars["market"] = [float(m["market"]) if m["market"] is not None else 0 for m in shown]
        chart["net_invested"], chart["flow_marks"] = _net_invested(
            session, acc, scope, share, mvs, labels, values, use_daily)
        perf = performance_periods(session, scope, account_ids=[acc.id])

    snap_total = session.execute(select(func.count()).select_from(Snapshot)
                                 .where(Snapshot.account_id == acc.id)).scalar_one()
    snap_q = (select(Snapshot, Import.filename).outerjoin(Import, Snapshot.import_id == Import.id)
              .where(Snapshot.account_id == acc.id).order_by(Snapshot.date.desc(), Snapshot.id.desc()))
    if snaps != "all":
        snap_q = snap_q.limit(SNAP_PAGE)
    snap_rows = session.execute(snap_q).all()
    txs = session.execute(select(Transaction).where(Transaction.account_id == acc.id)
                          .order_by(Transaction.date.desc(), Transaction.id.desc()).limit(50)).scalars().all()
    pmap = {p.id: p for p in session.execute(select(Person)).scalars()}
    return render(request, session, "account.html", acc=acc, share=share, ch=ch, latest=latest,
                  latest_value=latest_value, perf=perf, months=list(reversed(shown)), acct_chart=chart, bars=bars, rng=rng,
                  ranges=list(RANGES), daily=use_daily, dense=dense, snap_rows=snap_rows,
                  snap_total=snap_total, show_all=snaps == "all", txs=txs, pmap=pmap, today=date.today())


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
def person_fetch(person_id: int, years: int | None = Query(None)):
    try:
        mod = importlib.import_module("app.services.ibkr_sync")
    except ImportError:
        return go("/settings", "IBKR sync is not installed")
    try:
        res = mod.sync_person(person_id, years=max(1, min(years, 10)) if years else None)
    except Exception as e:
        return go("/settings", f"IBKR fetch failed: {e}")
    return go("/settings", f"IBKR fetch done: {res}" if res else "IBKR fetch done")


@router.post("/settings/reparse")
def settings_reparse(session: Session = Depends(get_session)):
    res = imp_svc.reparse_imports(session)
    return go("/settings", f"Re-parse done: {imp_svc.format_reparse(res)}")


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
                    "external_ref": a.external_ref, "active": a.active, "asset_class": asset_class(a),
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


@router.post("/api/reparse")
def api_reparse(provider: str | None = None, session: Session = Depends(get_session)):
    """Re-read all stored confirmed uploads with the current importers and merge them again (idempotent)."""
    return imp_svc.reparse_imports(session, provider or None)


def _r2(v) -> float:
    return round(float(v), 2)


@router.get("/api/summary")
def api_summary(person_id: int | None = None, session: Session = Depends(get_session)):
    """Compact JSON for dashboards (e.g. Home Assistant REST sensors); optional person scope applies shares."""
    if person_id is not None and session.get(Person, person_id) is None:
        raise HTTPException(status_code=404, detail="Unknown person")
    t = current_totals(session, person_id)
    ch = changes(session, person_id)
    people = session.execute(select(Person).order_by(Person.id)).scalars().all()
    inv = performance_periods(session, person_id)

    def inv_out(p) -> dict:
        t = p["total"]
        return {
            "value_change": _r2(t.value_change) if t else None, "net_deposits": _r2(t.net_flows) if t else None,
            "market_gain": _r2(t.gain) if t else None,
            "market_gain_pct": _r2(t.gain_pct) if t and t.gain_pct is not None else None,
        }

    return {
        "as_of": date.today().isoformat(), "currency": "CHF",
        "net_worth": _r2(t.total), "assets": _r2(t.assets), "liabilities": _r2(t.liabilities),
        "liquid": _r2(t.liquid), "locked": _r2(t.locked),
        **{f"change_{k}": (_r2(ch[k]["chf"]) if ch[k] else None) for k in ("1m", "ytd", "1y")},
        "investments": {"ytd": inv_out(inv["ytd"]), "1y": inv_out(inv["1y"])},
        "by_class": {c: _r2(t.by_class[c]) for c in CLASSES},
        "by_pillar": {k: _r2(v) for k, v in t.by_pillar.items()},
        "by_provider": {k: _r2(v) for k, v in t.by_provider.items()},
        "persons": [{"id": p.id, "name": p.name, "net_worth": _r2(current_totals(session, p.id).total)}
                    for p in people if person_id is None or p.id == person_id],
        "accounts": [{"id": r.account.id, "name": r.account.name, "provider": r.account.provider,
                      "pillar": r.account.pillar, "value": _r2(r.value),
                      "as_of": r.date.isoformat() if r.date else None} for r in t.rows],
    }
