"""Automatic schedule forwarder to a VK chat via VK API or Playwright."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from playwright.async_api import Route, async_playwright

from src.browser_watcher import (
    BLOCKED_HOST_SUBSTRINGS,
    OPTIMIZED_CHROMIUM_ARGS,
    extract_vk_peer_id,
    resolve_playwright_channel,
)
from src.config import Config
from src.storage import ScheduleRecord

logger = logging.getLogger(__name__)

VK_API_BASE = "https://api.vk.ru/method"
VK_API_VERSION = "5.199"


class VKSender:
    """Sends schedule images to a VK conversation from the user's account."""

    def __init__(self, config: Config, api_base: str = VK_API_BASE) -> None:
        self.config = config
        self.api_base = api_base.rstrip("/")
        self._send_lock = asyncio.Lock()
        self.last_sent_at: str | None = None
        self.last_error: str | None = None

    @property
    def target_peer_id(self) -> int | None:
        if self.config.vk_target_peer_id is not None:
            return self.config.vk_target_peer_id
        return extract_vk_peer_id(self.config.vk_target_url)

    @property
    def mode(self) -> str:
        if not self.config.vk_enabled:
            return "disabled"
        if self.config.vk_user_token and self.target_peer_id is not None:
            return "api"
        if self.config.vk_target_url:
            return "playwright"
        return "disabled"

    def get_status(self) -> dict[str, Any]:
        """Return diagnostic status dict for /status command."""
        return {
            "mode": self.mode,
            "target_url": self.config.vk_target_url,
            "target_peer_id": self.target_peer_id,
            "last_sent_at": self.last_sent_at,
            "last_error": self.last_error,
        }

    async def send_schedule(self, record: ScheduleRecord) -> tuple[bool, str]:
        """Forward a saved schedule image to the configured VK chat."""
        current_mode = self.mode
        if current_mode == "disabled":
            return False, "disabled"

        file_path = Path(record.file_path)
        if not file_path.exists():
            err = f"Файл {file_path} не найден для отправки в ВК."
            self.last_error = err
            return False, err

        async with self._send_lock:
            try:
                if current_mode == "api":
                    assert self.target_peer_id is not None
                    await self._send_via_api(
                        file_path=file_path,
                        peer_id=self.target_peer_id,
                        message_text=self.config.vk_message_text,
                    )
                else:
                    await self._send_via_playwright(
                        file_path=file_path,
                        message_text=self.config.vk_message_text,
                    )

                self.last_sent_at = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )
                self.last_error = None
                logger.info(
                    "Расписание id=%d отправлено в ВК (%s).", record.id, current_mode
                )
                return True, f"sent:{current_mode}"
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("Ошибка отправки в ВК (%s): %s", current_mode, exc)
                return False, str(exc)

    async def _vk_api_call(
        self,
        session: aiohttp.ClientSession,
        method: str,
        params: dict[str, Any],
    ) -> Any:
        payload = {
            **params,
            "access_token": self.config.vk_user_token,
            "v": VK_API_VERSION,
        }
        async with session.post(f"{self.api_base}/{method}", data=payload) as resp:
            raw = await resp.text()
            data = json.loads(raw)
        if "error" in data:
            err = data["error"]
            raise RuntimeError(
                f"VK API {method} error {err.get('error_code')}: {err.get('error_msg')}"
            )
        return data.get("response")

    async def _send_via_api(
        self,
        file_path: Path,
        peer_id: int,
        message_text: str,
    ) -> None:
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            upload_srv = await self._vk_api_call(
                session, "photos.getMessagesUploadServer", {"peer_id": peer_id}
            )
            upload_url = upload_srv["upload_url"]

            form = aiohttp.FormData()
            form.add_field(
                "photo",
                file_path.read_bytes(),
                filename=file_path.name,
                content_type="image/jpeg",
            )
            async with session.post(upload_url, data=form) as up_resp:
                up_data = json.loads(await up_resp.text())

            saved_list = await self._vk_api_call(
                session,
                "photos.saveMessagesPhoto",
                {
                    "server": up_data["server"],
                    "photo": up_data["photo"],
                    "hash": up_data["hash"],
                },
            )
            photo_item = saved_list[0]
            attachment = f"photo{photo_item['owner_id']}_{photo_item['id']}"
            if photo_item.get("access_key"):
                attachment = f"{attachment}_{photo_item['access_key']}"

            send_params: dict[str, Any] = {
                "peer_id": peer_id,
                "random_id": secrets.randbelow(2_000_000_000) + 1,
                "attachment": attachment,
            }
            if message_text:
                send_params["message"] = message_text

            await self._vk_api_call(session, "messages.send", send_params)

    async def _send_via_playwright(self, file_path: Path, message_text: str) -> None:
        state_path = self.config.session_file_for("vk")
        if not state_path.exists():
            raise RuntimeError(
                "Сессия ВК не найдена. Сначала выполните `python login.py vk`."
            )
        state_path.parent.mkdir(parents=True, exist_ok=True)
        channel = resolve_playwright_channel(self.config.playwright_channel)

        async with async_playwright() as pw:
            launch_kwargs: dict[str, Any] = {
                "headless": self.config.playwright_headless,
                "args": list(OPTIMIZED_CHROMIUM_ARGS),
            }
            if channel:
                launch_kwargs["channel"] = channel

            browser = await pw.chromium.launch(**launch_kwargs)
            context = await browser.new_context(
                viewport={"width": 1100, "height": 720},
                locale="ru-RU",
                storage_state=str(state_path),
            )
            login_failed = False
            try:
                page = await context.new_page()

                async def _route(route: Route) -> None:
                    host = (urlparse(route.request.url).hostname or "").lower()
                    if any(b in host for b in BLOCKED_HOST_SUBSTRINGS):
                        await route.abort()
                        return
                    if route.request.resource_type in {"media", "font"}:
                        await route.abort()
                        return
                    await route.continue_()

                await page.route("**/*", _route)
                await page.goto(
                    self.config.vk_target_url,
                    wait_until="domcontentloaded",
                    timeout=45_000,
                )
                await asyncio.sleep(3)

                cur_url = (page.url or "").lower()
                if (
                    "id.vk.com" in cur_url
                    or "/login" in cur_url
                    or "act=authcheck" in cur_url
                ):
                    login_failed = True
                    raise RuntimeError(
                        "Сессия ВК не авторизована. Запустите `python login.py vk`."
                    )

                # Try direct hidden/visible file input first
                file_input = page.locator("input[type='file']").first
                if await file_input.count() == 0:
                    attach_btn = page.locator(
                        "[aria-label*='Прикрепить'], [aria-label*='Attach'], "
                        "[data-testid*='attach'], button[class*='attach']"
                    ).first
                    if await attach_btn.count() > 0:
                        await attach_btn.click(timeout=5_000)
                        await asyncio.sleep(1)
                    file_input = page.locator("input[type='file']").first

                if await file_input.count() == 0:
                    raise RuntimeError(
                        "Не найдено поле загрузки файла в окне беседы ВК."
                    )

                await file_input.set_input_files(str(file_path))
                await asyncio.sleep(3)

                composer = page.locator(
                    "[role='textbox'], div[contenteditable='true'], textarea"
                ).last
                if message_text and await composer.count() > 0:
                    await composer.click(timeout=5_000)
                    await composer.fill(message_text)

                send_btn = page.locator(
                    "button[aria-label*='Отправить'], button[aria-label*='Send'], "
                    "button[data-testid*='send'], [class*='send_btn'], .im-send-btn"
                ).last
                if await send_btn.count() > 0 and await send_btn.is_visible():
                    await send_btn.click(timeout=5_000)
                elif await composer.count() > 0:
                    await composer.press("Enter")
                else:
                    await page.keyboard.press("Enter")

                await asyncio.sleep(3)
            finally:
                if not login_failed:
                    try:
                        await context.storage_state(
                            path=str(state_path), indexed_db=True
                        )
                    except Exception:
                        pass
                await context.close()
                await browser.close()
