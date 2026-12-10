# pyright: basic
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

MODES = ("model", "jev", "off")
DEFAULT_MODE = os.getenv("SPAM_DETECTOR_MODE", "model").strip().lower()
if DEFAULT_MODE not in MODES:
    DEFAULT_MODE = "model"


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


DEFAULT_BAN_ENABLED = _env_bool("SPAM_BAN_ENABLED", False)
try:
    SHADOW_DAYS = max(0, int(os.getenv("SPAM_SHADOW_DAYS", "30")))
except ValueError:
    SHADOW_DAYS = 30

MODEL_DIR = Path(
    os.getenv("SPAM_MODEL_DIR") or (Path(__file__).resolve().parent / "models")
)


def normalize_mode(value: Optional[str]) -> str:
    """Return a valid detector mode, falling back to the env default."""
    if value is None:
        return DEFAULT_MODE
    value = value.strip().lower()
    return value if value in MODES else DEFAULT_MODE


def is_shadow(
    joined_at: Optional[datetime], now: Optional[datetime], days: int = SHADOW_DAYS
) -> bool:
    """Report-only mode: no verified join date, or a verified join younger than `days`."""
    if joined_at is None:
        return True
    now = now or datetime.now()
    return now - joined_at < timedelta(days=days)


def get_mode(db) -> str:
    return normalize_mode(db.get_spam_setting("mode", DEFAULT_MODE))


def set_mode(db, mode: str) -> str:
    mode = normalize_mode(mode)
    db.set_spam_setting("mode", mode)
    return mode


def get_ban_enabled(db) -> bool:
    value = db.get_spam_setting("ban_enabled", "1" if DEFAULT_BAN_ENABLED else "0")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def set_ban_enabled(db, enabled: bool) -> bool:
    db.set_spam_setting("ban_enabled", "1" if enabled else "0")
    return enabled
