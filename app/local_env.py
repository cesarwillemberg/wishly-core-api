"""Reads the local `.env` for `python -m app` and the `alembic` command line.

Only keys that are not in the environment yet and have a non-empty value are set, so Render's
variables (and anything exported in the shell) always win, and a blank line copied from
`.env.example` keeps the code's own default. The API itself and the tests never call this.
"""

import os
from pathlib import Path

from dotenv import dotenv_values

DEFAULT_PATH = Path(__file__).resolve().parents[1] / ".env"


def load_local_env(path: Path | None = None) -> None:
    target = path or DEFAULT_PATH
    if not target.is_file():
        return
    for key, value in dotenv_values(target).items():
        if value is None or not value.strip() or key in os.environ:
            continue
        os.environ[key] = value
