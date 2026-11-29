"""Runs the AXA parser over private real files ($SWISSWEALTH_SAMPLES/axa); skipped when unavailable.

The real certificates are scans, so this needs the `tesseract` binary (skipped without it).
"""

from __future__ import annotations

import os
import shutil
from datetime import date
from pathlib import Path

import pytest

from app import importers

ROOT = os.environ.get("SWISSWEALTH_SAMPLES")
FILES = sorted((Path(ROOT) / "axa").glob("*.pdf")) if ROOT and (Path(ROOT) / "axa").is_dir() else []

pytestmark = [
    pytest.mark.skipif(not FILES, reason="SWISSWEALTH_SAMPLES/axa not available"),
    pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract (OCR) not installed"),
]


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_real_axa(path: Path):
    data = path.read_bytes()
    matches = importers.detect(path.name, data)
    assert len(matches) == 1 and matches[0].provider == "axa"
    (acc,) = matches[0].parse(path.name, data).accounts
    assert acc.external_ref and acc.pillar == "2"
    actual = [s for s in acc.snapshots if s.kind == "actual"]
    proj = [s for s in acc.snapshots if s.kind == "projection"]
    assert actual and proj
    for s in acc.snapshots:
        assert date(2015, 1, 1) <= s.date <= date(2062, 12, 31) and s.value_native > 0
    assert all(s.date <= date(2027, 12, 31) for s in actual)
    assert all(p.value_native > a.value_native for p in proj for a in actual)
