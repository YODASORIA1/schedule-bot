"""Configuration loading and validation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VALID_FILTER_MODES = {"smart", "keywords", "all"}
VALID_PLAYWRIGHT_MODES = {"ephemeral", "persistent"}
_HOURS_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$")


def _parse_int_set(raw: str) -> set[int]:
    result: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        result.add(int(cleaned))
    return result


def _parse_optional_int(raw: str) -> int | None:
    cleaned = raw.strip()
    return int(cleaned) if cleaned else None


def _parse_keywords(raw: str) -> tuple[str, ...]:
    items = [part.strip().lower() for part in raw.split(",") if part.strip()]
    return tuple(items)


def _parse_bool(raw: str, default: bool = True) -> bool:
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    return cleaned in {"1", "true", "yes", "y", "on"}


def _resolve_path(raw: str, default_rel: str) -> Path:
    value = raw.strip() or default_rel
    path = Path(value)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


def _getenv_fallback(*names: str, default: str = "") -> str:
    for name in names:
        value = os.getenv(name)
        if value is not None and value.strip():
            return value.strip()
    return default


def parse_active_hours(raw: str) -> tuple[int, int] | None:
    """Parse 'HH:MM-HH:MM' into (start_minutes, end_minutes) or None if empty."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    m = _HOURS_RE.match(cleaned)
    if not m:
        raise ValueError(
            f"Некорректный ACTIVE_HOURS={raw!r}. Ожидается формат HH:MM-HH:MM (например 07:00-22:00)."
        )
    sh, sm, eh, em = (int(x) for x in m.groups())
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        raise ValueError(f"Некорректное время в ACTIVE_HOURS={raw!r}.")
    return sh * 60 + sm, eh * 60 + em


def is_within_active_hours(
    active_hours: tuple[int, int] | None, now: datetime | None = None
) -> bool:
    """Check whether local time falls within configured active hours."""
    if active_hours is None:
        return True
    current = now if now is not None else datetime.now()
    cur_min = current.hour * 60 + current.minute
    start_min, end_min = active_hours
    if start_min <= end_min:
        return start_min <= cur_min <= end_min
    return cur_min >= start_min or cur_min <= end_min


@dataclass(frozen=True)
class TelegramTarget:
    """Target Telegram chat/channel with optional forum topic thread_id."""

    chat_id: int
    thread_id: int | None = None


def parse_tg_targets(raw: str) -> tuple[TelegramTarget, ...]:
    """Parse comma-separated chat_id or chat_id:thread_id entries into deduplicated targets."""
    targets: list[TelegramTarget] = []
    seen: set[tuple[int, int | None]] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        if ":" in cleaned:
            chat_str, thread_str = cleaned.split(":", 1)
            chat_id = int(chat_str.strip())
            thread_id = int(thread_str.strip()) if thread_str.strip() else None
        else:
            chat_id = int(cleaned)
            thread_id = None
        key = (chat_id, thread_id)
        if key not in seen:
            seen.add(key)
            targets.append(TelegramTarget(chat_id=chat_id, thread_id=thread_id))
    return tuple(targets)


def detect_source_kind(url: str) -> str:
    """Detect whether URL belongs to MAX (`max`), VK (`vk`), or is empty (`""`)."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if host == "max.ru" or host.endswith(".max.ru"):
        return "max"
    if (
        host in {"vk.com", "vk.ru", "vk.me"}
        or host.endswith(".vk.com")
        or host.endswith(".vk.ru")
        or host.endswith(".vk.me")
    ):
        return "vk"
    raise ValueError(
        f"Неподдерживаемый SOURCE_URL={url!r}. Ожидается ссылка на max.ru/web.max.ru или vk.ru/vk.com/web.vk.me."
    )


@dataclass(frozen=True)
class Config:
    """Application configuration loaded from environment variables."""

    tg_bot_token: str
    admin_ids: set[int]
    tg_target_chats: tuple[TelegramTarget, ...]
    source_url: str
    source_kind: str
    sender_ids: set[int]
    filter_mode: str
    schedule_keywords: tuple[str, ...]
    playwright_mode: str
    poll_interval: int
    active_hours: tuple[int, int] | None
    vk_enabled: bool
    vk_target_url: str
    vk_target_peer_id: int | None
    vk_user_token: str
    vk_message_text: str
    playwright_headless: bool
    playwright_channel: str
    playwright_profile_dir: Path
    db_path: Path
    images_dir: Path

    def session_file_for(self, kind: str) -> Path:
        """Return portable storage_state JSON path per platform ('max' or 'vk')."""
        clean = (kind or "default").strip().lower()
        return self.playwright_profile_dir / f"{clean}_state.json"

    def ensure_directories(self) -> None:
        """Create required data directories if they do not exist."""
        self.playwright_profile_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.images_dir.mkdir(parents=True, exist_ok=True)


def load_config(require_bot_token: bool = True, env_file: Path | None = None) -> Config:
    """Load configuration from `.env` and process environment."""
    dotenv_path = env_file if env_file is not None else (PROJECT_ROOT / ".env")
    if dotenv_path.exists():
        load_dotenv(dotenv_path=dotenv_path, override=False)
    else:
        load_dotenv(override=False)

    tg_bot_token = os.getenv("TG_BOT_TOKEN", "").strip()
    if require_bot_token and not tg_bot_token:
        raise ValueError(
            "Не задан TG_BOT_TOKEN в .env. Укажите токен Telegram-бота от @BotFather."
        )

    admin_ids = _parse_int_set(os.getenv("ADMIN_IDS", ""))
    tg_target_chats = parse_tg_targets(os.getenv("TG_TARGET_CHAT_IDS", ""))
    source_url = _getenv_fallback("SOURCE_URL", "VK_CHAT_URL")
    source_kind = detect_source_kind(source_url)
    sender_ids = _parse_int_set(_getenv_fallback("SENDER_IDS", "VK_SENDER_IDS"))

    filter_mode = os.getenv("FILTER_MODE", "smart").strip().lower() or "smart"
    if filter_mode not in VALID_FILTER_MODES:
        raise ValueError(
            f"Некорректный FILTER_MODE={filter_mode!r}. Допустимо: {sorted(VALID_FILTER_MODES)}"
        )

    keywords_raw = os.getenv(
        "SCHEDULE_KEYWORDS", "расписание,замены,замена,уроки"
    )
    schedule_keywords = _parse_keywords(keywords_raw)

    playwright_mode = (
        os.getenv("PLAYWRIGHT_MODE", "ephemeral").strip().lower() or "ephemeral"
    )
    if playwright_mode not in VALID_PLAYWRIGHT_MODES:
        raise ValueError(
            f"Некорректный PLAYWRIGHT_MODE={playwright_mode!r}. Допустимо: {sorted(VALID_PLAYWRIGHT_MODES)}"
        )

    poll_raw = _getenv_fallback("POLL_INTERVAL", "VK_POLL_INTERVAL", default="300")
    poll_interval = max(15, int(poll_raw))
    active_hours = parse_active_hours(os.getenv("ACTIVE_HOURS", "07:00-22:00"))

    vk_enabled = _parse_bool(os.getenv("VK_ENABLED", "true"), default=True)
    vk_target_url = os.getenv("VK_TARGET_URL", "").strip()
    vk_target_peer_id = _parse_optional_int(os.getenv("VK_TARGET_PEER_ID", ""))
    vk_user_token = os.getenv("VK_USER_TOKEN", "").strip()
    vk_message_text = os.getenv("VK_MESSAGE_TEXT", "").strip()

    playwright_headless = _parse_bool(
        os.getenv("PLAYWRIGHT_HEADLESS", "true"), default=True
    )
    playwright_channel = os.getenv("PLAYWRIGHT_CHANNEL", "auto").strip().lower() or "auto"
    playwright_profile_dir = _resolve_path(
        _getenv_fallback("PLAYWRIGHT_PROFILE_DIR", "SESSIONS_DIR"),
        "data/sessions",
    )
    db_path = _resolve_path(os.getenv("DB_PATH", ""), "data/bot.db")
    images_dir = _resolve_path(os.getenv("IMAGES_DIR", ""), "data/schedules")

    return Config(
        tg_bot_token=tg_bot_token,
        admin_ids=admin_ids,
        tg_target_chats=tg_target_chats,
        source_url=source_url,
        source_kind=source_kind,
        sender_ids=sender_ids,
        filter_mode=filter_mode,
        schedule_keywords=schedule_keywords,
        playwright_mode=playwright_mode,
        poll_interval=poll_interval,
        active_hours=active_hours,
        vk_enabled=vk_enabled,
        vk_target_url=vk_target_url,
        vk_target_peer_id=vk_target_peer_id,
        vk_user_token=vk_user_token,
        vk_message_text=vk_message_text,
        playwright_headless=playwright_headless,
        playwright_channel=playwright_channel,
        playwright_profile_dir=playwright_profile_dir,
        db_path=db_path,
        images_dir=images_dir,
    )
