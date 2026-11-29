from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import pytest

from app.importers.ibkr import IbkrFlexImporter

_root = os.environ.get("SWISSWEALTH_SAMPLES")
_dir = Path(_root) / "ibkr" if _root else None
FILES = sorted(_dir.glob("*.xml")) if _dir and _dir.is_dir() else []

pytestmark = pytest.mark.skipif(not FILES, reason="SWISSWEALTH_SAMPLES not set or no ibkr samples")


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_real_flex_file(path: Path):
    data = path.read_bytes()
    imp = IbkrFlexImporter()
    assert imp.detect(path.name, data)
    res = imp.parse(path.name, data)
    assert res.accounts
    for acc in res.accounts:
        assert acc.external_ref
        assert len(acc.snapshots) >= 200
        assert len({s.date for s in acc.snapshots}) == len(acc.snapshots)
        for s in acc.snapshots:
            assert date(2015, 1, 1) <= s.date <= date(2027, 12, 31)
            assert s.value_native >= 0
        assert any(s.value_native > 0 for s in acc.snapshots)
        assert any(s.positions for s in acc.snapshots)
    assert res.fx_rates
