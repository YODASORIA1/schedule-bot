"""Telegram bot handlers, clean keyboards, and file_id-reusing broadcaster."""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from src.config import Config, TelegramTarget
from src.storage import ScheduleRecord, Storage

if TYPE_CHECKING:
    from src.browser_watcher import ChatWatcher
    from src.vk_sender import VKSender

logger = logging.getLogger(__name__)

BTN_LATEST = "📅 Расписание"
BTN_HISTORY = "🗂 История"
BTN_NOTIFY_ON = "🔔 Уведомления: ВКЛ"
BTN_NOTIFY_OFF = "🔕 Уведомления: ВЫКЛ"
BTN_ADMIN_CHECK = "🔄 Проверить сейчас"
BTN_ADMIN_STATUS = "📊 Статус"

LEGACY_BTN_ADMIN_CHECK = "🔄 Проверить MAX"
LEGACY_BTN_LATEST = "📅 Последнее расписание"
LEGACY_BTN_HISTORY = "📜 История"
LEGACY_BTN_NOTIFY = "🔔 Уведомления"


def build_main_keyboard(
    notifications_enabled: bool = True, is_admin: bool = False
) -> ReplyKeyboardMarkup:
    """Build persistent reply keyboard for private chats."""
    notify_label = BTN_NOTIFY_ON if notifications_enabled else BTN_NOTIFY_OFF
    rows: list[list[KeyboardButton]] = [
        [KeyboardButton(text=BTN_LATEST)],
        [KeyboardButton(text=BTN_HISTORY), KeyboardButton(text=notify_label)],
    ]
    if is_admin:
        rows.append(
            [
                KeyboardButton(text=BTN_ADMIN_CHECK),
                KeyboardButton(text=BTN_ADMIN_STATUS),
            ]
        )
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выберите действие...",
    )


def build_schedule_inline_kb(notifications_enabled: bool = True) -> InlineKeyboardMarkup:
    """Build compact inline action keyboard for private schedule messages."""
    notify_label = BTN_NOTIFY_ON if notifications_enabled else BTN_NOTIFY_OFF
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data="act:latest"),
                InlineKeyboardButton(text="🗂 История", callback_data="act:history"),
            ],
            [
                InlineKeyboardButton(
                    text=notify_label, callback_data="act:toggle_notify"
                )
            ],
        ]
    )


def format_schedule_caption(record: ScheduleRecord) -> str:
    """Format a clean HTML caption for a schedule photo."""
    try:
        dt = datetime.fromisoformat(record.created_at).astimezone()
        stamp = dt.strftime("%d.%m.%Y в %H:%M")
    except Exception:
        stamp = record.created_at

    lines = [
        "<b>📅 Расписание уроков</b>",
        f"<i>Обновлено {html.escape(stamp)}</i>",
    ]
    if record.caption:
        trimmed = record.caption[:850]
        lines.append("")
        lines.append(html.escape(trimmed))
    return "\n".join(lines)


async def setup_bot_commands(bot: Bot) -> None:
    """Register Telegram native menu commands."""
    commands = [
        BotCommand(command="schedule", description="Актуальное расписание"),
        BotCommand(command="history", description="Последние 5 расписаний"),
        BotCommand(command="notify", description="Автоуведомления (вкл/выкл)"),
        BotCommand(command="subscribe", description="Подписать чат на рассылку"),
    ]
    await bot.set_my_commands(commands)


async def send_schedule_photo(
    bot: Bot,
    chat_id: int,
    record: ScheduleRecord,
    cached_file_id: str | None = None,
    thread_id: int | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> str | None:
    """Send a schedule image by file_id (if cached) or FSInputFile, returning file_id."""
    caption = format_schedule_caption(record)
    extra_kwargs: dict[str, object] = {}
    if thread_id is not None:
        extra_kwargs["message_thread_id"] = thread_id
    if reply_markup is not None:
        extra_kwargs["reply_markup"] = reply_markup

    photo: str | FSInputFile
    if cached_file_id:
        photo = cached_file_id
    else:
        path = Path(record.file_path)
        if not path.exists():
            msg_kwargs = (
                {"message_thread_id": thread_id} if thread_id is not None else {}
            )
            await bot.send_message(
                chat_id,
                "Расписание временно недоступно. Попробуйте чуть позже.",
                **msg_kwargs,
            )
            return None
        photo = FSInputFile(path)

    sent = await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=caption,
        parse_mode="HTML",
        **extra_kwargs,
    )
    if sent.photo:
        return sent.photo[-1].file_id
    return cached_file_id


async def broadcast_schedule(
    bot: Bot,
    storage: Storage,
    record: ScheduleRecord,
    fixed_targets: tuple[TelegramTarget, ...] = (),
) -> tuple[int, int]:
    """Broadcast a schedule photo to configured TG targets and active subscribers."""
    db_subscribers = await storage.get_active_subscribers()

    targets: list[tuple[TelegramTarget, bool]] = []
    seen_pairs: set[tuple[int, int | None]] = set()
    for target in fixed_targets:
        key = (target.chat_id, target.thread_id)
        if key not in seen_pairs:
            seen_pairs.add(key)
            targets.append((target, False))

    for chat_id in db_subscribers:
        key = (chat_id, None)
        if key not in seen_pairs:
            seen_pairs.add(key)
            targets.append((TelegramTarget(chat_id=chat_id, thread_id=None), True))

    if not targets:
        return 0, 0

    sent_count = 0
    failed_count = 0
    cached_file_id: str | None = None

    for target, from_db in targets:
        try:
            cached_file_id = await send_schedule_photo(
                bot,
                target.chat_id,
                record,
                cached_file_id=cached_file_id,
                thread_id=target.thread_id,
            )
            sent_count += 1
        except TelegramForbiddenError:
            if from_db:
                logger.info(
                    "Чат %s заблокировал бота — отключаю уведомления.", target.chat_id
                )
                await storage.set_notifications(target.chat_id, False)
            else:
                logger.warning(
                    "Нет прав на отправку в целевой чат %s (TG_TARGET_CHAT_IDS).",
                    target.chat_id,
                )
            failed_count += 1
        except TelegramAPIError as exc:
            logger.warning(
                "Не удалось отправить расписание в %s: %s", target.chat_id, exc
            )
            failed_count += 1
        await asyncio.sleep(0.05)

    logger.info(
        "Рассылка расписания id=%d завершена: отправлено=%d, ошибок=%d",
        record.id,
        sent_count,
        failed_count,
    )
    return sent_count, failed_count


async def notify_admins(bot: Bot, admin_ids: set[int], text: str) -> None:
    """Send an operational alert to configured Telegram admins."""
    for admin_id in admin_ids:
        try:
            await bot.send_message(admin_id, text)
        except TelegramAPIError as exc:
            logger.warning("Не удалось уведомить админа %s: %s", admin_id, exc)


def create_dispatcher(
    config: Config,
    storage: Storage,
    watcher_provider: Callable[[], ChatWatcher | None] | None = None,
    vk_sender_provider: Callable[[], VKSender | None] | None = None,
) -> Dispatcher:
    """Create aiogram Dispatcher with all user and admin handlers."""
    dp = Dispatcher()
    router = Router()

    def _get_watcher() -> ChatWatcher | None:
        return watcher_provider() if watcher_provider else None

    def _get_vk_sender() -> VKSender | None:
        return vk_sender_provider() if vk_sender_provider else None

    def _is_admin_user(user_id: int | None) -> bool:
        return bool(user_id is not None and user_id in config.admin_ids)

    def _is_admin(message: Message) -> bool:
        return _is_admin_user(message.from_user.id if message.from_user else None)

    async def _register_chat(message: Message):
        title = (
            message.chat.title
            or message.chat.full_name
            or message.chat.username
            or str(message.chat.id)
        )
        return await storage.upsert_subscriber(
            chat_id=message.chat.id,
            chat_type=message.chat.type,
            title=title,
        )

    async def _send_history_picker(
        bot: Bot, chat_id: int, thread_id: int | None = None
    ) -> None:
        extra_kwargs = (
            {"message_thread_id": thread_id} if thread_id is not None else {}
        )
        recent = await storage.get_recent_schedules(limit=5)
        if not recent:
            await bot.send_message(
                chat_id, "История расписаний пока пуста.", **extra_kwargs
            )
            return

        buttons: list[list[InlineKeyboardButton]] = []
        for idx, item in enumerate(recent):
            try:
                dt = datetime.fromisoformat(item.created_at).astimezone()
                label = dt.strftime("%d.%m.%Y в %H:%M")
            except Exception:
                label = item.created_at[:16]
            prefix = "🟢 Актуальное • " if idx == 0 else "📅 "
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"{prefix}{label}",
                        callback_data=f"hist:{item.id}",
                    )
                ]
            )
        buttons.append(
            [InlineKeyboardButton(text="✖️ Закрыть", callback_data="act:close")]
        )
        await bot.send_message(
            chat_id,
            "🗂 <b>История расписаний</b>\nВыберите нужное:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            **extra_kwargs,
        )

    @router.message(Command("start"))
    async def cmd_start(message: Message) -> None:
        sub = await _register_chat(message)
        is_private = message.chat.type == "private"
        kb = (
            build_main_keyboard(
                notifications_enabled=sub.notifications,
                is_admin=_is_admin(message),
            )
            if is_private
            else None
        )
        await message.answer(
            "<b>📅 Школьное расписание</b>\n\n"
            "Привет! Я автоматически присылаю свежее расписание уроков, как только оно появляется.\n\n"
            "• /schedule — актуальное расписание\n"
            "• /history — последние 5 расписаний\n"
            "• /notify — включить или выключить уведомления\n"
            "• /subscribe — подключить рассылку в групповом чате",
            parse_mode="HTML",
            reply_markup=kb,
        )
        latest = await storage.get_latest_schedule()
        if latest:
            try:
                inline_kb = (
                    build_schedule_inline_kb(sub.notifications)
                    if is_private
                    else None
                )
                await send_schedule_photo(
                    message.bot,
                    message.chat.id,
                    latest,
                    thread_id=message.message_thread_id,
                    reply_markup=inline_kb,
                )
            except TelegramAPIError as exc:
                logger.warning("Ошибка отправки стартового расписания: %s", exc)

    @router.message(Command("id"))
    async def cmd_id(message: Message) -> None:
        lines = [f"🆔 ID чата: <code>{message.chat.id}</code>"]
        if message.message_thread_id is not None:
            lines.append(
                f"💬 ID темы: <code>{message.message_thread_id}</code>"
            )
        if message.from_user is not None:
            lines.append(f"👤 Ваш ID: <code>{message.from_user.id}</code>")
        await message.answer("\n".join(lines), parse_mode="HTML")

    @router.message(Command("subscribe"))
    async def cmd_subscribe(message: Message) -> None:
        await _register_chat(message)
        await storage.set_notifications(message.chat.id, True)
        await message.answer(
            "🔔 Этот чат подписан на уведомления о новом расписании."
        )

    @router.message(Command("schedule"))
    @router.message(F.text.in_({BTN_LATEST, LEGACY_BTN_LATEST}))
    async def cmd_latest(message: Message) -> None:
        sub = await _register_chat(message)
        latest = await storage.get_latest_schedule()
        if not latest:
            await message.answer("Пока ни одного расписания не сохранено.")
            return
        inline_kb = (
            build_schedule_inline_kb(sub.notifications)
            if message.chat.type == "private"
            else None
        )
        await send_schedule_photo(
            message.bot,
            message.chat.id,
            latest,
            thread_id=message.message_thread_id,
            reply_markup=inline_kb,
        )

    @router.message(Command("notify"))
    @router.message(
        F.text.in_({BTN_NOTIFY_ON, BTN_NOTIFY_OFF, LEGACY_BTN_NOTIFY})
    )
    async def cmd_notify(message: Message) -> None:
        await _register_chat(message)
        enabled = await storage.toggle_notifications(message.chat.id)
        kb = (
            build_main_keyboard(
                notifications_enabled=enabled, is_admin=_is_admin(message)
            )
            if message.chat.type == "private"
            else None
        )
        if enabled:
            await message.answer(
                "🔔 Уведомления о новом расписании <b>включены</b>.",
                parse_mode="HTML",
                reply_markup=kb,
            )
        else:
            await message.answer(
                "🔕 Уведомления <b>выключены</b>. Нажмите кнопку снова, чтобы включить.",
                parse_mode="HTML",
                reply_markup=kb,
            )

    @router.message(Command("history"))
    @router.message(F.text.in_({BTN_HISTORY, LEGACY_BTN_HISTORY}))
    async def cmd_history(message: Message) -> None:
        await _register_chat(message)
        await _send_history_picker(
            message.bot, message.chat.id, thread_id=message.message_thread_id
        )

    @router.callback_query(F.data == "act:latest")
    async def cb_act_latest(callback: CallbackQuery) -> None:
        if not callback.message:
            await callback.answer()
            return
        latest = await storage.get_latest_schedule()
        if not latest:
            await callback.answer("Расписание пока не сохранено.", show_alert=True)
            return
        sub = await storage.get_subscriber(callback.message.chat.id)
        enabled = sub.notifications if sub else True
        inline_kb = (
            build_schedule_inline_kb(enabled)
            if callback.message.chat.type == "private"
            else None
        )
        await send_schedule_photo(
            callback.bot,
            callback.message.chat.id,
            latest,
            reply_markup=inline_kb,
        )
        await callback.answer("Обновлено")

    @router.callback_query(F.data == "act:history")
    async def cb_act_history(callback: CallbackQuery) -> None:
        if callback.message:
            await _send_history_picker(
                callback.bot, callback.message.chat.id
            )
        await callback.answer()

    @router.callback_query(F.data == "act:toggle_notify")
    async def cb_act_toggle_notify(callback: CallbackQuery) -> None:
        if not callback.message:
            await callback.answer()
            return
        enabled = await storage.toggle_notifications(callback.message.chat.id)
        if callback.message.chat.type == "private":
            try:
                await callback.message.edit_reply_markup(
                    reply_markup=build_schedule_inline_kb(enabled)
                )
            except TelegramAPIError:
                pass
        toast = "🔔 Уведомления включены" if enabled else "🔕 Уведомления выключены"
        await callback.answer(toast)

    @router.callback_query(F.data == "act:close")
    async def cb_act_close(callback: CallbackQuery) -> None:
        if callback.message:
            try:
                await callback.message.delete()
            except TelegramAPIError:
                pass
        await callback.answer()

    @router.callback_query(F.data.startswith("hist:"))
    async def cb_history_item(callback: CallbackQuery) -> None:
        raw_id = (callback.data or "").split(":", 1)[1]
        if not raw_id.isdigit():
            await callback.answer("Расписание не найдено.", show_alert=True)
            return
        record = await storage.get_schedule_by_id(int(raw_id))
        if not record:
            await callback.answer("Расписание не найдено", show_alert=True)
            return
        if callback.message:
            sub = await storage.get_subscriber(callback.message.chat.id)
            enabled = sub.notifications if sub else True
            inline_kb = (
                build_schedule_inline_kb(enabled)
                if callback.message.chat.type == "private"
                else None
            )
            await send_schedule_photo(
                callback.bot,
                callback.message.chat.id,
                record,
                reply_markup=inline_kb,
            )
        await callback.answer()

    @router.message(Command("check"))
    @router.message(F.text.in_({BTN_ADMIN_CHECK, LEGACY_BTN_ADMIN_CHECK}))
    async def cmd_check(message: Message) -> None:
        if not _is_admin(message):
            return
        watcher = _get_watcher()
        if watcher is None or not config.source_url:
            await message.answer(
                "Автообновление не настроено. Отправьте фото расписания в личку, чтобы разослать вручную."
            )
            return
        await message.answer("🔄 Проверяю обновления...")
        result = await watcher.force_check()
        await message.answer(result)

    @router.message(Command("status"))
    @router.message(F.text == BTN_ADMIN_STATUS)
    async def cmd_status(message: Message) -> None:
        if not _is_admin(message):
            return
        active_subs, total_subs = await storage.subscriber_counts()
        total_sched = await storage.schedule_count()
        watcher = _get_watcher()
        w_status = watcher.get_status() if watcher else None
        vk_sender = _get_vk_sender()
        vk_status = vk_sender.get_status() if vk_sender else None

        lines = [
            "<b>📊 Статус сервиса</b>",
            f"• Подписчики: {active_subs} активных / {total_subs} всего",
            f"• Закреплённые группы: {len(config.tg_target_chats)}",
            f"• Сохранено расписаний: {total_sched}",
        ]
        if w_status and config.source_url:
            lines.extend(
                [
                    f"• Мониторинг: {'активен' if w_status['running'] else 'остановлен'}",
                    f"• Режим проверки: {w_status['playwright_mode']}",
                    f"• Последняя проверка: {w_status['last_check_at'] or 'ещё не было'}",
                    f"• Сессия: {'требуется вход' if w_status['session_expired'] else 'активна'}",
                    f"• Ошибка: {html.escape(str(w_status['last_error'] or 'нет'))}",
                ]
            )
        else:
            lines.append("• Мониторинг: ручной режим")

        if vk_status:
            lines.extend(
                [
                    f"• Отправка в ВК: {vk_status['mode']}",
                    f"• Последняя отправка в ВК: {vk_status['last_sent_at'] or 'ещё не было'}",
                    f"• Ошибка ВК: {html.escape(str(vk_status['last_error'] or 'нет'))}",
                ]
            )
        await message.answer("\n".join(lines), parse_mode="HTML")

    @router.message(F.chat.type == "private", F.photo)
    async def admin_photo_upload(message: Message) -> None:
        if not _is_admin(message):
            return
        assert message.photo
        largest = message.photo[-1]
        file_info = await message.bot.get_file(largest.file_id)
        if not file_info.file_path:
            await message.answer("Не удалось получить файл от Telegram.")
            return
        buf = await message.bot.download_file(file_info.file_path)
        if buf is None:
            await message.answer("Не удалось скачать изображение.")
            return
        img_bytes = buf.read()
        digest = hashlib.sha256(img_bytes).hexdigest()

        if await storage.has_image_hash(digest):
            await message.answer("Это расписание уже есть в базе (дубликат пропущен).")
            return

        config.ensure_directories()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = config.images_dir / f"manual_{stamp}_{digest[:8]}.jpg"
        out_path.write_bytes(img_bytes)

        record = await storage.save_schedule(
            image_hash=digest,
            source_msg_id=f"tg:{message.chat.id}:{message.message_id}",
            sender_id=message.from_user.id if message.from_user else None,
            caption=(message.caption or "").strip(),
            file_path=str(out_path),
        )
        sent, failed = await broadcast_schedule(
            message.bot, storage, record, fixed_targets=config.tg_target_chats
        )
        vk_note = ""
        vk_sender = _get_vk_sender()
        if vk_sender and vk_sender.mode != "disabled":
            vk_ok, vk_info = await vk_sender.send_schedule(record)
            vk_note = (
                f"\nВК: отправлено ({vk_info})."
                if vk_ok
                else f"\nВК: ошибка ({vk_info})."
            )
        await message.answer(
            f"Расписание #{record.id} сохранено и разослано в ТГ: доставлено {sent}, ошибок {failed}.{vk_note}"
        )

    dp.include_router(router)
    return dp
