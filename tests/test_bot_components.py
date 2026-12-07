"""Unit and smoke tests for the school schedule bot."""

from __future__ import annotations

import asyncio
import http.server
import io
import json
import os
import shutil
import socketserver
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw
from playwright.async_api import async_playwright

from src.bot import broadcast_schedule
from src.browser_watcher import (
    OPTIMIZED_CHROMIUM_ARGS,
    ChatWatcher,
    extract_max_chat_id,
    extract_messages_from_max_json,
    extract_messages_from_vk_json,
    extract_vk_peer_id,
    resolve_playwright_channel,
    stable_image_dedup_key,
    upgrade_max_image_url,
)
from src.config import (
    Config,
    TelegramTarget,
    detect_source_kind,
    is_within_active_hours,
    load_config,
    parse_active_hours,
    parse_tg_targets,
)
from src.schedule_detector import analyze_schedule_image, should_accept_message
from src.storage import ScheduleRecord, Storage
from src.vk_sender import VKSender

_ENV_REAL_SCHEDULE = os.getenv("TEST_REAL_SCHEDULE_IMAGE", "").strip()
_ENV_REAL_CHAT = os.getenv("TEST_REAL_CHAT_SCREENSHOT", "").strip()
REAL_SCHEDULE_IMAGE = Path(_ENV_REAL_SCHEDULE) if _ENV_REAL_SCHEDULE else None
REAL_CHAT_SCREENSHOT = Path(_ENV_REAL_CHAT) if _ENV_REAL_CHAT else None


def _image_to_bytes(img: Image.Image, fmt: str = "PNG") -> bytes:
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _make_synthetic_timetable(width: int = 1000, height: int = 500) -> bytes:
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    for y in range(40, height - 20, 45):
        draw.line([(20, y), (width - 20, y)], fill=(40, 40, 40), width=2)
    for x in range(20, width - 10, 75):
        draw.line([(x, 40), (x, height - 30)], fill=(40, 40, 40), width=2)
    return _image_to_bytes(img, "JPEG")


def _make_gradient_photo(width: int = 1000, height: int = 600) -> bytes:
    img = Image.new("RGB", (width, height))
    pixels = img.load()
    assert pixels is not None
    for y in range(height):
        for x in range(width):
            pixels[x, y] = (
                int(255 * x / width),
                int(255 * y / height),
                120,
            )
    return _image_to_bytes(img, "JPEG")


def _make_test_config(tmpdir: Path, source_url: str = "", **overrides) -> Config:
    kind = (
        overrides.pop("source_kind")
        if "source_kind" in overrides
        else (detect_source_kind(source_url) if source_url else "")
    )
    defaults = dict(
        tg_bot_token="123:test",
        admin_ids={1},
        tg_target_chats=(),
        source_url=source_url,
        source_kind=kind,
        sender_ids=set(),
        filter_mode="smart",
        schedule_keywords=("расписание", "замены", "замена", "уроки"),
        playwright_mode="ephemeral",
        poll_interval=60,
        active_hours=None,
        vk_enabled=True,
        vk_target_url="",
        vk_target_peer_id=None,
        vk_user_token="",
        vk_message_text="",
        playwright_headless=True,
        playwright_channel="auto",
        playwright_profile_dir=tmpdir / "profiles",
        db_path=tmpdir / "bot.db",
        images_dir=tmpdir / "schedules",
    )
    defaults.update(overrides)
    return Config(**defaults)


class ConfigTests(unittest.TestCase):
    def test_detect_source_kind(self) -> None:
        self.assertEqual(detect_source_kind(""), "")
        self.assertEqual(detect_source_kind("https://web.max.ru/-12345678901234"), "max")
        self.assertEqual(detect_source_kind("https://max.ru/id7449017073_gos"), "max")
        self.assertEqual(
            detect_source_kind("https://vk.ru/im/convo/2000000123"), "vk"
        )
        self.assertEqual(detect_source_kind("https://vk.com/im?sel=c42"), "vk")
        self.assertEqual(
            detect_source_kind("https://web.vk.me/convo/2000000123"), "vk"
        )
        with self.assertRaises(ValueError):
            detect_source_kind("https://example.com/chat")

    def test_active_hours_parsing_and_window(self) -> None:
        self.assertIsNone(parse_active_hours(""))
        self.assertTrue(is_within_active_hours(None, datetime(2026, 12, 7, 3, 0)))

        day = parse_active_hours("07:00-22:00")
        self.assertEqual(day, (420, 1320))
        self.assertTrue(is_within_active_hours(day, datetime(2026, 12, 7, 12, 30)))
        self.assertFalse(is_within_active_hours(day, datetime(2026, 12, 7, 23, 15)))

        night = parse_active_hours("22:00-06:00")
        self.assertTrue(is_within_active_hours(night, datetime(2026, 12, 7, 23, 30)))
        self.assertTrue(is_within_active_hours(night, datetime(2026, 12, 7, 4, 0)))
        self.assertFalse(is_within_active_hours(night, datetime(2026, 12, 7, 14, 0)))

    def test_load_config_requires_token_when_requested(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env"
            env_path.write_text(
                "SOURCE_URL=https://web.max.ru/-12345678901234\nPLAYWRIGHT_MODE=ephemeral\n",
                encoding="utf-8",
            )
            cfg = load_config(require_bot_token=False, env_file=env_path)
            self.assertEqual(cfg.source_kind, "max")
            self.assertEqual(cfg.playwright_mode, "ephemeral")

    def test_parse_tg_targets(self) -> None:
        parsed = parse_tg_targets("-1001234567890, -100999:42, -1001234567890, ")
        self.assertEqual(
            parsed,
            (
                TelegramTarget(chat_id=-1001234567890, thread_id=None),
                TelegramTarget(chat_id=-100999, thread_id=42),
            ),
        )


class ScheduleDetectorTests(unittest.TestCase):
    def test_real_school_schedule_image(self) -> None:
        if REAL_SCHEDULE_IMAGE is None or not REAL_SCHEDULE_IMAGE.exists():
            self.skipTest("Optional real uploaded schedule image env var not set.")
        data = REAL_SCHEDULE_IMAGE.read_bytes()
        res = analyze_schedule_image(data)
        self.assertTrue(res.is_schedule, f"Expected real timetable to pass: {res}")

    def test_real_dark_chat_screenshot_rejected(self) -> None:
        if REAL_CHAT_SCREENSHOT is None or not REAL_CHAT_SCREENSHOT.exists():
            self.skipTest("Optional real dark chat screenshot env var not set.")
        data = REAL_CHAT_SCREENSHOT.read_bytes()
        res = analyze_schedule_image(data)
        self.assertFalse(res.is_schedule, f"Expected chat screenshot rejected: {res}")

    def test_synthetic_timetable_positive(self) -> None:
        data = _make_synthetic_timetable()
        res = analyze_schedule_image(data)
        self.assertTrue(res.is_schedule, f"Expected synthetic table to pass: {res}")

    def test_negative_images_rejected(self) -> None:
        self.assertFalse(analyze_schedule_image(_make_gradient_photo()).is_schedule)
        portrait = Image.new("RGB", (500, 900), (255, 255, 255))
        self.assertFalse(analyze_schedule_image(_image_to_bytes(portrait)).is_schedule)
        blank = Image.new("RGB", (1000, 500), (255, 255, 255))
        self.assertFalse(analyze_schedule_image(_image_to_bytes(blank)).is_schedule)
        dark = Image.new("RGB", (1000, 500), (25, 25, 30))
        d = ImageDraw.Draw(dark)
        for y in range(50, 450, 40):
            d.line([(20, y), (980, y)], fill=(80, 80, 80), width=1)
        self.assertFalse(analyze_schedule_image(_image_to_bytes(dark)).is_schedule)

    def test_should_accept_message_modes(self) -> None:
        blank = _image_to_bytes(Image.new("RGB", (1000, 500), (255, 255, 255)))
        ok, _ = should_accept_message(
            "Замены на завтра", blank, "smart", ("расписание", "замены")
        )
        self.assertTrue(ok)

        ok_kw, _ = should_accept_message(
            "Привет всем", _make_synthetic_timetable(), "keywords", ("расписание",)
        )
        self.assertFalse(ok_kw)

        ok_all, _ = should_accept_message(
            "Случайное фото", _make_gradient_photo(), "all", ("расписание",)
        )
        self.assertTrue(ok_all)


class WatcherParserTests(unittest.TestCase):
    def test_extract_vk_and_max_ids(self) -> None:
        self.assertEqual(
            extract_vk_peer_id("https://vk.ru/im/convo/2000000123"), 2000000123
        )
        self.assertEqual(
            extract_vk_peer_id("https://vk.com/im?sel=c123"), 2000000123
        )
        self.assertEqual(extract_vk_peer_id("https://vk.com/im?sel=987654"), 987654)
        self.assertEqual(
            extract_vk_peer_id("https://web.vk.me/convo/2000000777"), 2000000777
        )
        self.assertEqual(
            extract_max_chat_id("https://web.max.ru/-12345678901234"),
            -12345678901234,
        )
        self.assertIsNone(extract_max_chat_id("https://max.ru/id7449017073_gos"))

    def test_extract_messages_from_vk_json(self) -> None:
        payload = {
            "response": {
                "items": [
                    {
                        "id": 101,
                        "peer_id": 2000000123,
                        "from_id": 555111,
                        "date": 1700000000,
                        "text": "Расписание на вторник",
                        "attachments": [
                            {
                                "type": "photo",
                                "photo": {
                                    "id": 999,
                                    "sizes": [
                                        {
                                            "url": "https://sun9-1.userapi.com/small.jpg",
                                            "width": 130,
                                            "height": 80,
                                        },
                                        {
                                            "url": "https://sun9-1.userapi.com/full.jpg",
                                            "width": 1280,
                                            "height": 720,
                                        },
                                    ],
                                },
                            }
                        ],
                    },
                    {
                        "id": 102,
                        "peer_id": 2000000999,
                        "from_id": 123,
                        "date": 1700000050,
                        "text": "Чужой чат",
                        "attachments": [
                            {
                                "type": "photo",
                                "photo": {
                                    "id": 888,
                                    "sizes": [
                                        {
                                            "url": "https://sun9-1.userapi.com/other.jpg",
                                            "width": 800,
                                            "height": 600,
                                        }
                                    ],
                                },
                            }
                        ],
                    },
                ]
            }
        }
        cands = extract_messages_from_vk_json(payload, target_peer_id=2000000123)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].photo_url, "https://sun9-1.userapi.com/full.jpg")
        self.assertEqual(cands[0].sender_id, 555111)

    def test_extract_messages_from_max_json_forwarded_and_filtered(self) -> None:
        payload = {
            "payload": {
                "messages": [
                    # Forwarded timetable inside target MAX group
                    {
                        "chatId": -12345678901234,
                        "id": "9000001",
                        "sender": 111222,
                        "time": 1796654000000,
                        "text": "",
                        "link": {
                            "type": "FORWARD",
                            "message": {
                                "id": "5000001",
                                "sender": 333444,
                                "time": 1796600000000,
                                "text": "Вторник 08.12",
                                "attaches": [
                                    {
                                        "_type": "PHOTO",
                                        "photoId": 445566,
                                        "baseUrl": "https://i.oneme.ru/i?r=FWD_SCHED",
                                    }
                                ],
                            },
                        },
                    },
                    # Unrelated MAX chat on same WebSocket must be filtered out
                    {
                        "chatId": -1111111111,
                        "id": "9000002",
                        "sender": 999,
                        "time": 1796654100000,
                        "attaches": [
                            {
                                "_type": "PHOTO",
                                "photoId": 777,
                                "baseUrl": "https://i.oneme.ru/i?r=OTHER_CHAT",
                            }
                        ],
                    },
                ]
            }
        }
        cands = extract_messages_from_max_json(
            payload, target_chat_id=-12345678901234
        )
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].photo_url, "https://i.oneme.ru/i?r=FWD_SCHED")
        self.assertEqual(cands[0].peer_id, -12345678901234)
        # Inherits outer message id & timestamp for accurate newest sorting
        self.assertIn(":9000001:", cands[0].msg_key)
        self.assertEqual(cands[0].timestamp, 1796654000)
        self.assertEqual(cands[0].sender_id, 111222)
        self.assertEqual(cands[0].text, "Вторник 08.12")

    def test_upgrade_max_image_url_and_stable_dedup_key(self) -> None:
        u1 = "https://i.oneme.ru/i?r=ABC_TOKEN_1&expires=1796770485423&fn=w_600"
        u2 = "https://i.oneme.ru/i?r=ABC_TOKEN_1&expires=1999999999999&fn=w_800"
        upgraded = upgrade_max_image_url(u1)
        self.assertEqual(upgraded, "https://i.oneme.ru/i?r=ABC_TOKEN_1&expires=1796770485423")
        self.assertEqual(
            upgrade_max_image_url("https://example.com/img.jpg?fn=w_600"),
            "https://example.com/img.jpg?fn=w_600",
        )
        # Rotating expires & fn must produce identical dedup key
        self.assertEqual(
            stable_image_dedup_key("max", u1),
            stable_image_dedup_key("max", u2),
        )
        self.assertEqual(
            stable_image_dedup_key("max", u1, msg_id="42"),
            "max:dom:42",
        )


class VKSenderTests(unittest.IsolatedAsyncioTestCase):
    def test_vk_sender_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            self.assertEqual(VKSender(_make_test_config(tmp)).mode, "disabled")
            self.assertEqual(
                VKSender(
                    _make_test_config(
                        tmp,
                        vk_enabled=False,
                        vk_target_url="https://vk.ru/im/convo/2000000456",
                    )
                ).mode,
                "disabled",
            )
            self.assertEqual(
                VKSender(
                    _make_test_config(tmp, vk_target_url="https://vk.ru/im/convo/2000000123")
                ).mode,
                "playwright",
            )
            self.assertEqual(
                VKSender(
                    _make_test_config(
                        tmp,
                        vk_target_url="https://vk.ru/im/convo/2000000123",
                        vk_user_token="vk1.a.testtoken",
                    )
                ).mode,
                "api",
            )

    async def test_vk_sender_api_pipeline(self) -> None:
        calls: list[str] = []

        class _MockVKHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length)
                calls.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if self.path == "/method/photos.getMessagesUploadServer":
                    port = self.server.server_address[1]
                    body = {"response": {"upload_url": f"http://127.0.0.1:{port}/upload"}}
                elif self.path == "/upload":
                    body = {"server": 1, "photo": "abc", "hash": "xyz"}
                elif self.path == "/method/photos.saveMessagesPhoto":
                    body = {"response": [{"owner_id": 100, "id": 200, "access_key": "k"}]}
                elif self.path == "/method/messages.send":
                    body = {"response": 9999}
                else:
                    body = {"error": {"error_code": 404, "error_msg": "unknown"}}
                self.wfile.write(json.dumps(body).encode("utf-8"))

            def log_message(self, format: str, *args: object) -> None:
                pass

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            img_path = tmp / "sched.jpg"
            img_path.write_bytes(_make_synthetic_timetable())

            with http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockVKHandler) as httpd:
                port = httpd.server_address[1]
                thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                thread.start()
                try:
                    cfg = _make_test_config(
                        tmp,
                        vk_target_url="https://vk.ru/im/convo/2000000123",
                        vk_user_token="vk1.a.test",
                        vk_message_text="Расписание",
                    )
                    sender = VKSender(cfg, api_base=f"http://127.0.0.1:{port}/method")
                    rec = ScheduleRecord(
                        id=1,
                        image_hash="hash1",
                        source_msg_id="max:1",
                        sender_id=1,
                        caption="",
                        file_path=str(img_path),
                        created_at="2026-12-07T12:00:00+00:00",
                    )
                    ok, info = await sender.send_schedule(rec)
                    self.assertTrue(ok, info)
                    self.assertEqual(info, "sent:api")
                    self.assertEqual(
                        calls,
                        [
                            "/method/photos.getMessagesUploadServer",
                            "/upload",
                            "/method/photos.saveMessagesPhoto",
                            "/method/messages.send",
                        ],
                    )
                finally:
                    httpd.shutdown()


class StorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_storage_crud_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            storage = Storage(db_path)
            await storage.init()
            try:
                sub = await storage.upsert_subscriber(1001, "private", "Tester")
                self.assertTrue(sub.notifications)
                self.assertEqual(await storage.subscriber_counts(), (1, 1))

                new_state = await storage.toggle_notifications(1001)
                self.assertFalse(new_state)
                self.assertEqual(await storage.subscriber_counts(), (0, 1))

                self.assertFalse(await storage.has_seen("max:1"))
                await storage.mark_seen("max:1")
                self.assertTrue(await storage.has_seen("max:1"))

                rec = await storage.save_schedule(
                    image_hash="deadbeef",
                    source_msg_id="max:1",
                    sender_id=42,
                    caption="Вторник",
                    file_path=str(Path(tmpdir) / "a.jpg"),
                )
                self.assertTrue(await storage.has_image_hash("deadbeef"))
                latest = await storage.get_latest_schedule()
                self.assertIsNotNone(latest)
                assert latest is not None
                self.assertEqual(latest.id, rec.id)
                self.assertEqual(len(await storage.get_recent_schedules(5)), 1)
                self.assertIsNotNone(await storage.get_schedule_by_id(rec.id))
            finally:
                await storage.close()

    async def test_broadcast_schedule_fixed_targets_and_file_id_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            img_path = tmp / "sched.jpg"
            img_path.write_bytes(_make_synthetic_timetable())

            storage = Storage(tmp / "test.db")
            await storage.init()
            try:
                await storage.upsert_subscriber(-100111, "supergroup", "Group 1")
                await storage.upsert_subscriber(2002, "private", "User 2")

                sent_calls: list[dict] = []

                class _FakePhoto:
                    file_id = "tg_cached_file_id_1"

                class _FakeMessage:
                    photo = [_FakePhoto()]

                class _FakeBot:
                    async def send_photo(self, **kwargs):
                        sent_calls.append(kwargs)
                        return _FakeMessage()

                rec = ScheduleRecord(
                    id=1,
                    image_hash="abc",
                    source_msg_id="max:1",
                    sender_id=1,
                    caption="",
                    file_path=str(img_path),
                    created_at="2026-12-07T12:00:00+00:00",
                )
                fixed = (
                    TelegramTarget(chat_id=-100111, thread_id=None),
                    TelegramTarget(chat_id=-100333, thread_id=15),
                )
                sent, failed = await broadcast_schedule(
                    _FakeBot(), storage, rec, fixed_targets=fixed
                )
                self.assertEqual((sent, failed), (3, 0))
                # -100111 (deduplicated), -100333 (topic 15), 2002 (DB user)
                self.assertEqual([c["chat_id"] for c in sent_calls], [-100111, -100333, 2002])
                self.assertNotIn("message_thread_id", sent_calls[0])
                self.assertEqual(sent_calls[1]["message_thread_id"], 15)
                # First upload uses FSInputFile, remaining reuse cached file_id
                self.assertNotIsInstance(sent_calls[0]["photo"], str)
                self.assertEqual(sent_calls[1]["photo"], "tg_cached_file_id_1")
                self.assertEqual(sent_calls[2]["photo"], "tg_cached_file_id_1")
            finally:
                await storage.close()


class PlaywrightSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_optimized_playwright_launch_storage_state_and_routing(self) -> None:
        png_bytes = _image_to_bytes(Image.new("RGB", (64, 64), (255, 0, 0)), "PNG")

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/test.png":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(png_bytes)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Set-Cookie", "sess=ok123; Path=/")
                    self.end_headers()
                    self.wfile.write(
                        b"<html><body><h1>OK</h1><img src='/test.png'/><script>localStorage.setItem('auth_token', 'tok999');</script></body></html>"
                    )

            def log_message(self, format: str, *args: object) -> None:
                pass

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as httpd:
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            with tempfile.TemporaryDirectory() as tmpdir:
                try:
                    base_tmp = Path(tmpdir) / "Расписание_тест"
                    base_tmp.mkdir(parents=True, exist_ok=True)
                    state_path = base_tmp / "test_state.json"
                    channel = resolve_playwright_channel("auto")

                    async with async_playwright() as pw:
                        kwargs = {
                            "headless": True,
                            "args": list(OPTIMIZED_CHROMIUM_ARGS),
                        }
                        if channel:
                            kwargs["channel"] = channel

                        browser = await pw.chromium.launch(**kwargs)
                        context = await browser.new_context(
                            viewport={"width": 960, "height": 640}
                        )
                        try:
                            page = await context.new_page()
                            blocked_images: list[str] = []

                            async def _route(route) -> None:
                                if route.request.resource_type in {"image", "media", "font"}:
                                    blocked_images.append(route.request.url)
                                    await route.abort()
                                else:
                                    await route.continue_()

                            await page.route("**/*", _route)
                            await page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                            self.assertIn("OK", await page.inner_text("h1"))
                            self.assertTrue(
                                any(u.endswith("/test.png") for u in blocked_images)
                            )

                            resp = await context.request.get(
                                f"http://127.0.0.1:{port}/test.png"
                            )
                            self.assertTrue(resp.ok)
                            self.assertEqual(await resp.body(), png_bytes)

                            await context.storage_state(path=str(state_path), indexed_db=True)
                            self.assertTrue(state_path.exists())
                        finally:
                            await context.close()
                            await browser.close()

                        # Restore state in a fresh browser launch
                        browser2 = await pw.chromium.launch(**kwargs)
                        context2 = await browser2.new_context(
                            viewport={"width": 960, "height": 640},
                            storage_state=str(state_path),
                        )
                        try:
                            page2 = await context2.new_page()
                            await page2.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                            restored_token = await page2.evaluate(
                                "() => localStorage.getItem('auth_token')"
                            )
                            self.assertEqual(restored_token, "tok999")
                            cookies = await context2.cookies()
                            self.assertTrue(
                                any(c["name"] == "sess" and c["value"] == "ok123" for c in cookies)
                            )
                        finally:
                            await context2.close()
                            await browser2.close()
                finally:
                    httpd.shutdown()

    async def test_ephemeral_cycle_closes_browser_after_harvest(self) -> None:
        sched_bytes = _make_synthetic_timetable()

        class _MaxLikeHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/sched.jpg":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.end_headers()
                    self.wfile.write(sched_bytes)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(
                        b"<html><body><div data-msgid='777'><span>\xd0\xa0\xd0\xb0\xd1\x81\xd0\xbf\xd0\xb8\xd1\x81\xd0\xb0\xd0\xbd\xd0\xb8\xd0\xb5</span><img src='/sched.jpg'/></div></body></html>"
                    )

            def log_message(self, format: str, *args: object) -> None:
                pass

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            storage = Storage(tmp / "ephemeral.db")
            await storage.init()
            with http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MaxLikeHandler) as httpd:
                port = httpd.server_address[1]
                thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                thread.start()
                try:
                    # Override source_kind manually to 'max' against localhost test server
                    cfg = _make_test_config(
                        tmp,
                        source_url=f"http://127.0.0.1:{port}/-12345678901234",
                        source_kind="max",
                    )
                    delivered: list[ScheduleRecord] = []

                    async def _on_new(rec: ScheduleRecord) -> None:
                        delivered.append(rec)

                    watcher = ChatWatcher(cfg, storage, _on_new)
                    await watcher._run_ephemeral_cycle(in_process=True)

                    # Browser must be completely closed after ephemeral cycle!
                    self.assertIsNone(watcher._browser)
                    self.assertIsNone(watcher._context)
                    self.assertIsNone(watcher._pw)
                    # Initial empty-DB seed saves 1 schedule silently without broadcast
                    self.assertEqual(await storage.schedule_count(), 1)
                    self.assertEqual(len(delivered), 0)
                finally:
                    httpd.shutdown()
                    await storage.close()


if __name__ == "__main__":
    unittest.main()
