"""Isolated subprocess runner for a single ephemeral Playwright check."""

from __future__ import annotations

import asyncio
import json
import logging
import sys

from src.browser_watcher import ChatWatcher
from src.config import load_config
from src.storage import ScheduleRecord, Storage


def _setup_logging() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


async def run_once() -> None:
    config = load_config(require_bot_token=False)
    config.ensure_directories()

    storage = Storage(config.db_path)
    await storage.init()
    try:
        before_count = await storage.schedule_count()
        latest_before = await storage.get_latest_schedule()
        before_id = latest_before.id if latest_before else 0

        async def _noop(_: ScheduleRecord) -> None:
            return None

        watcher = ChatWatcher(config=config, storage=storage, on_new_schedule=_noop)
        await watcher._run_ephemeral_cycle(in_process=True)

        if before_count == 0:
            new_ids: list[int] = []
        else:
            recent = await storage.get_recent_schedules(limit=20)
            new_ids = [r.id for r in reversed(recent) if r.id > before_id]

        payload = {
            "new_ids": new_ids,
            "session_expired": watcher._session_alert_sent,
            "last_error": watcher._last_error,
            "last_check_at": watcher._last_check_at,
        }
        print(f"RESULT_JSON:{json.dumps(payload, ensure_ascii=False)}", flush=True)
    finally:
        await storage.close()


def main() -> None:
    _setup_logging()
    asyncio.run(run_once())


if __name__ == "__main__":
    main()
