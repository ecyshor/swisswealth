"""Asset class of an account: cash, securities or pension (liabilities stay separate)."""

from __future__ import annotations

from decimal import Decimal

from app.models import Account

CLASSES = ("cash", "securities", "pension")
CLASS_LABELS = {"cash": "Cash", "securities": "Securities", "pension": "Pension"}
CLASS_COLORS = {"cash": "--cash", "securities": "--securities", "pension": "--pension"}  # CSS custom properties
ZERO = Decimal(0)

PENSION_PILLARS = ("3a", "2", "vested")
PENSION_PROVIDERS = ("viac", "axa", "swisslife")
SECURITIES_PROVIDERS = ("ibkr",)


def default_class(account: Account) -> str:
    if account.pillar in PENSION_PILLARS or account.provider in PENSION_PROVIDERS:
        return "pension"
    if account.provider in SECURITIES_PROVIDERS:
        return "securities"
    return "cash"  # banks and any other free account (rebuilt from transactions or manual balances)


def asset_class(account: Account) -> str | None:
    """"cash" | "securities" | "pension", or None for liabilities. A per-account override wins."""
    if account.pillar == "liability":
        return None
    if account.asset_class in CLASSES:
        return account.asset_class
    return default_class(account)


def split(account: Account, value: Decimal, cash: Decimal | None) -> dict[str, Decimal]:
    """Split an account value (already scaled by the owner share) into the three classes.

    Only accounts classed as securities carry a cash part; with an unknown cash part the whole value
    counts as the account's class. Liabilities return an empty split.
    """
    cls = asset_class(account)
    if cls is None:
        return {}
    out = {c: ZERO for c in CLASSES}
    if cls == "securities" and cash is not None:
        out["cash"] = cash
        out["securities"] = value - cash
    else:
        out[cls] = value
    return out
