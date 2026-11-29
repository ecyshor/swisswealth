---
name: update-statements
description: Download the latest statements from the providers configured in a running swisswealth instance (IBKR, PostFinance, VIAC, AXA, Swiss Life) with Claude in Chrome and import them through the swisswealth API. Use when asked to update, refresh or sync swisswealth, net worth, or "the wealth tracker" with new statements.
---

# Update swisswealth with new statements

The goal is to bring every configured account up to date. You:
1. read what the app already has,
2. download only the newer documents from each provider in the user's Chrome,
3. upload them to the app's import API,
4. report what changed.

## Rules

- **Sign-in:** the user signs in to every provider themselves. Never read passwords from a password
  manager, never type credentials, never handle one-time codes. If a sign-in page appears, ask the
  user to sign in and wait.
- **Downloads:** before downloading, tell the user which documents (type and date range) and from
  which site, and get a yes. One yes per provider is enough.
- **Payment and settings:** never order paid documents, such as older PostFinance statements, and
  never change account settings.
- **Privacy:** the downloaded files are the user's private financial data.
  - Save them into a new, empty directory outside any git repository, for example
    `$(mktemp -d)/<provider>/`.
  - Never commit them.
  - Never quote amounts or account numbers in your summary beyond what the user needs.
  - Delete the directory at the end unless the user wants to keep it.

## 1. Find the app and what it already has

- **App URL:** the base URL is `$SWISSWEALTH_URL`. If that is unset, ask the user for it.
- **Accounts:** run

  ```bash
  curl -s "$SWISSWEALTH_URL/api/accounts"
  ```

  This returns every account with its `provider`, `name`, `external_ref` and `last_snapshot` (the
  ISO date of its newest value).
- **Providers to update:** only those with at least one active account. Note the oldest
  `last_snapshot` per provider: that is where downloading starts.
- **No accounts yet:** if there are none, it's a first import. Ask the user which providers to fetch
  and how far back, and suggest 5 years.

## 2. Download per provider

Use Claude in Chrome. Open one new tab per provider and close it when done. Portals change; if the
steps below no longer match, find the equivalent page, and stop and ask after 2–3 failed attempts.

- **IBKR (Interactive Brokers):**
  - **Token configured:** prefer the built-in sync. If the person has a Flex token in the app
    (Settings → IBKR), trigger it with `curl -s -X POST "$SWISSWEALTH_URL/settings/persons/<id>/fetch"`.
    That is enough when the gap is under a year.
  - **No token, or gap over a year:** in the Client Portal, open Performance & Reports → Flex
    Queries. Run the Activity Flex Query that has Equity Summary in Base, Open Positions and
    Conversion Rates, with format XML and a custom date range. Use one run per calendar year, since
    IBKR caps a run at 365 days. Save each as `flex_<year>.xml`.
- **PostFinance (e-finance):**
  - Go to Documents (the document archive) and filter for account statements (`REP_P_…` PDFs).
  - Also take the yearly interest statements (`TAX_P_…`) dated after `last_snapshot`.
  - Selecting several documents downloads them as one zip, which is fine.
  - Statements older than about two years must be ordered for a fee: skip them and tell the user.
- **VIAC:** in the web app's Documents page:
  - VIAC files scheduled reportings only at fixed dates (half-yearly or yearly), so the newest
    one can be months old. To get a current value, click **Create reporting**, pick today as the
    target date and create it. It is free and appears in the list as "Manual reporting" after a
    minute or two (reload the page). Do this once per login; it covers all of that person's 3a
    portfolios.
  - Filter for reportings dated after `last_snapshot` and download them. Selecting all and
    downloading as a zip works.
  - Also download the deposit confirmations dated after `last_snapshot`: they are imported as
    deposits, which lets the app separate contributions from market gain (needed, no longer
    optional). Tax certificates hold no balance and the importer skips them, so they stay optional.
- **AXA (BVG pension fund, myAXA):** under documents, download the pension fund certificates dated
  after `last_snapshot`. Chrome may block repeated downloads from the site; ask the user to allow
  multiple downloads, then remove byte-identical ` (1)` duplicates.
- **Swiss Life (BVG pension fund):** customer portal swisslife.ch/de/kundenportal.html, then Dokumente;
  download the certificates (Vorsorgeausweis) dated after `last_snapshot` with the download icon in each row.
  "Couvert" rows have their own download button and give a bundle PDF; that is fine, all certificates in it
  are read. Put them in the `swisslife` subdirectory.

Move each file from the Downloads folder into the provider subdirectory of your temp directory.

## 3. Import

Upload everything in one or a few calls. Zip files are expanded server-side.

```bash
curl -s -X POST "$SWISSWEALTH_URL/api/import" $(for f in "$DIR"/*/*; do printf -- '-F files=@%q ' "$f"; done)
```

Add `-F person_id=<id>` only when new accounts should be created and owned 100% by that person. Use
it for a first import, or for a new portfolio of a known person. Find person ids on the Settings
page, and ask the user if it's unclear. Without it, a file with an unknown account is left for review.

Each result has a `status`:

- `imported`: merged. `stats` counts new and changed snapshots and transactions.
- `duplicate`: this exact file was already imported. Fine.
- `needs_review`: it contains an account the app doesn't know. Tell the user to confirm it on the
  Import page (where they can choose owners and shares), or re-run with `person_id`.
- `no_accounts`: a document with no account data, such as a VIAC tax certificate. Fine.
- `failed`: no importer recognised the file, or parsing failed. Report the file name and `error`;
  if a provider changed its format, suggest a manual snapshot.

Also show any `warnings`. AXA certificates are read with OCR, so ask the user to check the value
once.

## 4. Verify and report

Run `curl -s "$SWISSWEALTH_URL/api/accounts"` again and compare `last_snapshot` per account with
step 1. Report briefly:
- per provider: files downloaded and imported, and the new latest date;
- anything needing the user: `needs_review` files, failures, older history that would cost money;
- a reminder to delete or keep the temp directory, which you delete by default.
