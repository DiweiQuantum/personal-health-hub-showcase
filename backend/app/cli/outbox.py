"""Message files for Telegram delivery. Same convention as the morning brief: a job writes
<outbox>/phh-<kind>-YYYYMMDD.md and a model-free Hermes cron script forwards it (deploy/hermes/phh_extras_push.py).
A job records a message as sent only after the file is on disk."""
from __future__ import annotations

import os
from datetime import date
from pathlib import Path

KINDS = ("alert", "weekly", "bedtime")


def write_message(outbox: Path, kind: str, day: date, text: str) -> str:
    if kind not in KINDS:
        raise ValueError("unknown_message_kind")
    outbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = outbox / f"phh-{kind}-{day.strftime('%Y%m%d')}.md"
    tmp = target.with_name(f".{target.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text.rstrip() + "\n")
    os.replace(tmp, target)
    return target.name
