# swisswealth

A self-hosted net-worth tracker for Swiss households. It reads the statements your banks, broker,
3a provider and pension fund already give you, and turns them into a month-by-month history of
your wealth across all three pillars.

It runs as a single Docker container with SQLite. Everything stays on your machine: no cloud
service, no bank passwords, no CDN, no telemetry. The only outbound call is the optional daily
Interactive Brokers sync, made with a read-only Flex token you create yourself.

## What it offers

- **One view across providers.** Interactive Brokers, PostFinance, VIAC (pillar 3a), AXA and
  Swiss Life (pillar 2 / BVG pension funds) are imported automatically. Any other account can use the generic
  CSV import or manual snapshots.
- **Swiss pillars.** Each account is tagged as free assets, pillar 3a, pillar 2, vested benefits or
  liability. The dashboard splits net worth by type, by pillar, by provider and into available now vs. locked.
- **Cash, securities, pension.** The dashboard has a "By type" breakdown and the History page a stacked chart and a
  "By type" table. Bank accounts are cash, VIAC / AXA / Swiss Life and pillar 3a / 2 / vested accounts are pension,
  and IBKR accounts are securities minus their cash balance (read from the Flex statement's `cash` field; re-run
  "Re-parse" in Settings to fill it for older imports). Override the type per account on the Accounts page.
- **Savings.** The Savings page (`/savings`) and the dashboard show what you actually saved, per month and per
  year: the change in the balance of your bank accounts and debts, plus net deposits into tracked investment
  accounts (IBKR, VIAC). Moving money from the bank to your broker or pillar 3a is saving, never spending, and
  market gains are not counted. Months that are missing a bank statement (balance carried forward) or are not
  over yet are marked incomplete and left out of the totals; money in, money out and the savings rate are only
  shown for months whose bookings fully explain the balance change. Caveat: for foreign-currency bank accounts
  the balance change includes exchange-rate moves, which are not saving either.
- **Month-over-month history.** The History page has one row per month: one column per account, the total,
  and the change in CHF and %. It includes yearly summary rows, a 1Y / 3Y / 5Y / all range picker and CSV
  export.
- **A timeline per account.** Click an account name to open its page (`/accounts/<id>`): a value chart with
  estimated months drawn dashed, month-over-month changes, the monthly table, every stored snapshot and the
  latest transactions. Accounts with dense data (such as daily IBKR NAV) can switch to a daily view.
  Values follow the person switcher.
- **History from documents.** Imports keep every dated value a document contains, not just the latest one:
  - **IBKR:** daily NAV for the whole statement period.
  - **PostFinance:** the opening and closing balance of each statement, plus every booking.
  - **VIAC:** every half-yearly reporting.
  - **AXA:** current and prior-year retirement savings.
  - **Swiss Life:** retirement savings at each date a certificate lists.

  Uploading a few years of statements therefore gives you a few years of history immediately.
- **Estimated months are visible.** A month with no statement value is estimated:
  - interpolated between two known points, or
  - carried forward from the last one.

  These months are marked as estimated in the History table, with a tooltip giving the source.
  Known months come straight from a statement or the daily NAV.
- **Several people, shared accounts.** Add each person in the household. An account can be owned by
  one person or split between several (for example 50/50). A switcher shows the whole household or one
  person; joint accounts are counted once in the household and split by share per person.
- **Liabilities.** Credit cards and loans are tracked as negative balances, and net worth is
  assets minus liabilities.
- **Retirement projection.** The projected BVG retirement capital from the AXA certificate is stored as a
  projection and never counted in totals. It is not charted yet.
- **Safe re-imports.** Uploading the same file twice changes nothing, a newer document wins over an older
  one for the same date, and manual entries are never overwritten. Each upload shows a preview of what
  will be added or changed before you confirm.
- **Zip uploads.** Drop the zip bundles that VIAC or PostFinance give you directly; each file inside is
  imported.
- **CHF everywhere.** Foreign-currency values are converted to CHF with the FX rates from the IBKR
  statements.

## Supported documents

| Provider | What to upload | What you get |
|---|---|---|
| Interactive Brokers | Activity Flex Query XML, or automatic daily sync via the Flex Web Service | Daily NAV in base currency, open positions, FX rates |
| PostFinance | Monthly account statement PDFs (`REP_P_…`), yearly interest statements (`TAX_P_…`), e-finance CSV export, camt.053 XML | Opening and closing balances, every booking, year-end balances |
| VIAC | Portfolio reporting PDFs (half-yearly / yearly) | Value per 3a portfolio at each reporting date, positions |
| AXA (BVG) | Pension fund certificate PDF (*Vorsorgeausweis*), English or German | Retirement savings at the certificate date and the prior year-end, projected retirement capital |
| Swiss Life (BVG) | Pension certificate PDF (*Vorsorgeausweis*, German), including "Couvert" bundles | Retirement savings at the dates listed on the certificate, projected retirement capital |
| Any bank (ISO 20022) | camt.053 XML | Closing balances and bookings |
| Anything else | CSV with columns `date,account,value,currency`, or manual snapshots in the UI | Values at the dates you provide |

VIAC deposit confirmations are imported as deposits (no balance), so the app can show market gain
excluding your contributions, like for IBKR; download them together with the reportings. VIAC tax
certificates are recognised but skipped, because they contain no balance. The AXA certificates are scanned images: they are read with OCR (tesseract, included in the
image), so check the imported values once.

## Setup

### 1. Run the container

With Docker Compose (the repository's `docker-compose.yml` does the same):

```yaml
services:
  swisswealth:
    image: ghcr.io/ecyshor/swisswealth:latest
    ports:
      - "127.0.0.1:8080:8080"   # drop 127.0.0.1 to reach it from other machines on your LAN
    environment:
      - TZ=Europe/Zurich
    volumes:
      - ./data:/data
    restart: unless-stopped
```

```bash
docker compose up -d
```

Then open http://127.0.0.1:8080. Images are published for `linux/amd64` and `linux/arm64` (so a
Raspberry Pi or most NAS boxes work). `:latest` follows the main branch; pushing a `vX.Y.Z` tag
publishes versioned images.

The container runs as UID 10001. If you bind-mount a host folder for `/data`, make it writable for
that user first:

```bash
mkdir -p data && sudo chown 10001:10001 data
```

To build the image yourself instead: `docker compose up -d --build`.

### 2. Back up `/data`

All state lives in the data volume:

- `wealth.db`: the database.
- `uploads/`: the original uploaded files, kept so they can be re-parsed later.
- `secret.key`: the key that encrypts stored IBKR tokens. It is generated on first start unless you
  set `SECRET_KEY` (see `.env.example`).

Back up the whole folder. Without `secret.key` you only lose the stored IBKR tokens; you can enter
them again.

### 3. Add people and import statements

1. **Settings → Persons:** add everyone in the household.
2. **Import:** drag in statements (PDF, XML, CSV or zip). The preview lists each detected account:
   - Link it to an existing account, or create a new one and choose its owners and shares.
   - It shows how many history points will be added or changed.

   Then confirm. Later files for the same account are matched automatically (by IBAN, portfolio
   number, policy number or IBKR account ID).
3. **Accounts:** check the pillar and liquidity of each account, and add manual snapshots for anything
   without an importer.

Where to get the files:

- **PostFinance (e-finance):** download the account statement PDFs from the document archive, or
  export bookings as CSV or camt.053.
- **VIAC:** in the web app, go to Documents, filter for reportings and download them, and the deposit
  confirmations as well (a zip of the selection works).
- **AXA:** download the pension fund certificates from the myAXA portal.
- **Swiss Life:** download the BVG certificates from the Swiss Life customer portal (Dokumente →
  Vorsorgeausweis). "Couvert" entries download as bundles, which is fine.
- **Interactive Brokers:** see below.

### 4. Interactive Brokers (optional, automatic)

1. In the IBKR Client Portal, open **Performance & Reports → Flex Queries** and create an
   **Activity Flex Query** with these sections:
   - Equity Summary in Base
   - Open Positions (summary)
   - Conversion Rates
   - **Cash Transactions** (needed for deposits and withdrawals; recommended)
   - **Change in NAV** (recommended)
   - Cash Report (optional)

   Format **XML**, period **Last 365 calendar days**.
2. Under **Flex Web Service Configuration**, enable the service and generate a token.
3. In swisswealth, open **Settings → IBKR** for the account's owner and enter the token and the
   query ID. The token is stored encrypted.

The app then fetches the statement daily at 07:00 Europe/Zurich. **Fetch IBKR now** runs it on demand.

IBKR limits a Flex statement to 365 days. For older history, click **Fetch IBKR history (6 years)**
in Settings: it fetches consecutive 365-day windows back from today (pausing between requests and
backing off when IBKR throttles) until six years are covered or IBKR has no statement left. It can take
a minute and is safe to repeat. Alternatively, run the query in the Client Portal for each past year
(custom date range) and upload the XML files on the Import page.

**Re-parse.** Re-uploading a file that was already imported is skipped, so after an update that makes
the importers extract more (for example IBKR deposits), click **Re-parse stored statements** in Settings
(or `POST /api/reparse`). It re-reads every stored original into the existing accounts; it is safe to repeat.

**Deposits and market gain.** Deposits and withdrawals (the `Deposits/Withdrawals` cash transactions)
are stored separately from the NAV series. The IBKR account page then shows, for YTD, 1 year and
all time, how much of the value change is deposits and how much is market gain (value change minus net
deposits, with a time-weighted percentage). The value chart gets a "net invested" line with deposit
markers, the monthly bars and table are split into deposits and market gain, and the dashboard and
`/api/summary` (`investments`) report the YTD and 1-year market gain. Dividends, taxes, interest and fees
count as part of the investment result. Re-import or fetch history once after upgrading to get past deposits.

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `DATA_DIR` | `/data` in the image | Where the database, uploads and key are stored |
| `SECRET_KEY` | generated into `$DATA_DIR/secret.key` | Fernet key used to encrypt IBKR tokens |
| `TZ` | `Europe/Zurich` | Timezone for the daily sync |
| `SWISSWEALTH_DISABLE_SCHEDULER` | unset | Set to `1` to turn off the daily IBKR sync |

There is no login. Run it on a trusted network, or put it behind a reverse proxy that handles
authentication.

## API and agent skill

Two JSON endpoints support scripts and agents:

- `GET /api/accounts`: every account with its provider, external reference and the date of its newest value.
- `POST /api/import`: multipart `files` (zips allowed), plus an optional `person_id`. It imports and confirms
  in one step:
  - Accounts that already exist are merged.
  - Unknown accounts are created for `person_id`, or left for review on the Import page if no
    `person_id` is given.
  - Each file gets a status: `imported`, `duplicate`, `needs_review`, `no_accounts` or `failed`.

```bash
curl -F files=@statement.pdf -F files=@reportings.zip http://127.0.0.1:8080/api/import
```

`.claude/skills/update-statements/` is a Claude Code skill that uses these endpoints. It checks
which accounts need newer data, downloads the missing statements from each provider in your Chrome
(Claude in Chrome; you sign in yourself), and imports them. Ask Claude Code, run from this
repository, to "update swisswealth".

## Home Assistant

`GET /api/summary` returns the current totals as JSON: net worth, assets, liabilities, liquid and locked
amounts, the 1M / YTD / 1Y changes, splits by type (`by_class`: cash, securities, pension), pillar and provider, per-person net worth and every account.
Amounts are CHF rounded to two decimals. Add `?person_id=<id>` to scope everything to one person
(shares applied). A change is `null` when there is not enough history yet.

A REST sensor in `configuration.yaml`:

```yaml
rest:
  - resource: http://<host>:8080/api/summary
    scan_interval: 3600
    sensor:
      - name: "Net worth"
        value_template: "{{ value_json.net_worth }}"
        unit_of_measurement: CHF
        state_class: measurement
      - name: "Net worth change 1M"
        value_template: "{{ value_json.change_1m }}"
        unit_of_measurement: CHF
        state_class: measurement
      - name: "Pillar 3a"
        value_template: "{{ value_json.by_pillar['3a'] }}"
        unit_of_measurement: CHF
        state_class: measurement
```

Because the sensors have a `state_class`, Home Assistant records long-term statistics for them, which
gives you a history graph without any extra setup.

## Limitations

- **neon:** there is no importer yet. Use manual snapshots or the generic CSV import.
- **PostFinance credit card bills:** no importer yet. A credit card can be tracked as a `liability`
  account with manual snapshots.
- **Parser testing:** the PDF parsers were built against English-language statements. German and
  French labels are supported but tested less.
- **Format changes:** a provider changing its document layout can break a parser. Manual snapshots
  always work as a fallback.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate   # Python 3.12+
pip install -e '.[dev]'
pytest -q && ruff check .
DATA_DIR=./data uvicorn app.main:create_app --factory --reload --port 8080
```

Without a local Python, run the same commands in a container: `scripts/dev.sh "pytest -q && ruff check ."`.

The committed test fixtures are synthetic. To also run the parsers over your own documents, put them
in `<dir>/<provider>/` (`ibkr`, `postfinance`, `viac`, `axa`, `swisslife`) and set `SWISSWEALTH_SAMPLES=<dir>`.
Those tests are skipped when the variable is unset. Keep real statements out of the repository.

### Architecture

- **`app/main.py`:** the FastAPI app factory (`create_app`) and `/healthz`. It creates tables and
  starts the scheduler on startup.
- **`app/models.py`:** SQLAlchemy 2 models:
  - Person
  - Account, with AccountOwner shares
  - Import
  - Snapshot (`actual` or `projection`)
  - Position
  - Transaction
  - FxRate
  - MonthlyValue (a cache of the monthly series)
- **`app/services/imports.py`:** the import pipeline (upload → detect → preview → confirm/merge). It
  is idempotent; manual snapshots are never overwritten, and a newer document wins over an older one.
- **`app/services/monthly.py`:** the month-end series per account:
  - Cash accounts: rebuilt from bookings anchored on statement balances.
  - Other accounts: taken from snapshots, interpolated or carried forward otherwise, and flagged as
    `estimated`.
- **`app/services/networth.py`:** household and per-person totals and changes.
- **`app/services/ibkr_client.py`, `ibkr_sync.py`, `app/scheduler.py`:** the Flex Web Service client
  and the daily sync.
- **`app/web/`:** Jinja2 + HTMX pages. Chart.js and htmx are vendored in `static/vendor/`.

### Adding an importer

Implement `app.importers.base.Importer`:
- `provider`
- `detect(filename, data)`: cheap and specific.
- `parse(filename, data) -> ImportResult`: pure, with no database access.

Register it with `register(...)` and import the module in `app/importers/__init__.py`.

A parser returns `ParsedAccount`s with a stable `external_ref` (IBAN, portfolio or policy number).
Each account carries `ParsedSnapshot`s, plus optional `ParsedPosition`s and `ParsedTransaction`s.
A parser can also return FX rates. The pipeline handles account matching, CHF conversion, merging
and the monthly rebuild.

`GenericCsvImporter` is the smallest reference implementation.
