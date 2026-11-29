# swisswealth

Local, self-hosted Swiss household wealth tracker (IBKR, VIAC, PostFinance, neon, AXA BVG).
Single container, SQLite, fully offline: no CDN, no telemetry. All assets (HTMX, Chart.js) are vendored.

## Quick start

```bash
cp .env.example .env        # optionally set SECRET_KEY (see file)
docker compose up -d --build
open http://127.0.0.1:8080
```

The image `ghcr.io/ecyshor/swisswealth` is private; to pull it instead of building run
`docker login ghcr.io` with a personal access token that has `read:packages`, then `docker compose pull`.

Data lives in `./data` (`wealth.db`, `uploads/`, and `secret.key` if no `SECRET_KEY` is set). Back this folder up.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate   # Python 3.12+
pip install -e '.[dev]'
pytest -q && ruff check .
DATA_DIR=./data uvicorn app.main:create_app --factory --reload --port 8080
```

## Architecture

- `app/main.py` FastAPI factory (`create_app`), `/healthz`, static mount, `create_all` + scheduler on startup.
- `app/models.py` SQLAlchemy 2 models: Person, Account (+ AccountOwner shares), Import, Snapshot, Position,
  Transaction, FxRate, MonthlyValue (cache).
- `app/services/imports.py` upload -> detect -> preview -> confirm/merge. Idempotent; manual snapshots are never
  overwritten; a newer document wins over an older one.
- `app/services/monthly.py` month-end series (exact from snapshots/transactions, otherwise interpolated or carried
  forward and flagged `estimated`). `app/services/networth.py` household / per-person totals and changes.
- `app/web/` Jinja2 + HTMX pages; charts get their data from JSON blocks rendered by `static/app.js`.
- Person switcher: `?p=<person_id>` (cookie-persisted), absent = household. Joint accounts are counted once in the
  household and split by share per person.

## Importer contract

Implement `app.importers.base.Importer` (`provider`, `detect(filename, data)`, `parse(filename, data) -> ImportResult`)
and call `register(YourImporter())` from `app/importers/__init__.py`. A parser returns `ParsedAccount`s (with
`ParsedSnapshot`s, optional `ParsedPosition`s and `ParsedTransaction`s) plus optional FX rates; the pipeline handles
matching (provider + `external_ref`), CHF conversion, merging and the monthly rebuild.
`GenericCsvImporter` (columns `date,account,value,currency`) is the reference implementation.

## PostFinance

Statement PDFs (`REP_P_*`), yearly interest statements (`TAX_P_*`), e-finance CSV exports and camt.053 XML are
supported. Credit cards and loans use pillar `liability` (snapshots stored negative; net worth = assets - liabilities).

TODO: credit card bills (PostFinance Card) - pending sample.
