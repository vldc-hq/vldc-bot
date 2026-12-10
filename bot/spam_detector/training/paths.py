"""Explicit private-data paths for the training pipeline; no scratch defaults."""
import os
from pathlib import Path


def data_dir() -> Path:
    """`SPAM_DATA_DIR`, required and existing; never a `/tmp` fallback."""
    raw = os.environ.get("SPAM_DATA_DIR")
    if not raw:
        raise SystemExit("set SPAM_DATA_DIR to the private training-data directory")
    path = Path(raw).expanduser()
    if not path.is_dir():
        raise SystemExit(f"SPAM_DATA_DIR is not a directory: {path}")
    return path
