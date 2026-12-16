"""Data home and session directory helpers."""

import os
from datetime import datetime
from pathlib import Path


def home() -> Path:
    """Data home: $EARS_HOME or ~/.claude-ears, created if missing."""
    env = os.environ.get("EARS_HOME")
    path = Path(env) if env else Path.home() / ".claude-ears"
    path.mkdir(parents=True, exist_ok=True)
    return path


def new_session_dir(now: datetime) -> Path:
    """Create sessions/YYYY-MM-DD-HHMM, adding -2, -3 on collision."""
    sessions = home() / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    base = now.strftime("%Y-%m-%d-%H%M")
    n = 1
    while True:
        name = base if n == 1 else f"{base}-{n}"
        try:
            (sessions / name).mkdir()
            return sessions / name
        except FileExistsError:
            n += 1


def venv_python() -> Path:
    return home() / "venv" / "bin" / "python"


def models_dir() -> Path:
    """Model files: $EARS_MODELS_DIR or <home>/models."""
    env = os.environ.get("EARS_MODELS_DIR")
    return Path(env) if env else home() / "models"
