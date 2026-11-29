"""PostFinance importers: account statement PDF, interest statement PDF, e-finance CSV and camt.053 XML.

PDF layout (learned from real statements, English/German/French labels supported):
a header row ``Date | Text | Credit | Debit | Value | Balance`` followed by an opening balance row
(``<date> Account balance <amount>``), booking rows and a closing balance row. A booking is anchored by a value
date in the value column; the amount sits right-aligned under the Credit or the Debit header (that is the only
reliable sign indicator), the running balance is only printed on the last booking of a day. Detail lines follow
their booking. Bookings without their own date repeat the previous date. Text is parsed with word coordinates.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from app.importers.base import ImportResult, ParsedAccount, ParsedSnapshot, ParsedTransaction, register

PROVIDER = "postfinance"
ZERO = Decimal(0)

# ------------------------------------------------------------------ helpers

_SEP = "'’    "
_NUM_RE = re.compile(r"^[-+]?\d[\d'’]*(?:\.\d+)?-?$")
_DATE_RE = re.compile(r"^(\d{1,2})[./](\d{1,2})[./](\d{2}|\d{4})$")
_IBAN_RE = re.compile(r"\b((?:CH|LI)\d{2}(?: ?[0-9A-Z]{4}){4} ?[0-9A-Z])\b")
_IBAN_LABELLED_RE = re.compile(r"\bIBAN:?\s+" + _IBAN_RE.pattern)
_BAL_LABEL = r"(?:Account balance|Kontostand|Saldo(?: Konto)?|Solde(?: du compte)?|Etat du compte)"


def parse_amount(raw: str) -> Decimal:
    """`1'234.56`, `1 234.56`, `-1'234.56`, `1'234.56-` -> Decimal."""
    s = raw.strip()
    for ch in _SEP:
        s = s.replace(ch, "")
    neg = s.startswith("-") or s.endswith("-")
    s = s.strip("-+").replace(",", ".") if s.count(",") == 1 and "." not in s else s.strip("-+")
    try:
        v = Decimal(s)
    except InvalidOperation as e:
        raise ValueError(f"not an amount: {raw!r}") from e
    return -v if neg else v


def parse_date(raw: str) -> date:
    s = raw.strip()
    if re.fullmatch(r"\d{8}", s):
        return date(int(s[:4]), int(s[4:6]), int(s[6:]))
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", s):
        return date.fromisoformat(s[:10])
    m = _DATE_RE.match(s)
    if not m:
        raise ValueError(f"not a date: {raw!r}")
    d, mo, y = int(m[1]), int(m[2]), int(m[3])
    return date(y + 2000 if y < 100 else y, mo, d)


def _is_date(s: str) -> bool:
    return bool(_DATE_RE.match(s))


def norm_iban(raw: str) -> str:
    return re.sub(r"\s+", "", raw).upper()


def _account(iban: str | None, ccy: str, name_hint: str = "") -> ParsedAccount:
    tail = iban[-4:] if iban else name_hint
    return ParsedAccount(
        provider=PROVIDER,
        external_ref=iban,
        name=f"PostFinance {tail}".strip(),
        currency=ccy,
        pillar="free",
        liquid=True,
    )


def _is_pdf(data: bytes) -> bool:
    return data[:5] == b"%PDF-"


# ------------------------------------------------------------------ PDF primitives

_CREDIT = {"credit", "crédit", "gutschrift", "accredito"}
_DEBIT = {"debit", "débit", "lastschrift", "addebito"}
_BALANCE = {"balance", "saldo", "solde"}
_TEXT = {"text", "texte", "testo"}
_STOP = ("total", "summe", "totaux", "totale", "please", "bitte", "veuillez", "si prega")
_END = ("please", "bitte", "veuillez", "si prega")

_STATEMENT_RE = re.compile(r"account statement|kontoauszug|relev[ée] de compte|extrait de compte|estratto conto", re.I)
_INTEREST_RE = re.compile(r"interest statement|zinsausweis|relev[ée] d.int[ée]r[êe]ts|attestation d.int[ée]r[êe]ts", re.I)


def _first_page_text(data: bytes) -> str:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return (pdf.pages[0].extract_text() or "") if pdf.pages else ""


def _header_info(text: str) -> tuple[str | None, str]:
    m = _IBAN_LABELLED_RE.search(text)  # not any IBAN: bookings list counterparty IBANs too
    iban = norm_iban(m[1]) if m else None
    ccy = "CHF"
    if m:
        after = text[m.end() : m.end() + 12]
        c = re.match(r"\s*([A-Z]{3})\b", after)
        if c:
            ccy = c[1]
    return iban, ccy


def _numbers(words: list[dict]) -> list[tuple[Decimal, float, list[dict]]]:
    """Amount tokens in a row, merging thousand groups ("1" "234.56"). -> (value, x1, words)."""
    out: list[tuple[Decimal, float, list[dict]]] = []
    ws = sorted(words, key=lambda w: w["x0"])
    i = 0
    while i < len(ws):
        group = [ws[i]]
        j = i
        if re.fullmatch(r"\d{1,3}", ws[i]["text"]):
            while (
                j + 1 < len(ws)
                and re.fullmatch(r"\d{3}(?:\.\d\d)?-?", ws[j + 1]["text"])
                and ws[j + 1]["x0"] - ws[j]["x1"] < 8
            ):
                j += 1
                group.append(ws[j])
                if "." in ws[j]["text"]:
                    break
        joined = "".join(g["text"] for g in group)
        if re.fullmatch(r"[\d'’]+\.\d\d-?", joined):
            out.append((parse_amount(joined), group[-1]["x1"], group))
            i = j + 1
        else:
            i += 1
    return out


def _rows(page) -> list[list[dict]]:
    words = [w for w in page.extract_words() if w["x0"] >= 55]
    words.sort(key=lambda w: (w["top"], w["x0"]))
    rows: list[list[dict]] = []
    top = -100.0
    for w in words:
        if w["top"] - top > 3:
            rows.append([])
            top = w["top"]
        rows[-1].append(w)
    for r in rows:
        r.sort(key=lambda w: w["x0"])
    return rows


def _columns(row: list[dict]) -> dict[str, float] | None:
    cols: dict[str, float] = {}
    for w in row:
        t = w["text"].lower().rstrip(":")
        if t in _CREDIT:
            cols["credit"] = w["x1"]
        elif t in _DEBIT:
            cols["debit"] = w["x1"]
        elif t in _BALANCE:
            cols["balance"] = w["x1"]
        elif t in _TEXT:
            cols["text"] = w["x0"]
    return cols if {"credit", "debit", "balance", "text"} <= cols.keys() else None


class _Booking:
    def __init__(self, d: date, amount: Decimal, balance: Decimal | None, parts: list[str]):
        self.date, self.amount, self.balance, self.parts = d, amount, balance, parts


def _parse_statement_pdf(data: bytes) -> tuple[ParsedAccount, list[str]]:
    import pdfplumber

    warnings: list[str] = []
    bookings: list[_Booking] = []
    balances: list[tuple[date, Decimal, int]] = []  # (date, balance, number of bookings before it)
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        first_text = (pdf.pages[0].extract_text() or "") if pdf.pages else ""
        iban, ccy = _header_info(first_text)
        cur_date: date | None = None
        cur: _Booking | None = None
        done = False
        for page in pdf.pages:
            if done:
                break
            rows = _rows(page)
            cols = None
            start = 0
            for i, r in enumerate(rows):
                cols = _columns(r)
                if cols:
                    start = i + 1
                    break
            if not cols:
                continue
            tol = 6.0
            for r in rows[start:]:
                if r[0]["top"] > 790 and any(w["text"].lower().startswith(("page", "seite")) for w in r):
                    continue  # footer
                nums = _numbers([w for w in r if w["x0"] > cols["text"] + 100])
                left = [w for w in r if _is_date(w["text"]) and w["x1"] < cols["text"] + 5]
                vdate = [w for w in r if _is_date(w["text"]) and w["x0"] >= cols["debit"] - 5 and w not in left]
                amount: Decimal | None = None
                balance: Decimal | None = None
                used: set[int] = set()
                for v, x1, ws in nums:
                    if abs(x1 - cols["credit"]) <= tol:
                        amount, used = abs(v), used | {id(w) for w in ws}
                    elif abs(x1 - cols["debit"]) <= tol:
                        amount, used = -abs(v), used | {id(w) for w in ws}
                    elif abs(x1 - cols["balance"]) <= tol:
                        balance, used = v, used | {id(w) for w in ws}
                text_words = [
                    w for w in r if w not in left and w not in vdate and id(w) not in used and w["x0"] >= cols["text"] - 3
                ]
                text = " ".join(w["text"] for w in text_words).strip()
                if left:
                    try:
                        cur_date = parse_date(left[0]["text"])
                    except ValueError:
                        pass
                low = text.lower()
                if not vdate and not left and low.startswith(_STOP):
                    if low.startswith(_END):
                        done = True
                        break
                    if nums:  # "Total" row
                        cur = None
                        continue
                if vdate and amount is not None:
                    if cur_date is None:
                        warnings.append("booking without date skipped")
                        cur = None
                        continue
                    cur = _Booking(cur_date, amount, balance, [text] if text else [])
                    bookings.append(cur)
                elif left and balance is not None and not vdate and amount is None:
                    balances.append((parse_date(left[0]["text"]), balance, len(bookings)))
                    cur = None
                elif cur is not None and text:
                    cur.parts.append(text)

    acc = _account(iban, ccy)
    if not balances:
        warnings.append("no balance rows found")
    opening = balances[0] if len(balances) >= 2 else None
    closing = balances[-1] if balances else None
    if len(balances) == 1:
        warnings.append("only one balance row found; treated as closing balance")
    for b in (opening, closing):
        if b:
            acc.snapshots.append(ParsedSnapshot(date=b[0], value_native=b[1], currency=ccy))
    # transactions + running balance check
    running = opening[1] if opening else None
    for bk in bookings:
        desc = re.sub(r"\s+", " ", " ".join(bk.parts)).strip()[:300] or "Booking"
        acc.transactions.append(ParsedTransaction(bk.date, bk.amount, ccy, desc, bk.balance))
        if running is not None:
            running += bk.amount
            if bk.balance is not None and running != bk.balance:
                warnings.append(f"balance mismatch at {bk.date.isoformat()}: computed {running}, statement {bk.balance}")
                running = bk.balance
    if running is not None and closing and running != closing[1]:
        warnings.append("closing balance does not match opening balance plus bookings")
    return acc, warnings


class PostFinanceStatementPdfImporter:
    provider = PROVIDER

    def detect(self, filename: str, data: bytes) -> bool:
        if not _is_pdf(data):
            return False
        try:
            text = _first_page_text(data)
        except Exception:
            return False
        if not text.strip():
            return filename.upper().startswith("REP_P_")
        return "postfinance" in text.lower() and bool(_STATEMENT_RE.search(text)) and not _INTEREST_RE.search(text)

    def parse(self, filename: str, data: bytes) -> ImportResult:
        acc, warnings = _parse_statement_pdf(data)
        if not acc.external_ref:
            warnings.append("IBAN not found")
        return ImportResult(provider=PROVIDER, accounts=[acc], warnings=warnings)


class PostFinanceInterestPdfImporter:
    provider = PROVIDER

    def detect(self, filename: str, data: bytes) -> bool:
        if not _is_pdf(data):
            return False
        try:
            text = _first_page_text(data)
        except Exception:
            return False
        if not text.strip():
            return filename.upper().startswith("TAX_P_")
        return "postfinance" in text.lower() and bool(_INTEREST_RE.search(text))

    def parse(self, filename: str, data: bytes) -> ImportResult:
        import pdfplumber

        with pdfplumber.open(io.BytesIO(data)) as pdf:
            text = "\n".join((p.extract_text() or "") for p in pdf.pages)
        iban, ccy = _header_info(text)
        acc = _account(iban, ccy)
        warnings: list[str] = []
        seen: dict[date, Decimal] = {}
        pat = re.compile(rf"^(\d{{2}}\.\d{{2}}\.\d{{4}})\s+{_BAL_LABEL}\s+(-?[\d'’   ]+\.\d\d-?)\s*$", re.M | re.I)
        for m in pat.finditer(text):
            seen.setdefault(parse_date(m[1]), parse_amount(m[2]))
        for d, v in sorted(seen.items()):
            acc.snapshots.append(ParsedSnapshot(date=d, value_native=v, currency=ccy))
        if not acc.snapshots:
            warnings.append("no balance found in interest statement")
        if not iban:
            warnings.append("IBAN not found")
        return ImportResult(provider=PROVIDER, accounts=[acc], warnings=warnings)


# ------------------------------------------------------------------ e-finance CSV

_CSV_TEXT_KEYS = ("avisierungstext", "texte d'avis", "texte de l'avis", "notification text", "advice text", "avis")


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _csv_header_cols(cells: list[str]) -> dict[str, int] | None:
    cols: dict[str, int] = {}
    for i, raw in enumerate(cells):
        c = raw.strip().lower()
        if not c:
            continue
        if c.startswith(("buchungsdatum", "booking date", "date de comptabilisation", "date comptable")) or c == "datum":
            cols.setdefault("date", i)
        elif c.startswith(("valuta", "valeur", "value date")):
            cols.setdefault("value", i)
        elif c.startswith(("gutschrift", "crédit", "credit")):
            cols.setdefault("credit", i)
        elif c.startswith(("lastschrift", "débit", "debit")):
            cols.setdefault("debit", i)
        elif c.startswith(("saldo", "solde", "balance")):
            cols.setdefault("balance", i)
        elif any(k in c for k in _CSV_TEXT_KEYS) or c.startswith(("text", "texte", "notice")):
            cols.setdefault("text", i)
    return cols if {"date", "text", "credit", "debit"} <= cols.keys() else None


def _csv_rows(data: bytes, limit: int | None = None) -> list[list[str]]:
    text = _decode(data)
    if limit:
        text = text[:limit]
    return list(csv.reader(io.StringIO(text), delimiter=";"))


class PostFinanceCsvImporter:
    provider = PROVIDER

    def detect(self, filename: str, data: bytes) -> bool:
        if not filename.lower().endswith(".csv") or b";" not in data[:8192]:
            return False
        try:
            for row in _csv_rows(data, 16384)[:30]:
                cols = _csv_header_cols(row)
                if cols and any(any(k in c.lower() for k in _CSV_TEXT_KEYS[:5]) for c in row):
                    return True
        except Exception:
            return False
        return False

    def parse(self, filename: str, data: bytes) -> ImportResult:
        rows = _csv_rows(data)
        warnings: list[str] = []
        iban: str | None = None
        meta_ccy: str | None = None
        cols: dict[str, int] | None = None
        header_row: list[str] = []
        body: list[list[str]] = []
        for row in rows:
            if cols is None:
                cols = _csv_header_cols(row)
                if cols:
                    header_row = row
                    continue
                key = (row[0] if row else "").strip().lower().rstrip(":")
                val = ";".join(row[1:]).strip() if len(row) > 1 else ""
                if key in ("konto", "compte", "account") or "iban" in key:
                    m = _IBAN_RE.search(val.upper())
                    if m:
                        iban = norm_iban(m[1])
                elif key in ("währung", "waehrung", "devise", "currency") and re.fullmatch(r"[A-Za-z]{3}", val):
                    meta_ccy = val.upper()
                continue
            body.append(row)
        if cols is None:
            raise ValueError("PostFinance CSV header row not found")
        ccy = meta_ccy
        if ccy is None:
            for i in (cols.get("credit"), cols.get("debit"), cols.get("balance")):
                m = re.search(r"\b([A-Z]{3})\s*$", header_row[i].strip()) if i is not None else None
                if m:
                    ccy = m[1]
                    break
        ccy = ccy or "CHF"
        if iban is None:
            warnings.append("account (IBAN) not found in metadata")
        acc = _account(iban, ccy, name_hint="CSV")

        def cell(r: list[str], key: str) -> str:
            i = cols.get(key) if cols else None
            return r[i].strip() if i is not None and i < len(r) else ""

        txs: list[ParsedTransaction] = []
        for n, r in enumerate(body, start=1):
            if not r or not cell(r, "date"):
                continue
            try:
                d = parse_date(cell(r, "date"))
            except ValueError:
                continue  # footer / disclaimer lines
            try:
                cr, db = cell(r, "credit"), cell(r, "debit")
                amount = abs(parse_amount(cr)) if cr else ZERO
                if db:
                    amount -= abs(parse_amount(db))
                bal = parse_amount(cell(r, "balance")) if cell(r, "balance") else None
            except ValueError:
                warnings.append(f"row {n}: skipped (invalid amount)")
                continue
            if not cr and not db:
                continue
            txs.append(ParsedTransaction(d, amount, ccy, re.sub(r"\s+", " ", cell(r, "text")) or "Booking", bal))
        if len(txs) > 1 and txs[0].date > txs[-1].date:
            txs.reverse()  # e-finance exports newest first
        acc.transactions = txs
        last_per_month: dict[tuple[int, int], ParsedTransaction] = {}
        for t in txs:
            if t.balance_after is not None:
                last_per_month[(t.date.year, t.date.month)] = t
        acc.snapshots = [ParsedSnapshot(date=t.date, value_native=t.balance_after, currency=ccy)  # type: ignore[arg-type]
                         for t in last_per_month.values()]
        if not acc.snapshots:
            warnings.append("no balance column found; no snapshots created")
        return ImportResult(provider=PROVIDER, accounts=[acc], warnings=warnings)


# ------------------------------------------------------------------ camt.053


def _kids(el, name: str):
    return [c for c in el if isinstance(c.tag, str) and c.tag.rsplit("}", 1)[-1] == name]


def _find(el, path: str):
    cur = [el]
    for part in path.split("/"):
        cur = [k for e in cur for k in _kids(e, part)]
        if not cur:
            return None
    return cur[0]


def _findall(el, path: str):
    cur = [el]
    for part in path.split("/"):
        cur = [k for e in cur for k in _kids(e, part)]
    return cur


def _text(el, path: str) -> str | None:
    e = _find(el, path)
    return (e.text or "").strip() if e is not None and e.text else None


def _camt_date(el, path: str) -> date | None:
    for sub in ("Dt", "DtTm"):
        t = _text(el, f"{path}/{sub}")
        if t:
            return date.fromisoformat(t[:10])
    return None


def _signed(amt_el, ind: str | None, reversal: bool = False) -> Decimal:
    v = Decimal((amt_el.text or "0").strip())
    debit = (ind or "").upper() == "DBIT"
    if reversal:
        debit = not debit
    return -v if debit else v


class Camt053Importer:
    """ISO 20022 camt.053 bank-to-customer statement. Provider is postfinance for POFICHBE / clearing 09000."""

    provider = "other"

    def detect(self, filename: str, data: bytes) -> bool:
        return filename.lower().endswith((".xml", ".camt", ".camt053")) and b"camt.053" in data[:4096]

    def parse(self, filename: str, data: bytes) -> ImportResult:
        from lxml import etree

        root = etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False))
        accounts: dict[str, ParsedAccount] = {}
        warnings: list[str] = []
        stmts = [e for e in root.iter() if isinstance(e.tag, str) and e.tag.rsplit("}", 1)[-1] == "Stmt"]
        if not stmts:
            raise ValueError("no Stmt element found in camt.053")
        for st in stmts:
            iban = _text(st, "Acct/Id/IBAN") or _text(st, "Acct/Id/Othr/Id")
            iban = norm_iban(iban) if iban else None
            ccy = _text(st, "Acct/Ccy") or "CHF"
            bic = (_text(st, "Acct/Svcr/FinInstnId/BICFI") or _text(st, "Acct/Svcr/FinInstnId/BIC") or "").upper()
            is_pf = bic.startswith("POFICHBE") or bool(iban and iban[4:9] == "09000")
            key = iban or f"stmt-{len(accounts)}"
            acc = accounts.get(key)
            if acc is None:
                tail = (iban or "")[-4:]
                acc = accounts[key] = ParsedAccount(
                    provider=PROVIDER if is_pf else "other",
                    external_ref=iban,
                    name=f"{'PostFinance' if is_pf else 'Account'} {tail}".strip(),
                    currency=ccy,
                    pillar="free",
                    liquid=True,
                )
            entry_dates = []
            for en in _findall(st, "Ntry"):
                amt = _find(en, "Amt")
                if amt is None:
                    continue
                d = _camt_date(en, "BookgDt") or _camt_date(en, "ValDt")
                if d is None:
                    continue
                entry_dates.append(d)
                rev = (_text(en, "RvslInd") or "").lower() == "true"
                parts: list[str] = []
                for tx in _findall(en, "NtryDtls/TxDtls"):
                    for u in _findall(tx, "RmtInf/Ustrd"):
                        if u.text and u.text.strip():
                            parts.append(u.text.strip())
                    for who in ("RltdPties/Cdtr/Nm", "RltdPties/Dbtr/Nm"):
                        n = _text(tx, who)
                        if n:
                            parts.append(n)
                    n = _text(tx, "AddtlTxInf")
                    if n:
                        parts.append(n)
                n = _text(en, "AddtlNtryInf")
                if n:
                    parts.append(n)
                desc = re.sub(r"\s+", " ", " | ".join(dict.fromkeys(parts))).strip()[:300] or "Booking"
                acc.transactions.append(
                    ParsedTransaction(d, _signed(amt, _text(en, "CdtDbtInd"), rev), amt.get("Ccy") or ccy, desc)
                )
            for bal in _findall(st, "Bal"):
                code = _text(bal, "Tp/CdOrPrtry/Cd")
                amt = _find(bal, "Amt")
                d = _camt_date(bal, "Dt")
                if code not in ("CLBD", "OPBD") or amt is None or d is None:
                    continue
                if code == "OPBD" and (not entry_dates or d <= min(entry_dates)):
                    d = d - timedelta(days=1)  # opening balance is as of start of day
                acc.snapshots.append(
                    ParsedSnapshot(date=d, value_native=_signed(amt, _text(bal, "CdtDbtInd")), currency=amt.get("Ccy") or ccy)
                )
        for acc in accounts.values():
            uniq = {s.date: s for s in acc.snapshots}
            acc.snapshots = [uniq[d] for d in sorted(uniq)]
            if not acc.snapshots:
                warnings.append(f"{acc.name}: no CLBD/OPBD balance found")
        accs = list(accounts.values())
        prov = PROVIDER if accs and all(a.provider == PROVIDER for a in accs) else "other"
        return ImportResult(provider=prov, accounts=accs, warnings=warnings)


register(PostFinanceStatementPdfImporter())
register(PostFinanceInterestPdfImporter())
register(PostFinanceCsvImporter())
register(Camt053Importer())
