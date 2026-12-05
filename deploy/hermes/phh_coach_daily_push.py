#!/usr/bin/env python3
"""Hermes no-agent cron script: print today's PHH morning message for Telegram delivery.

Reads <hub>/state/outbox/coach-daily-YYYYMMDD.md written by the hub's 06:30 job
(app.knowledge.daily). Prints it when present; prints nothing otherwise, and Hermes
treats empty output as silent (no message). Read-only: no tokens, no network, no AI.
Source of truth: personal-health-hub/deploy/hermes/phh_coach_daily_push.py (2026-11-22).
"""
from datetime import datetime
from pathlib import Path

OUTBOX = Path.home() / "Library/Application Support/PersonalHealthHub/hub/state/outbox"
LIMIT = 3800  # Telegram messages are capped at 4096 characters


def main() -> None:
    today = datetime.now().astimezone().date()
    target = OUTBOX / f"coach-daily-{today.strftime('%Y%m%d')}.md"
    try:
        text = target.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, PermissionError):
        return
    if len(text) > LIMIT:
        text = text[:LIMIT].rstrip() + "\n…（已截断，完整内容见 /api/coach/daily/latest）"
    print(text)


if __name__ == "__main__":
    main()
