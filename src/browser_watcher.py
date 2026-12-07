"""Optimized Playwright watcher for MAX and VK with ephemeral low-RAM mode."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    Request,
    Response,
    Route,
    WebSocket,
    async_playwright,
)

from src.config import Config, is_within_active_hours
from src.schedule_detector import should_accept_message
from src.storage import ScheduleRecord, Storage

logger = logging.getLogger(__name__)

OPTIMIZED_CHROMIUM_ARGS: tuple[str, ...] = (
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-sync",
    "--metrics-recording-only",
    "--mute-audio",
    "--no-first-run",
    "--disable-default-apps",
    "--disable-features=Translate,BackForwardCache,MediaRouter",
)

BLOCKED_HOST_SUBSTRINGS: tuple[str, ...] = (
    "top-fwz1.mail.ru",
    "mc.yandex.ru",
    "tns-counter.ru",
    "ad.mail.ru",
    "r.vk.ru",
    "vk-analytics",
    "google-analytics",
    "doubleclick.net",
)

IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}

_CONVO_RE = re.compile(r"/convo/(\d+)")
_SEL_CHAT_RE = re.compile(r"[?&]sel=c(\d+)")
_SEL_NUM_RE = re.compile(r"[?&]sel=(-?\d+)")
_PEER_NUM_RE = re.compile(r"[?&]peer=(-?\d+)")
_MAX_CHAT_RE = re.compile(r"max\.ru/(-?\d+)(?:[/?#]|$)")


@dataclass(frozen=True)
class PhotoCandidate:
    """Normalized incoming photo attachment extracted from MAX or VK."""

    msg_key: str
    sender_id: int | None
    peer_id: int | None
    timestamp: int
    text: str
    photo_url: str


def _playwright_cache_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_path = os.getenv("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if env_path and env_path != "0":
        dirs.append(Path(env_path))
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if local_app_data:
        dirs.append(Path(local_app_data) / "ms-playwright")
    home = Path.home()
    dirs.append(home / ".cache" / "ms-playwright")
    dirs.append(home / "Library" / "Caches" / "ms-playwright")
    return dirs


def _has_bundled_chromium() -> bool:
    for cache_dir in _playwright_cache_dirs():
        if not cache_dir.is_dir():
            continue
        for entry in cache_dir.iterdir():
            if entry.is_dir() and entry.name.startswith("chromium"):
                return True
    return False


def resolve_playwright_channel(configured: str) -> str | None:
    """Resolve Playwright browser channel ('auto', 'chromium', 'msedge', 'chrome')."""
    cleaned = (configured or "").strip().lower()
    if not cleaned or cleaned == "chromium":
        return None
    if cleaned != "auto":
        return cleaned

    if _has_bundled_chromium():
        return None

    edge_paths = (
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    )
    if any(p.exists() for p in edge_paths):
        return "msedge"

    chrome_paths = (
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    )
    if any(p.exists() for p in chrome_paths):
        return "chrome"

    return None


def extract_vk_peer_id(url: str) -> int | None:
    """Extract numeric VK peer_id from convo/sel/peer URL."""
    if not url:
        return None
    m = _CONVO_RE.search(url)
    if m:
        return int(m.group(1))
    m = _SEL_CHAT_RE.search(url)
    if m:
        return 2_000_000_000 + int(m.group(1))
    m = _SEL_NUM_RE.search(url)
    if m:
        return int(m.group(1))
    m = _PEER_NUM_RE.search(url)
    if m:
        return int(m.group(1))
    return None


def extract_max_chat_id(url: str) -> int | None:
    """Extract numeric MAX chatId from URL like https://web.max.ru/-1234567890."""
    if not url:
        return None
    m = _MAX_CHAT_RE.search(url)
    return int(m.group(1)) if m else None


def pick_best_vk_photo_url(photo_obj: dict[str, Any]) -> str | None:
    """Pick the highest-resolution URL from a VK photo object."""
    if not isinstance(photo_obj, dict):
        return None
    sizes = photo_obj.get("sizes")
    if isinstance(sizes, list) and sizes:
        best_url: str | None = None
        best_area = -1
        for item in sizes:
            if not isinstance(item, dict):
                continue
            url = item.get("url") or item.get("src")
            if not isinstance(url, str) or not url.startswith("http"):
                continue
            w = int(item.get("width") or 0)
            h = int(item.get("height") or 0)
            area = w * h
            if area >= best_area:
                best_area = area
                best_url = url
        if best_url:
            return best_url

    orig = photo_obj.get("orig_photo")
    if isinstance(orig, dict):
        orig_url = orig.get("url")
        if isinstance(orig_url, str) and orig_url.startswith("http"):
            return orig_url

    direct = photo_obj.get("url")
    if isinstance(direct, str) and direct.startswith("http"):
        return direct
    return None


def _as_int_or_none(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _pick_image_url_from_dict(obj: dict[str, Any]) -> str | None:
    for key in ("baseUrl", "origUrl", "url", "src", "photoUrl"):
        val = obj.get(key)
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            return val
    for list_key in ("sizes", "variants", "thumbs"):
        items = obj.get(list_key)
        if isinstance(items, list) and items:
            picked = pick_best_vk_photo_url({"sizes": items})
            if picked:
                return picked
    return None


def extract_messages_from_vk_json(
    payload: Any, target_peer_id: int | None = None
) -> list[PhotoCandidate]:
    """Recursively extract VK photo/image-doc message attachments from JSON payloads."""
    results: list[PhotoCandidate] = []
    seen_keys: set[str] = set()

    def _walk(node: Any, inherited_peer: int | None = None) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item, inherited_peer)
            return
        if not isinstance(node, dict):
            return

        current_peer = _as_int_or_none(node.get("peer_id")) or inherited_peer
        attachments = node.get("attachments")
        if isinstance(attachments, list) and attachments:
            msg_id = _as_int_or_none(node.get("id")) or _as_int_or_none(
                node.get("conversation_message_id")
            )
            sender_id = _as_int_or_none(node.get("from_id")) or _as_int_or_none(
                node.get("sender_id")
            )
            ts = _as_int_or_none(node.get("date")) or 0
            text = str(node.get("text") or "")

            if (
                target_peer_id is None
                or current_peer is None
                or current_peer == target_peer_id
            ):
                for idx, att in enumerate(attachments):
                    if not isinstance(att, dict):
                        continue
                    att_type = str(att.get("type") or "").lower()
                    url: str | None = None
                    att_id: Any = None
                    if att_type == "photo" and isinstance(att.get("photo"), dict):
                        photo = att["photo"]
                        url = pick_best_vk_photo_url(photo)
                        att_id = photo.get("id")
                    elif att_type == "doc" and isinstance(att.get("doc"), dict):
                        doc = att["doc"]
                        ext = str(doc.get("ext") or "").lower()
                        if ext in IMAGE_EXTS:
                            doc_url = doc.get("url")
                            if isinstance(doc_url, str) and doc_url.startswith("http"):
                                url = doc_url
                            att_id = doc.get("id")

                    if not url:
                        continue
                    key_base = (
                        f"vk:{current_peer or 0}:{msg_id or 0}:{att_id or idx}"
                        if (msg_id or att_id)
                        else f"vk:url:{hashlib.sha1(url.encode('utf-8')).hexdigest()[:16]}"
                    )
                    if key_base not in seen_keys:
                        seen_keys.add(key_base)
                        results.append(
                            PhotoCandidate(
                                msg_key=key_base,
                                sender_id=sender_id,
                                peer_id=current_peer,
                                timestamp=ts,
                                text=text,
                                photo_url=url,
                            )
                        )

        for value in node.values():
            if isinstance(value, (dict, list)):
                _walk(value, current_peer)

    _walk(payload)
    return results


def extract_messages_from_max_json(
    payload: Any, target_chat_id: int | None = None
) -> list[PhotoCandidate]:
    """Recursively extract MAX message photo/file attachments (including forwarded posts)."""
    results: list[PhotoCandidate] = []
    seen_keys: set[str] = set()

    def _walk(
        node: Any,
        inherited_chat_id: int | None = None,
        outer_msg_id: Any = None,
        outer_ts: int = 0,
        outer_sender: int | None = None,
        outer_text: str = "",
    ) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(
                    item,
                    inherited_chat_id,
                    outer_msg_id,
                    outer_ts,
                    outer_sender,
                    outer_text,
                )
            return
        if not isinstance(node, dict):
            return

        chat_id = (
            _as_int_or_none(node.get("chatId"))
            or _as_int_or_none(node.get("chat_id"))
            or inherited_chat_id
        )

        # Distinguish outer group message vs nested forwarded message (`link.message`)
        node_msg_id = node.get("id") or node.get("cid") or node.get("messageId")
        effective_msg_id = outer_msg_id if outer_msg_id is not None else node_msg_id

        node_sender = (
            _as_int_or_none(node.get("sender"))
            or _as_int_or_none(node.get("senderId"))
            or _as_int_or_none(node.get("from_id"))
        )
        effective_sender = outer_sender if outer_sender is not None else node_sender

        ts_raw = _as_int_or_none(node.get("time")) or _as_int_or_none(
            node.get("date")
        ) or 0
        node_ts = ts_raw // 1000 if ts_raw > 10_000_000_000 else ts_raw
        effective_ts = outer_ts if outer_ts else node_ts

        node_text = str(node.get("text") or node.get("caption") or "").strip()
        combined_text = (
            f"{outer_text}\n{node_text}".strip()
            if (outer_text and node_text and outer_text != node_text)
            else (node_text or outer_text)
        )

        attaches = node.get("attaches")
        if not isinstance(attaches, list):
            attaches = node.get("attachments")

        if isinstance(attaches, list) and attaches:
            if (
                target_chat_id is None
                or chat_id is None
                or chat_id == target_chat_id
            ):
                for idx, att in enumerate(attaches):
                    if not isinstance(att, dict):
                        continue
                    att_type = str(att.get("_type") or att.get("type") or "").upper()
                    url: str | None = None
                    if att_type == "PHOTO":
                        url = _pick_image_url_from_dict(att)
                        if not url and isinstance(att.get("photo"), dict):
                            url = _pick_image_url_from_dict(att["photo"])
                    elif att_type == "FILE":
                        name = str(
                            att.get("name") or att.get("fileName") or ""
                        ).lower()
                        ext = name.rsplit(".", 1)[-1] if "." in name else ""
                        if ext in IMAGE_EXTS:
                            url = _pick_image_url_from_dict(att)

                    if not url:
                        continue
                    att_id = (
                        att.get("photoId")
                        or att.get("fileId")
                        or att.get("id")
                        or idx
                    )
                    key = (
                        f"max:{chat_id or 0}:{effective_msg_id}:{att_id}"
                        if effective_msg_id is not None
                        else f"max:url:{hashlib.sha1(url.encode('utf-8')).hexdigest()[:16]}"
                    )
                    if key not in seen_keys:
                        seen_keys.add(key)
                        results.append(
                            PhotoCandidate(
                                msg_key=key,
                                sender_id=effective_sender,
                                peer_id=chat_id,
                                timestamp=effective_ts,
                                text=combined_text,
                                photo_url=url,
                            )
                        )

        for key_name, value in node.items():
            if not isinstance(value, (dict, list)):
                continue
            if key_name == "link" and isinstance(value, dict):
                # Preserve outer message identity & timestamp for forwarded posts
                _walk(
                    value,
                    chat_id,
                    outer_msg_id=effective_msg_id,
                    outer_ts=effective_ts,
                    outer_sender=effective_sender,
                    outer_text=combined_text,
                )
            elif key_name == "message" and outer_msg_id is not None:
                _walk(
                    value,
                    chat_id,
                    outer_msg_id=outer_msg_id,
                    outer_ts=outer_ts,
                    outer_sender=outer_sender,
                    outer_text=outer_text,
                )
            else:
                _walk(value, chat_id)

    _walk(payload)
    return results


def _ext_from_url_and_bytes(url: str, data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:2] == b"\xff\xd8":
        return "jpg"
    path = urlparse(url).path.lower()
    for ext in IMAGE_EXTS:
        if path.endswith(f".{ext}"):
            return ext
    return "jpg"


def upgrade_max_image_url(url: str) -> str:
    """Strip thumbnail `fn=` parameter from i.oneme.ru URLs to fetch full resolution."""
    if not url:
        return url
    parsed = urlparse(url)
    if not (parsed.hostname or "").lower().endswith("oneme.ru"):
        return url
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    filtered = [(k, v) for k, v in pairs if k != "fn"]
    if len(filtered) == len(pairs):
        return url
    return urlunparse(parsed._replace(query=urlencode(filtered, doseq=True)))


def stable_image_dedup_key(prefix: str, url: str, msg_id: str = "") -> str:
    """Compute a stable deduplication key ignoring rotating `expires`/`fn` params."""
    clean_id = msg_id.strip()
    if clean_id:
        return f"{prefix}:dom:{clean_id}"
    parsed = urlparse(url)
    if (parsed.hostname or "").lower().endswith("oneme.ru"):
        r_vals = parse_qs(parsed.query).get("r")
        if r_vals and r_vals[0]:
            digest = hashlib.sha1(r_vals[0].encode("utf-8")).hexdigest()[:16]
            return f"{prefix}:oneme:{digest}"
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:dom:{digest}"


class ChatWatcher:
    """Optimized Playwright watcher supporting ephemeral low-RAM and persistent modes."""

    def __init__(
        self,
        config: Config,
        storage: Storage,
        on_new_schedule: Callable[[ScheduleRecord], Awaitable[None]],
        on_session_expired: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.on_new_schedule = on_new_schedule
        self.on_session_expired = on_session_expired

        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._queue: asyncio.Queue[PhotoCandidate] = asyncio.Queue()
        self._stop_event = asyncio.Event()
        self._check_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task[Any]] = []
        self._collect_buffer: list[PhotoCandidate] | None = None
        self._session_alert_sent = False

        self._last_check_at: str | None = None
        self._last_error: str | None = None
        self._running = False

    def get_status(self) -> dict[str, Any]:
        """Return diagnostic status dict for /status command."""
        return {
            "running": self._running,
            "playwright_mode": self.config.playwright_mode,
            "browser_open": self._context is not None,
            "source_kind": self.config.source_kind or "manual",
            "source_url": self.config.source_url,
            "last_check_at": self._last_check_at,
            "last_error": self._last_error,
            "session_expired": self._session_alert_sent,
            "queue_size": self._queue.qsize(),
        }

    async def start(self) -> None:
        """Start watcher in configured mode ('ephemeral' or 'persistent')."""
        if not self.config.source_url:
            logger.info("SOURCE_URL не задан — watcher не запускается.")
            return

        self.config.ensure_directories()
        self._stop_event.clear()
        self._running = True

        try:
            if self.config.playwright_mode == "ephemeral":
                await self._run_ephemeral_cycle()
                await self._ephemeral_poll_loop()
            else:
                await self._launch_browser()
                await self._seed_or_sync_persistent()
                self._tasks = [
                    asyncio.create_task(self._worker_loop(), name="watcher-worker"),
                    asyncio.create_task(self._poll_loop(), name="watcher-poll"),
                ]
                await asyncio.gather(*self._tasks)
        except asyncio.CancelledError:
            raise
        finally:
            self._running = False
            await self.stop()

    async def stop(self) -> None:
        """Gracefully stop background tasks and close Playwright context."""
        self._stop_event.set()
        for task in self._tasks:
            if not task.done():
                task.cancel()
        self._tasks.clear()
        await self._close_browser()

    async def _close_browser(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            except Exception as exc:
                logger.debug("Ошибка при закрытии context: %s", exc)
            self._context = None
            self._page = None

        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception as exc:
                logger.debug("Ошибка при закрытии browser: %s", exc)
            self._browser = None

        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception as exc:
                logger.debug("Ошибка при остановке Playwright: %s", exc)
            self._pw = None

    async def _launch_browser(self) -> None:
        if self._pw is None:
            self._pw = await async_playwright().start()

        channel = resolve_playwright_channel(self.config.playwright_channel)
        state_path = self.config.session_file_for(self.config.source_kind or "default")
        state_path.parent.mkdir(parents=True, exist_ok=True)
        logger.info(
            "Запуск Playwright (%s, mode=%s), сессия=%s, headless=%s, channel=%s",
            self.config.source_kind.upper(),
            self.config.playwright_mode,
            state_path,
            self.config.playwright_headless,
            channel or "bundled-chromium",
        )
        launch_kwargs: dict[str, Any] = {
            "headless": self.config.playwright_headless,
            "args": list(OPTIMIZED_CHROMIUM_ARGS),
        }
        if channel:
            launch_kwargs["channel"] = channel

        self._browser = await self._pw.chromium.launch(**launch_kwargs)
        context_kwargs: dict[str, Any] = {
            "viewport": {"width": 1280, "height": 800},
            "locale": "ru-RU",
        }
        if state_path.exists():
            context_kwargs["storage_state"] = str(state_path)
        self._context = await self._browser.new_context(**context_kwargs)
        self._page = await self._context.new_page()
        await self._attach_page_hooks(self._page)

    async def _attach_page_hooks(self, page: Page) -> None:
        async def _route_handler(route: Route) -> None:
            req: Request = route.request
            host = (urlparse(req.url).hostname or "").lower()
            if any(blocked in host for blocked in BLOCKED_HOST_SUBSTRINGS):
                await route.abort()
                return
            if self.config.source_kind == "vk":
                if req.resource_type in {"image", "media", "font"}:
                    await route.abort()
                    return
            else:
                if req.resource_type in {"media", "font"}:
                    await route.abort()
                    return
            await route.continue_()

        await page.route("**/*", _route_handler)

        def _on_response(response: Response) -> None:
            asyncio.create_task(self._handle_response(response))

        def _on_ws(ws: WebSocket) -> None:
            def _on_frame(payload: str | bytes) -> None:
                if isinstance(payload, bytes):
                    try:
                        text_payload = payload.decode("utf-8")
                    except UnicodeDecodeError:
                        return
                else:
                    text_payload = payload
                self._handle_ws_payload(text_payload)

            ws.on("framereceived", _on_frame)

        page.on("response", _on_response)
        if self.config.source_kind == "max":
            page.on("websocket", _on_ws)

    def _enqueue_candidates(self, candidates: list[PhotoCandidate]) -> None:
        for cand in candidates:
            if self._collect_buffer is not None:
                self._collect_buffer.append(cand)
            else:
                self._queue.put_nowait(cand)

    def _extract_max_candidates(self, data: Any) -> list[PhotoCandidate]:
        target_chat_id = extract_max_chat_id(self.config.source_url)
        return extract_messages_from_max_json(data, target_chat_id=target_chat_id)

    def _handle_ws_payload(self, text_payload: str) -> None:
        if not text_payload or "{" not in text_payload:
            return
        try:
            data = json.loads(text_payload)
        except Exception:
            return
        candidates = self._extract_max_candidates(data)
        if candidates:
            self._enqueue_candidates(candidates)

    async def _handle_response(self, response: Response) -> None:
        if response.status != 200:
            return
        url = response.url
        content_type = (response.headers.get("content-type") or "").lower()
        if "json" not in content_type and "javascript" not in content_type:
            if "al_im.php" not in url and "api.vk." not in url:
                return
        try:
            raw_text = await response.text()
        except Exception:
            return
        if not raw_text or "{" not in raw_text:
            return
        cleaned = raw_text.lstrip()
        if cleaned.startswith("<!--"):
            idx = cleaned.find("{")
            if idx == -1:
                return
            cleaned = cleaned[idx:]
        try:
            data = json.loads(cleaned)
        except Exception:
            return

        if self.config.source_kind == "vk":
            target_peer = extract_vk_peer_id(self.config.source_url)
            candidates = extract_messages_from_vk_json(data, target_peer)
        else:
            candidates = self._extract_max_candidates(data)
        if candidates:
            self._enqueue_candidates(candidates)

    async def _ephemeral_poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self.config.poll_interval
                )
                break
            except asyncio.TimeoutError:
                pass
            if not is_within_active_hours(self.config.active_hours):
                logger.debug("Вне окна ACTIVE_HOURS — пропускаю плановую проверку.")
                continue
            await self._run_ephemeral_cycle()

    async def _run_ephemeral_cycle(self, in_process: bool = False) -> None:
        """Run one ephemeral browser check (in an isolated subprocess by default)."""
        if not in_process:
            await self.run_ephemeral_in_subprocess()
            return

        async with self._check_lock:
            need_seed = await self.storage.schedule_count() == 0
            collected: list[PhotoCandidate] = []
            self._collect_buffer = collected
            new_records: list[ScheduleRecord] = []

            try:
                await self._launch_browser()
                assert self._page is not None
                await self._page.goto(
                    self.config.source_url, wait_until="domcontentloaded", timeout=45_000
                )
                if self.config.source_kind == "max":
                    try:
                        await self._page.wait_for_selector(
                            "img[src*='oneme.ru']", timeout=15_000
                        )
                    except Exception:
                        pass
                await asyncio.sleep(5)
                self._last_check_at = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )
                await self._check_login_wall()
                ws_api_count = len(collected)
                dom_cands = await self._scan_dom_images()
                if dom_cands:
                    collected.extend(dom_cands)

                logger.info(
                    "Проверка %s: WS/API кандидатов=%d, DOM кандидатов=%d, login_wall=%s",
                    self.config.source_kind.upper(),
                    ws_api_count,
                    len(dom_cands),
                    self._session_alert_sent,
                )

                self._collect_buffer = None
                if need_seed:
                    await self._finalize_initial_seed(collected)
                else:
                    # Process oldest-to-newest so deliveries happen in chronological order
                    ordered = sorted(
                        enumerate(collected),
                        key=lambda pair: (pair[1].timestamp, pair[0]),
                    )
                    for _, cand in ordered:
                        rec = await self._process_candidate(cand, emit=False)
                        if rec is not None:
                            new_records.append(rec)
                self._last_error = None
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("Ошибка проверки в ephemeral-режиме: %s", exc)
            finally:
                self._collect_buffer = None
                await self._close_browser()

            # Deliver AFTER closing the source browser to keep peak RAM low
            for rec in new_records:
                try:
                    await self.on_new_schedule(rec)
                except Exception as exc:
                    logger.exception(
                        "Ошибка рассылки расписания id=%d: %s", rec.id, exc
                    )

    async def run_ephemeral_in_subprocess(self) -> None:
        """Spawn a short-lived worker subprocess so Chromium/Playwright RAM is freed 100%."""
        async with self._check_lock:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "src.ephemeral_worker",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout_bytes, _ = await proc.communicate()
            output = stdout_bytes.decode("utf-8", errors="replace")

            result_data: dict[str, Any] | None = None
            for line in output.splitlines():
                if line.startswith("RESULT_JSON:"):
                    try:
                        result_data = json.loads(line[len("RESULT_JSON:") :])
                    except Exception:
                        pass
                elif line.strip():
                    logger.info("[worker] %s", line.strip())

            if proc.returncode != 0 and result_data is None:
                self._last_error = f"worker exited with code {proc.returncode}"
                logger.warning("ephemeral_worker завершился с кодом %s", proc.returncode)
                return

            if result_data:
                self._last_check_at = result_data.get("last_check_at") or datetime.now(
                    timezone.utc
                ).isoformat(timespec="seconds")
                self._last_error = result_data.get("last_error")
                expired = bool(result_data.get("session_expired"))
                if expired and not self._session_alert_sent:
                    self._session_alert_sent = True
                    if self.on_session_expired is not None:
                        await self.on_session_expired(
                            f"Сессия {self.config.source_kind.upper()} слетела (требуется вход). "
                            f"Запустите `python login.py {self.config.source_kind}` для повторной авторизации."
                        )
                elif not expired:
                    self._session_alert_sent = False

                for rec_id in result_data.get("new_ids") or []:
                    rec = await self.storage.get_schedule_by_id(int(rec_id))
                    if rec is not None:
                        try:
                            await self.on_new_schedule(rec)
                        except Exception as exc:
                            logger.exception(
                                "Ошибка рассылки расписания id=%d: %s", rec.id, exc
                            )

    async def _seed_or_sync_persistent(self) -> None:
        assert self._page is not None
        need_seed = await self.storage.schedule_count() == 0
        seed_buf: list[PhotoCandidate] = []
        self._collect_buffer = seed_buf if need_seed else None

        await self._page.goto(
            self.config.source_url, wait_until="domcontentloaded", timeout=45_000
        )
        if self.config.source_kind == "max":
            try:
                await self._page.wait_for_selector(
                    "img[src*='oneme.ru']", timeout=15_000
                )
            except Exception:
                pass
        await asyncio.sleep(5)
        self._last_check_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

        await self._check_login_wall()
        dom_cands = await self._scan_dom_images()
        if dom_cands:
            self._enqueue_candidates(dom_cands)

        self._collect_buffer = None
        if need_seed:
            await self._finalize_initial_seed(seed_buf)

    async def _finalize_initial_seed(self, candidates: list[PhotoCandidate]) -> None:
        """Quietly save at most the newest matching schedule and mark older items seen."""
        if not candidates:
            return

        ordered = sorted(
            enumerate(candidates),
            key=lambda pair: (pair[1].timestamp, pair[0]),
            reverse=True,
        )
        saved_one = False
        for _, cand in ordered:
            if await self.storage.has_seen(cand.msg_key):
                continue
            if (
                self.config.sender_ids
                and cand.sender_id is not None
                and cand.sender_id not in self.config.sender_ids
            ):
                await self.storage.mark_seen(cand.msg_key)
                continue

            if not saved_one:
                img_bytes = await self._download_image(cand.photo_url)
                if img_bytes:
                    accepted, reason = should_accept_message(
                        cand.text,
                        img_bytes,
                        self.config.filter_mode,
                        self.config.schedule_keywords,
                    )
                    if accepted:
                        await self._store_schedule_bytes(cand, img_bytes)
                        logger.info(
                            "Стартовое сохранение последнего расписания (%s) без рассылки.",
                            reason,
                        )
                        saved_one = True
            await self.storage.mark_seen(cand.msg_key)

    async def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                cand = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            try:
                await self._process_candidate(cand, emit=True)
            except Exception as exc:
                self._last_error = str(exc)
                logger.exception("Ошибка обработки сообщения %s: %s", cand.msg_key, exc)

    async def _process_candidate(
        self, cand: PhotoCandidate, emit: bool = True
    ) -> ScheduleRecord | None:
        if await self.storage.has_seen(cand.msg_key):
            return None

        if (
            self.config.sender_ids
            and cand.sender_id is not None
            and cand.sender_id not in self.config.sender_ids
        ):
            await self.storage.mark_seen(cand.msg_key)
            return None

        img_bytes = await self._download_image(cand.photo_url)
        if not img_bytes:
            return None

        img_hash = hashlib.sha256(img_bytes).hexdigest()
        if await self.storage.has_image_hash(img_hash):
            await self.storage.mark_seen(cand.msg_key)
            return None

        accepted, reason = should_accept_message(
            cand.text,
            img_bytes,
            self.config.filter_mode,
            self.config.schedule_keywords,
        )
        await self.storage.mark_seen(cand.msg_key)
        if not accepted:
            logger.debug("Пропущена картинка %s (%s)", cand.msg_key, reason)
            return None

        record = await self._store_schedule_bytes(cand, img_bytes, img_hash=img_hash)
        logger.info("Новое расписание сохранено (%s): id=%d", reason, record.id)
        if emit:
            await self.on_new_schedule(record)
        return record

    async def _store_schedule_bytes(
        self,
        cand: PhotoCandidate,
        img_bytes: bytes,
        img_hash: str | None = None,
    ) -> ScheduleRecord:
        digest = img_hash or hashlib.sha256(img_bytes).hexdigest()
        ext = _ext_from_url_and_bytes(cand.photo_url, img_bytes)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        self.config.images_dir.mkdir(parents=True, exist_ok=True)
        file_path = self.config.images_dir / f"schedule_{stamp}_{digest[:8]}.{ext}"
        file_path.write_bytes(img_bytes)
        return await self.storage.save_schedule(
            image_hash=digest,
            source_msg_id=cand.msg_key,
            sender_id=cand.sender_id,
            caption=cand.text.strip(),
            file_path=str(file_path),
        )

    async def _download_image(self, url: str) -> bytes | None:
        if url.startswith("data:image/") and ";base64," in url:
            try:
                _, b64 = url.split(";base64,", 1)
                return base64.b64decode(b64)
            except Exception:
                return None

        if url.startswith("blob:") and self._page is not None:
            try:
                b64_data = await self._page.evaluate(
                    """async (blobUrl) => {
                        const resp = await fetch(blobUrl);
                        const buf = await resp.arrayBuffer();
                        const bytes = new Uint8Array(buf);
                        let bin = '';
                        for (let i = 0; i < bytes.length; i++) {
                            bin += String.fromCharCode(bytes[i]);
                        }
                        return btoa(bin);
                    }""",
                    url,
                )
                return base64.b64decode(b64_data)
            except Exception as exc:
                logger.warning("Не удалось прочитать blob-изображение: %s", exc)
                return None

        if self._context is None:
            return None
        urls_to_try = [url]
        upgraded = upgrade_max_image_url(url)
        if upgraded != url:
            urls_to_try = [upgraded, url]

        for candidate_url in urls_to_try:
            safe_url = candidate_url.split("?", 1)[0]
            try:
                resp = await self._context.request.get(candidate_url, timeout=20_000)
                if resp.ok:
                    return await resp.body()
                logger.warning("HTTP %s при скачивании %s", resp.status, safe_url)
            except Exception as exc:
                logger.warning("Ошибка скачивания %s: %s", safe_url, exc)
        return None

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self.config.poll_interval
                )
                break
            except asyncio.TimeoutError:
                pass
            if not is_within_active_hours(self.config.active_hours):
                continue
            await self._run_single_check()

    async def force_check(self) -> str:
        """Manually trigger a check from Telegram /check command."""
        if not self._running:
            return "Мониторинг не активен."
        if self.config.playwright_mode == "ephemeral":
            await self._run_ephemeral_cycle()
        else:
            if self._page is None:
                return "Страница браузера не инициализирована."
            await self._run_single_check(reload_page=True)

        if self._session_alert_sent:
            return "Обнаружен экран входа. Запустите login.py и обновите сессию."
        if self._last_error:
            return f"Проверка выполнена с ошибкой: {self._last_error}"
        return "Проверка выполнена успешно."

    async def _run_single_check(self, reload_page: bool = False) -> None:
        async with self._check_lock:
            try:
                await self._ensure_page_alive()
                assert self._page is not None
                if reload_page:
                    await self._page.reload(
                        wait_until="domcontentloaded", timeout=35_000
                    )
                    await asyncio.sleep(3)
                self._last_check_at = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )
                await self._check_login_wall()
                cands = await self._scan_dom_images()
                for cand in cands:
                    self._queue.put_nowait(cand)
                self._last_error = None
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("Ошибка периодической проверки: %s", exc)

    async def _ensure_page_alive(self) -> None:
        if self._context is None:
            await self._launch_browser()
            assert self._page is not None
            await self._page.goto(
                self.config.source_url, wait_until="domcontentloaded", timeout=45_000
            )
            return
        if self._page is None or self._page.is_closed():
            self._page = await self._context.new_page()
            await self._attach_page_hooks(self._page)
            await self._page.goto(
                self.config.source_url, wait_until="domcontentloaded", timeout=45_000
            )

    async def _check_login_wall(self) -> None:
        if self._page is None:
            return
        current_url = (self._page.url or "").lower()
        is_login = False
        if self.config.source_kind == "vk":
            if (
                "id.vk.com" in current_url
                or "/login" in current_url
                or "act=authcheck" in current_url
            ):
                is_login = True
        else:
            try:
                has_qr_or_auth = await self._page.evaluate(
                    """() => {
                        const text = (document.body?.innerText || '').toLowerCase();
                        return (
                            text.includes('войдите по qr') ||
                            text.includes('вход по qr') ||
                            text.includes('введите номер телефона')
                        );
                    }"""
                )
                is_login = bool(has_qr_or_auth)
            except Exception:
                is_login = False

        if is_login:
            if not self._session_alert_sent:
                self._session_alert_sent = True
                if self.on_session_expired is not None:
                    await self.on_session_expired(
                        f"Сессия {self.config.source_kind.upper()} слетела (требуется вход). "
                        f"Запустите `python login.py {self.config.source_kind}` для повторной авторизации."
                    )
        else:
            self._session_alert_sent = False

    async def _scan_dom_images(self) -> list[PhotoCandidate]:
        """Lightweight DOM fallback to catch visible large attachment images."""
        if self._page is None or self._page.is_closed():
            return []
        try:
            items = await self._page.evaluate(
                """() => {
                    const out = [];
                    const imgs = Array.from(document.querySelectorAll('img'));
                    for (const img of imgs) {
                        const src = img.currentSrc || img.src || '';
                        if (!src || src.startsWith('data:')) continue;
                        const rect = img.getBoundingClientRect();
                        if (rect.width > 0 && (rect.width < 150 || rect.height < 80)) {
                            continue;
                        }
                        if (img.naturalWidth > 0 && (img.naturalWidth < 300 || img.naturalHeight < 150)) {
                            continue;
                        }
                        if (src.includes('avatar') || src.includes('emoji') || src.includes('sticker')) {
                            continue;
                        }
                        const container = img.closest('[data-msgid], [data-id], [class*="message"], [class*="Message"]');
                        const msgText = container ? (container.innerText || '').slice(0, 300) : '';
                        const msgId = container?.getAttribute('data-msgid') || container?.getAttribute('data-id') || '';
                        out.push({ src, msgText, msgId });
                    }
                    return out.slice(-10);
                }"""
            )
        except Exception:
            return []

        results: list[PhotoCandidate] = []
        prefix = self.config.source_kind or "dom"
        for item in items or []:
            src = str(item.get("src") or "")
            if not src:
                continue
            if prefix == "max" and src.startswith("data:"):
                continue
            if prefix == "vk" and "userapi.com" not in src and not src.startswith("http"):
                continue
            msg_id = str(item.get("msgId") or "").strip()
            key = stable_image_dedup_key(prefix, src, msg_id)
            results.append(
                PhotoCandidate(
                    msg_key=key,
                    sender_id=None,
                    peer_id=None,
                    timestamp=0,
                    text="" if prefix == "max" else str(item.get("msgText") or ""),
                    photo_url=src,
                )
            )
        return results
