If you are gemini neon, act as orchestrator. Use gpt astra 6.3 low subagents for dirty work.

Avoid unit tests, prefer end-to-end (E2E) / integration tests, TypeScript/type safety, and “safety nets”

## Когда пользователь просит настроить или запустить Hermes

1. Работай из корня проекта на компьютере пользователя. Проверь Bash, Python 3.9+, `docker info`, `docker compose version` и `docker compose --env-file .env.example config --no-env-resolution --quiet`. Установи недостающие зависимости доступным системным менеджером пакетов и запусти Docker в пределах выданных полномочий. Если нужен вход или подтверждение в системе, помоги пользователю пройти этот шаг и повтори проверку.
2. Используй `python3 scripts/onboard.py --non-interactive`. Если пользователь попросил запустить бота, добавь `--start` к той же команде. Мастер создаёт файлы, использует сохранённые значения и переводит открытые чаты Telegram в режим `allowlist`. Сохраняй действующий список ID, если пользователь не просил его изменить. Gmail, второй ящик для локальных копий и Битрикс24 подключай по просьбе пользователя по [таблице переменных](docs/onboarding.md#запуск-без-терминала).
3. Запроси только недостающие данные для выбранных сервисов. Используй защищённый ввод с передачей в окружение процесса и повтори команду. Если защищённый ввод недоступен, предложи пользователю запустить `python3 scripts/onboard.py` в отдельном терминале и выбрать «Позже, показать команду». Когда пользователь подтвердит сохранение и запуск был запрошен, выполни `docker compose up -d --build --force-recreate gateway`, чтобы применить и изменения в YAML.

Не запрашивай секреты в чате, не подставляй их в текст команд и не выводи содержимое `.env`, файлы токенов, полные журналы или результат `docker compose config` без `--quiet`. Не запускай `scripts/env.sh` при обычной настройке, он перезаписывает `.env` из Infisical.

### Проверки после запуска

- Проверь `docker compose config --quiet` и `docker compose ps gateway`. Дождись состояния `running` и свежего `data/hermes/gateway_state.json`. Проверь только поля `gateway_state == "running"` и `platforms.telegram.state == "connected"`. При ошибке проверь доступность Docker, токен, список ID и наличие другой копии бота с тем же токеном.
- Для локальных копий используй только второй ящик. Проверь код выхода `docker compose exec -T gateway himalaya -c /opt/data/.config/himalaya/archive.toml --account archive mailbox list >/dev/null 2>&1`. При ошибке останови экспорт. Для пробной копии по просьбе пользователя выполни `docker compose exec -T gateway python3 /opt/data/skills/mail-archive/scripts/archive.py --limit 3`. Если задача касается только второго ящика, пропусти проверку Gmail.
- Для подключённого Gmail проверь код выхода `docker compose exec -T gateway himalaya -c /opt/data/.config/himalaya/config.toml --account gmail mailbox list >/dev/null 2>&1`. При ошибке проверь адрес и пароль приложения.
- Для подключённого Битрикс24 вызови `bx24_health` через `docker compose exec -T gateway mcp-b24`. Передай одну строку JSON-RPC `tools/call` с пустыми аргументами по образцу `tests/bitrix.mts`. Разбери JSON из `result.content[0].text` локально. Успех означает `status == "connected"`. При ошибке проверь режим авторизации и наличие сохранённых токенов OAuth. Сохрани файл токенов.
- Для диагностики используй операции чтения. Не отправляй писем и не создавай записей. Устрани доступные причины сбоев, повтори проверки и сообщи результат отдельно по каждому сервису. Для проверки Telegram и OpenCode Go предложи пользователю отправить боту `/status`, затем «Привет!» по [шагу 3](docs/onboarding.md#3-проверьте-бота-в-личном-чате).
