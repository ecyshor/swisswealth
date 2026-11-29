from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet


def data_dir() -> Path:
    p = Path(os.environ.get("DATA_DIR", "./data")).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def db_url() -> str:
    return f"sqlite:///{data_dir() / 'wealth.db'}"


def uploads_dir() -> Path:
    p = data_dir() / "uploads"
    p.mkdir(parents=True, exist_ok=True)
    return p


def secret_key() -> bytes:
    """Fernet key from SECRET_KEY, else generated once and persisted in DATA_DIR/secret.key."""
    env = os.environ.get("SECRET_KEY", "").strip()
    if env:
        return env.encode()
    path = data_dir() / "secret.key"
    if path.exists():
        return path.read_bytes().strip()
    key = Fernet.generate_key()
    path.write_bytes(key)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return key
