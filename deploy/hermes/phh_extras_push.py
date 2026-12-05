#!/usr/bin/env python3
"""Hermes no-agent cron script (DRAFT, not installed): forward new PHH alert / weekly / bedtime messages.

Prints today's not-yet-forwarded <hub>/state/outbox/phh-<kind>-YYYYMMDD.md files; empty output is silent.
Run every 5 minutes. Only today's files are sent, so a late reminder is never delivered the next day.
Reads local files only: no database, tokens, network or AI. The one thing it writes is its sent list.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

OUTBOX = Path.home() / "Library/Application Support/PersonalHealthHub/hub/state/outbox"
KINDS = ("alert", "weekly", "bedtime")
LIMIT = 3800


def pending(outbox: Path, today: str) -> str:
    state = outbox / ".extras-forwarded.json"
    try:
        sent = [name for name in json.loads(state.read_text()) if today in name]
    except (OSError, ValueError, TypeError):
        sent = []
    texts, names = [], []
    for kind in KINDS:
        name = f"phh-{kind}-{today}.md"
        if name in sent:
            continue
        try:
            text = (outbox / name).read_text(encoding="utf-8").strip()
        except (FileNotFoundError, PermissionError):
            continue
        if text:
            texts.append(text if len(text) <= LIMIT else text[:LIMIT].rstrip() + "\n…（已截断，完整内容见网页）")
            names.append(name)
    if names:
        tmp = state.with_name(state.name + ".tmp")
        tmp.write_text(json.dumps(sent + names))
        os.replace(tmp, state)
    return "\n\n".join(texts)


def main() -> None:
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")
    text = pending(OUTBOX, today)
    if text:
        print(text)


if __name__ == "__main__":
    main()
