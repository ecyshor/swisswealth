"""Runs the Swiss Life parser over private real files ($SWISSWEALTH_SAMPLES/swisslife); skipped when unavailable."""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import pytest

from app import importers

ROOT = os.environ.get("SWISSWEALTH_SAMPLES")
FILES = sorted((Path(ROOT) / "swisslife").glob("*.pdf")) if ROOT and (Path(ROOT) / "swisslife").is_dir() else []

pytestmark = pytest.mark.skipif(not FILES, reason="SWISSWEALTH_SAMPLES/swisslife not available")


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_real_swisslife(path: Path):
    data = path.read_bytes()
    matches = importers.detect(path.name, data)
    assert len(matches) == 1 and matches[0].provider == "swisslife"
    accounts = matches[0].parse(path.name, data).accounts
    assert accounts
    for acc in accounts:
        assert acc.external_ref and acc.pillar == "2"
        actual = [s for s in acc.snapshots if s.kind == "actual"]
        assert actual
        for s in acc.snapshots:
            assert date(2015, 1, 1) <= s.date <= date(2062, 12, 31) and s.value_native >= 0
        assert all(s.date <= date(2030, 12, 31) for s in actual)
        assert all(p.value_native > a.value_native for p in acc.snapshots if p.kind == "projection" for a in actual)
