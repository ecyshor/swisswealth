"""Runs the PostFinance parsers over the user's real private samples (skipped when SWISSWEALTH_SAMPLES is unset)."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from app.importers import detect
from app.importers.postfinance import PostFinanceInterestPdfImporter, PostFinanceStatementPdfImporter

_root = os.environ.get("SWISSWEALTH_SAMPLES")
_dir = Path(_root) / "postfinance" if _root else None
if _dir is None or not _dir.is_dir():
    pytest.skip("SWISSWEALTH_SAMPLES not set or postfinance folder missing", allow_module_level=True)

STATEMENTS = sorted(_dir.glob("REP_P_*.pdf"))
INTEREST = sorted(_dir.glob("TAX_P_*.pdf"))


def _check_snaps(acc):
    assert acc.snapshots
    for s in acc.snapshots:
        assert date(2015, 1, 1) <= s.date <= date(2027, 12, 31)
        assert s.value_native > 0


@pytest.mark.parametrize("path", STATEMENTS, ids=lambda p: p.name[-20:])
def test_statement(path):
    data = path.read_bytes()
    imps = detect(path.name, data)
    assert [type(i) for i in imps] == [PostFinanceStatementPdfImporter]
    res = imps[0].parse(path.name, data)
    assert not res.warnings, res.warnings  # includes running-balance checks against the statement
    (acc,) = res.accounts
    assert acc.external_ref and acc.external_ref.startswith("CH") and len(acc.external_ref) == 21
    _check_snaps(acc)
    assert len(acc.snapshots) == 2  # opening + closing
    assert acc.snapshots[0].date < acc.snapshots[1].date
    assert acc.transactions
    opening, closing = acc.snapshots
    assert opening.value_native + sum((t.amount for t in acc.transactions), Decimal(0)) == closing.value_native
    assert any(t.amount < 0 for t in acc.transactions)


def test_consecutive_statements_chain():
    parsed = []
    for p in STATEMENTS:
        data = p.read_bytes()
        (acc,) = PostFinanceStatementPdfImporter().parse(p.name, data).accounts
        parsed.append(acc)
    assert len({a.external_ref for a in parsed}) == 1
    parsed.sort(key=lambda a: a.snapshots[1].date)
    for prev, nxt in zip(parsed, parsed[1:], strict=False):
        assert prev.snapshots[1].date == nxt.snapshots[0].date
        assert prev.snapshots[1].value_native == nxt.snapshots[0].value_native


@pytest.mark.parametrize("path", INTEREST, ids=lambda p: p.name[-20:])
def test_interest(path):
    data = path.read_bytes()
    imps = detect(path.name, data)
    assert [type(i) for i in imps] == [PostFinanceInterestPdfImporter]
    res = imps[0].parse(path.name, data)
    (acc,) = res.accounts
    assert acc.external_ref
    _check_snaps(acc)
    assert acc.snapshots[0].date.month == 12 and acc.snapshots[0].date.day == 31


def test_interest_matches_statement_balance():
    stmts = {}
    for p in STATEMENTS:
        (acc,) = PostFinanceStatementPdfImporter().parse(p.name, p.read_bytes()).accounts
        for s in acc.snapshots:
            stmts[s.date] = s.value_native
    for p in INTEREST:
        (acc,) = PostFinanceInterestPdfImporter().parse(p.name, p.read_bytes()).accounts
        for s in acc.snapshots:
            if s.date in stmts:
                assert stmts[s.date] == s.value_native
