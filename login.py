"""Interactive one-time Playwright login helper exporting portable storage_state."""

from __future__ import annotations

import asyncio
import sys

from playwright.async_api import async_playwright

from src.browser_watcher import OPTIMIZED_CHROMIUM_ARGS, resolve_playwright_channel
from src.config import detect_source_kind, load_config


def _setup_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _resolve_target(cli_arg: str | None, config) -> tuple[str, str]:
    """Return (platform_kind, start_url) based on CLI argument and .env."""
    if cli_arg:
        arg = cli_arg.strip()
        low = arg.lower()
        if low == "vk":
            return "vk", config.vk_target_url or "https://vk.ru/im"
        if low == "max":
            if config.source_kind == "max" and config.source_url:
                return "max", config.source_url
            return "max", "https://web.max.ru/"
        if low.startswith(("http://", "https://")):
            return detect_source_kind(arg) or "max", arg

    if config.source_url and config.source_kind:
        return config.source_kind, config.source_url
    return "max", "https://web.max.ru/"


async def _run_login() -> None:
    config = load_config(require_bot_token=False)
    config.ensure_directories()

    cli_arg = sys.argv[1] if len(sys.argv) > 1 else None
    kind, start_url = _resolve_target(cli_arg, config)
    state_path = config.session_file_for(kind)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    channel = resolve_playwright_channel(config.playwright_channel)

    print(f"=== Одноразовая авторизация ({kind.upper()}) ===")
    print(f"Файл сессии (переносимый в Linux Docker): {state_path}")
    print(f"Браузер: {channel or 'bundled-chromium'}")
    print(f"Открываю: {start_url}")
    print()
    if kind == "max":
        print("1. Войдите в MAX (по QR-коду через телефон).")
        print("2. Откройте группу, куда выкладывают расписание.")
        env_var = "SOURCE_URL"
    else:
        print("1. Войдите в свой аккаунт ВКонтакте.")
        print("2. Откройте беседу класса, куда бот должен отправлять расписание.")
        env_var = "VK_TARGET_URL"
    print("3. Когда чат откроется, вернитесь в это окно и нажмите Enter.")
    print()

    async with async_playwright() as pw:
        launch_kwargs = {
            "headless": False,
            "args": list(OPTIMIZED_CHROMIUM_ARGS),
        }
        if channel:
            launch_kwargs["channel"] = channel

        browser = await pw.chromium.launch(**launch_kwargs)
        context_kwargs = {
            "viewport": {"width": 1100, "height": 760},
            "locale": "ru-RU",
        }
        if state_path.exists():
            context_kwargs["storage_state"] = str(state_path)
        context = await browser.new_context(**context_kwargs)
        try:
            page = await context.new_page()
            await page.goto(start_url, wait_until="domcontentloaded", timeout=60_000)
            await asyncio.to_thread(
                input, "Нажмите Enter после входа и открытия нужного чата/группы... "
            )
            current_url = page.url
            await context.storage_state(path=str(state_path), indexed_db=True)
            print()
            print(f"Сессия сохранена в {state_path}!")
            print(f"Текущий URL: {current_url}")
            print(f"Скопируйте этот URL в .env в переменную {env_var}=...")
        finally:
            await context.close()
            await browser.close()


def main() -> None:
    _setup_utf8_console()
    asyncio.run(_run_login())


if __name__ == "__main__":
    main()
