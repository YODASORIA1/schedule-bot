"""SQLite persistence for subscribers, schedules, and deduplication keys."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class ScheduleRecord:
    """Stored timetable image record."""

    id: int
    image_hash: str
    source_msg_id: str | None
    sender_id: int | None
    caption: str
    file_path: str
    created_at: str


@dataclass(frozen=True)
class SubscriberRecord:
    """Telegram chat/user subscription record."""

    chat_id: int
    chat_type: str
    title: str
    notifications: bool
    created_at: str


class Storage:
    """Thread-safe async-friendly SQLite wrapper using WAL mode."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = asyncio.Lock()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn = conn
        return self._conn

    async def init(self) -> None:
        """Initialize database tables if missing."""
        async with self._lock:
            conn = self._connect()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS subscribers (
                    chat_id INTEGER PRIMARY KEY,
                    chat_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    notifications INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    image_hash TEXT UNIQUE NOT NULL,
                    source_msg_id TEXT,
                    sender_id INTEGER,
                    caption TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seen_keys (
                    key TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.commit()

    async def close(self) -> None:
        """Close the SQLite connection."""
        async with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row) -> ScheduleRecord:
        return ScheduleRecord(
            id=int(row["id"]),
            image_hash=str(row["image_hash"]),
            source_msg_id=row["source_msg_id"],
            sender_id=int(row["sender_id"]) if row["sender_id"] is not None else None,
            caption=str(row["caption"]),
            file_path=str(row["file_path"]),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_subscriber(row: sqlite3.Row) -> SubscriberRecord:
        return SubscriberRecord(
            chat_id=int(row["chat_id"]),
            chat_type=str(row["chat_type"]),
            title=str(row["title"]),
            notifications=bool(row["notifications"]),
            created_at=str(row["created_at"]),
        )

    async def upsert_subscriber(
        self, chat_id: int, chat_type: str, title: str
    ) -> SubscriberRecord:
        """Insert subscriber if new, or update chat_type/title keeping notifications flag."""
        async with self._lock:
            conn = self._connect()
            now = _utc_now_iso()
            conn.execute(
                """
                INSERT INTO subscribers (chat_id, chat_type, title, notifications, created_at)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    chat_type = excluded.chat_type,
                    title = excluded.title
                """,
                (chat_id, chat_type, title, now),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM subscribers WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_subscriber(row)

    async def get_subscriber(self, chat_id: int) -> SubscriberRecord | None:
        """Return subscriber by chat_id if present."""
        async with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM subscribers WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            return self._row_to_subscriber(row) if row else None

    async def set_notifications(self, chat_id: int, enabled: bool) -> None:
        """Enable or disable notifications for a subscriber."""
        async with self._lock:
            conn = self._connect()
            conn.execute(
                "UPDATE subscribers SET notifications = ? WHERE chat_id = ?",
                (1 if enabled else 0, chat_id),
            )
            conn.commit()

    async def toggle_notifications(self, chat_id: int) -> bool:
        """Flip notification preference and return the new state."""
        async with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT notifications FROM subscribers WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            if row is None:
                now = _utc_now_iso()
                conn.execute(
                    """
                    INSERT INTO subscribers (chat_id, chat_type, title, notifications, created_at)
                    VALUES (?, 'private', '', 1, ?)
                    """,
                    (chat_id, now),
                )
                conn.commit()
                return True
            new_state = not bool(row["notifications"])
            conn.execute(
                "UPDATE subscribers SET notifications = ? WHERE chat_id = ?",
                (1 if new_state else 0, chat_id),
            )
            conn.commit()
            return new_state

    async def get_active_subscribers(self) -> list[int]:
        """List chat_ids with notifications enabled."""
        async with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT chat_id FROM subscribers WHERE notifications = 1 ORDER BY created_at ASC"
            ).fetchall()
            return [int(r["chat_id"]) for r in rows]

    async def subscriber_counts(self) -> tuple[int, int]:
        """Return (active_count, total_count)."""
        async with self._lock:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN notifications = 1 THEN 1 ELSE 0 END), 0) AS active
                FROM subscribers
                """
            ).fetchone()
            return int(row["active"]), int(row["total"])

    async def has_seen(self, key: str) -> bool:
        """Check whether a source message or URL key has already been processed."""
        async with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT 1 FROM seen_keys WHERE key = ?", (key,)
            ).fetchone()
            return row is not None

    async def mark_seen(self, key: str) -> None:
        """Record a source message or URL key as processed."""
        async with self._lock:
            conn = self._connect()
            conn.execute(
                "INSERT OR IGNORE INTO seen_keys (key, created_at) VALUES (?, ?)",
                (key, _utc_now_iso()),
            )
            conn.commit()

    async def has_image_hash(self, image_hash: str) -> bool:
        """Check whether an image SHA-256 hash is already stored."""
        async with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT 1 FROM schedules WHERE image_hash = ?", (image_hash,)
            ).fetchone()
            return row is not None

    async def save_schedule(
        self,
        image_hash: str,
        source_msg_id: str | None,
        sender_id: int | None,
        caption: str,
        file_path: str,
    ) -> ScheduleRecord:
        """Persist a new schedule image record (or return existing by image_hash)."""
        async with self._lock:
            conn = self._connect()
            now = _utc_now_iso()
            conn.execute(
                """
                INSERT OR IGNORE INTO schedules
                    (image_hash, source_msg_id, sender_id, caption, file_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (image_hash, source_msg_id, sender_id, caption, file_path, now),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM schedules WHERE image_hash = ?", (image_hash,)
            ).fetchone()
            assert row is not None
            return self._row_to_schedule(row)

    async def get_latest_schedule(self) -> ScheduleRecord | None:
        """Return the most recently saved schedule."""
        async with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM schedules ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return self._row_to_schedule(row) if row else None

    async def get_recent_schedules(self, limit: int = 5) -> list[ScheduleRecord]:
        """Return recent schedules newest-first."""
        async with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT * FROM schedules ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._row_to_schedule(r) for r in rows]

    async def get_schedule_by_id(self, schedule_id: int) -> ScheduleRecord | None:
        """Fetch a specific schedule by numeric ID."""
        async with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM schedules WHERE id = ?", (schedule_id,)
            ).fetchone()
            return self._row_to_schedule(row) if row else None

    async def schedule_count(self) -> int:
        """Return total number of saved schedules."""
        async with self._lock:
            conn = self._connect()
            row = conn.execute("SELECT COUNT(*) AS cnt FROM schedules").fetchone()
            return int(row["cnt"])
