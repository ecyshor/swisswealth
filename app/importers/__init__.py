"""Importer registry. Providers register themselves on import."""

from __future__ import annotations

from app.importers import ibkr  # noqa: F401
from app.importers import postfinance  # noqa: F401
from app.importers.base import REGISTRY, Importer, ImportResult, detect, register
from app.importers.generic_csv import GenericCsvImporter

register(GenericCsvImporter())

__all__ = ["REGISTRY", "ImportResult", "Importer", "detect", "register"]
