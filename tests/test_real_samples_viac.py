"""Runs the VIAC parsers over private real files ($SWISSWEALTH_SAMPLES/viac); skipped when unavailable."""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import pytest

from app import importers

ROOT = os.environ.get("SWISSWEALTH_SAMPLES")
FILES = sorted((Path(ROOT) / "viac").glob("*.pdf")) if ROOT and (Path(ROOT) / "viac").is_dir() else []

pytestmark = pytest.mark.skipif(not FILES, reason="SWISSWEALTH_SAMPLES/viac not available")


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_real_viac(path: Path):
    data = path.read_bytes()
    matches = importers.detect(path.name, data)
    assert len(matches) == 1 and matches[0].provider == "viac"
    res = matches[0].parse(path.name, data)
    if "Report" in path.name:
        assert res.accounts
        for a in res.accounts:
            assert a.external_ref and len(a.snapshots) >= 1
            for s in a.snapshots:
                assert date(2015, 1, 1) <= s.date <= date(2027, 12, 31) and s.value_native > 0
                assert s.positions and sum(p.value_native for p in s.positions) > 0
        assert not res.warnings
    else:  # tax certificates / deposit confirmations carry no balance
        assert res.accounts == [] and res.warnings
