"""Morning recommendation job (launchd, daily 06:30 local).

Runs the held coach once per Hong Kong day and stores the answer in ai_reports
(report_type 'coach_daily'). It also writes the text to an outbox file that a messenger
(e.g. Hermes -> Telegram) can pick up: <outbox>/coach-daily-YYYYMMDD.md (0600).
When the coach is not configured, or its call fails, a deterministic data brief (brief.py)
is written to the outbox instead, so the morning message always has content.
Skips when a report for today already exists.
Writes a value-free status file for /api/hub/status.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

from ..checkin import today_hkt
from ..coach.service import CoachNotConfigured
from ..hub_status import write_status_file
from .agent import DAILY_QUESTION, run_agent
from .brief import build_brief, healthkit_sync_note


def write_outbox(outbox: Path, today: date, text: str) -> str:
    outbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = outbox / f"coach-daily-{today.strftime('%Y%m%d')}.md"
    tmp = target.with_name(f".{target.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text.rstrip() + "\n")
    os.replace(tmp, target)
    return target.name


def main(argv: list[str] | None = None, *, chat=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--outbox", type=Path, required=True)
    parser.add_argument("--status-file", type=Path)
    parser.add_argument("--force", action="store_true", help="run even if today's report exists")
    parser.add_argument("--today", type=date.fromisoformat, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    today = args.today or today_hkt()
    status = {"last_run_at": datetime.now(timezone.utc).isoformat(), "ok": True, "date": today.isoformat()}
    code = 0
    try:
        with closing(sqlite3.connect(args.db, timeout=30)) as con:
            con.execute("PRAGMA busy_timeout=30000")
            exists = con.execute("SELECT id FROM ai_reports WHERE report_type='coach_daily' AND report_date=?",
                                 (today.isoformat(),)).fetchone()
            if exists and not args.force:
                status["skipped"] = "already_done"
            else:
                kwargs = {"chat": chat} if chat else {}
                try:
                    result = run_agent(con, args.config, DAILY_QUESTION, kind="daily", today=today, **kwargs)
                    note = healthkit_sync_note(con)
                    head = f"晨间训练建议 {today.isoformat()}\n\n" + (note + "\n\n" if note else "")
                    name = write_outbox(args.outbox, today, head + result["answer"])
                    status.update(run_id=result["run_id"], report_id=result["report_id"],
                                  tool_calls=result["tool_calls"], outbox_file=name)
                except CoachNotConfigured as exc:
                    status["skipped"] = f"not_configured:{exc}"
                    status["outbox_file"] = write_outbox(args.outbox, today, build_brief(con, today, "AI 教练未配置"))
                    status["brief"] = True
                except RuntimeError as exc:  # provider failure: still deliver the data brief, but report failing
                    status.update(ok=False, error=str(exc)[:120], brief=True)
                    status["outbox_file"] = write_outbox(args.outbox, today, build_brief(con, today, "AI 调用失败"))
                    code = 1
    except Exception as exc:  # value-free failure code
        status.update(ok=False, error=(str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__)[:120])
        code = 1
    if args.status_file:
        write_status_file(args.status_file, status)
    print(" ".join(f"{k}={v}" for k, v in status.items() if k != "last_run_at"))
    return code


if __name__ == "__main__":
    sys.exit(main())
