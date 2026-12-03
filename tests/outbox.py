"""Reads the e-mails the API wrote to WISHLY_MAIL_OUTBOX during a test."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any


def _folder() -> Path:
    return Path(os.environ["WISHLY_MAIL_OUTBOX"])


def mails(*, to: str | None = None, kind: str | None = None) -> list[dict[str, Any]]:
    folder = _folder()
    if not folder.is_dir():
        return []
    found = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(folder.glob("*.json"))]
    return [m for m in found if (to is None or m["to"] == to) and (kind is None or m["kind"] == kind)]


def last_code(to: str, kind: str = "signup-code") -> str:
    sent = mails(to=to, kind=kind)
    assert sent, f"no {kind} mail for {to}"
    match = re.search(r"Seu código: (\d{6})", sent[-1]["text"])
    assert match, sent[-1]["text"]
    return match.group(1)


def last_link(to: str, kind: str = "password-reset") -> str:
    sent = mails(to=to, kind=kind)
    assert sent, f"no {kind} mail for {to}"
    match = re.search(r"https?://\S+", sent[-1]["text"])
    assert match, sent[-1]["text"]
    return match.group(0)
