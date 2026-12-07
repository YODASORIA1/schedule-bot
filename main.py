"""Main entrypoint running Telegram bot, Playwright watcher, and VK auto-sender."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys

from aiogram import Bot

from src.bot import (
    broadcast_schedule,
    create_dispatcher,
    notify_admins,
    setup_bot_commands,
)
from src.browser_watcher import ChatWatcher
from src.config import load_config
from src.storage import ScheduleRecord, Storage
from src.vk_sender import VKSender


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


async def run() -> None:
    config = load_config(require_bot_token=True)
    config.ensure_directories()

    storage = Storage(config.db_path)
    await storage.init()

    bot = Bot(token=config.tg_bot_token)
    vk_sender = VKSender(config)
    watcher: ChatWatcher | None = None

    async def _on_new_schedule(record: ScheduleRecord) -> None:
        await broadcast_schedule(
            bot, storage, record, fixed_targets=config.tg_target_chats
        )
        if vk_sender.mode != "disabled":
            ok, info = await vk_sender.send_schedule(record)
            if not ok:
                await notify_admins(
                    bot,
                    config.admin_ids,
                    f"⚠️ Не удалось отправить расписание #{record.id} в ВК: {info}",
                )

    async def _on_session_expired(msg: str) -> None:
        logging.getLogger(__name__).warning(msg)
        await notify_admins(bot, config.admin_ids, f"⚠️ {msg}")

    if config.source_url:
        watcher = ChatWatcher(
            config=config,
            storage=storage,
            on_new_schedule=_on_new_schedule,
            on_session_expired=_on_session_expired,
        )
    else:
        logging.getLogger(__name__).info(
            "SOURCE_URL не указан — бот запущен в ручном режиме (принимает фото от админов)."
        )

    dp = create_dispatcher(
        config,
        storage,
        watcher_provider=lambda: watcher,
        vk_sender_provider=lambda: vk_sender,
    )

    loop = asyncio.get_running_loop()
    stop_tasks: list[asyncio.Task[None]] = []

    def _handle_signal() -> None:
        for t in stop_tasks:
            if not t.done():
                t.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_signal)
        except NotImplementedError:
            pass

    try:
        await setup_bot_commands(bot)
    except Exception as exc:
        logging.getLogger(__name__).warning("Не удалось зарегистрировать меню команд: %s", exc)

    watcher_task: asyncio.Task[None] | None = None
    polling_task = asyncio.create_task(
        dp.start_polling(bot, handle_signals=False), name="tg-polling"
    )
    stop_tasks.append(polling_task)

    if watcher is not None:
        watcher_task = asyncio.create_task(watcher.start(), name="chat-watcher")
        stop_tasks.append(watcher_task)

    try:
        await asyncio.gather(*stop_tasks)
    except asyncio.CancelledError:
        pass
    finally:
        if watcher is not None:
            await watcher.stop()
        if watcher_task and not watcher_task.done():
            watcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher_task
        if not polling_task.done():
            polling_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await polling_task
        await bot.session.close()
        await storage.close()


def main() -> None:
    _setup_logging()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
