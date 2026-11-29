from __future__ import annotations

from cryptography.fernet import Fernet

from app import config


def _fernet() -> Fernet:
    return Fernet(config.secret_key())


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token: str) -> str:
    return _fernet().decrypt(token.encode()).decode()
