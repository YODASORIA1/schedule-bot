# Бот школьного расписания (MAX → Telegram + ВК)

Лёгкий бот на `aiogram 3` + оптимизированном `Playwright`, который:
1. Следит за группой в **MAX** (или беседой в ВК) по расписанию или в реальном времени.
2. Отфильтровывает флуд/объявления и забирает только таблицы расписания (`FILTER_MODE=smart` на `Pillow`).
3. Сразу рассылает картинку всем подписчикам в **Telegram** (с переиспользованием `file_id`).
4. Автоматически пересылает это же расписание в нужную беседу **ВКонтакте** от твоего имени (через VK API или Playwright).

## Потребление памяти (RAM)

- По умолчанию включён **`PLAYWRIGHT_MODE=ephemeral`** и `ACTIVE_HOURS=07:00-22:00`:
  - 95% времени в памяти работает только Telegram-бот (**~35–45 МБ RAM**).
  - Раз в `POLL_INTERVAL` (по умолчанию 5 минут) на ~10 секунд открывается `headless` Chromium, проверяет новые посты, отправляет их и **полностью закрывается**.
- Если нужна мгновенная доставка по WebSocket без задержки (и есть ~250–350 МБ свободной RAM), поставьте `PLAYWRIGHT_MODE=persistent`.

## Быстрый старт на Windows

```powershell
python -m venv .venv
.venv\Scripts\pip.exe install -r requirements.txt
copy .env.example .env
```

1. В `.env` заполните `TG_BOT_TOKEN`, `ADMIN_IDS`, `SOURCE_URL` (например `https://web.max.ru/-1234567890`) и `VK_TARGET_URL` (ссылка на беседу ВК, куда кидать расписание).
2. Пройдите одноразовый вход в MAX (по QR-коду) и в ВК (если не используете `VK_USER_TOKEN`):
   ```powershell
   .venv\Scripts\python.exe login.py max
   .venv\Scripts\python.exe login.py vk
   ```
3. Запустите бота:
   ```powershell
   .venv\Scripts\python.exe main.py
   ```

## Деплой на VPS (`docker compose`)

Поскольку сессии MAX и ВК экспортируются в переносимый JSON (`data/sessions/max_state.json` и `data/sessions/vk_state.json`), вход с Windows без проблем работает внутри Linux-контейнера:
1. Авторизуйтесь локально через `login.py max` и `login.py vk`.
2. Скопируйте проект вместе с `.env` и папкой `data/sessions` на сервер (`your-vps-host`).
3. Запустите контейнер (лимит памяти 512 МБ уже прописан в `docker-compose.yml`):
   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```

## Команды в Telegram

- `/start`, `/schedule` — последнее расписание
- `/history` — последние 5 расписаний
- `/notify` — включить/выключить автоуведомления
- `/subscribe` — подписать групповой чат в Telegram
- `/check` *(админ)* — принудительно проверить источник прямо сейчас
- `/status` *(админ)* — режим Playwright, состояние источника, статистика подписчиков и статус отправки в ВК
