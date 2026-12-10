# INTEGRATION — интеграционные контракты (текущие)

Статус каждой интеграции помечен явно: `РЕАЛИЗОВАНО` (фактический код),
`ЛЕГАСИ` (в дереве, но недостижимо из API). Стратегические планы и
перспективные интеграции вне границ данного репозитория.

## 1. Текущие интеграции

### 1.1. Codex CLI — РЕАЛИЗОВАНО
- Модуль: `backend/app/codex_provider.py` (`CodexAgentProvider`).
- Вызов: `codex exec --skip-git-repo-check --sandbox read-only --ephemeral
  --ignore-user-config --ignore-rules -C <workspace> --output-schema
  <schema.json> -o result.json [--model M] [изображение] <prompt>`.
- Обнаружение: `CODEX_BIN`/`CODEX_CLI_PATH` → `PATH` →
  `%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe`.
- Контракт ответа: JSON по Pydantic-схеме (`ResearchResponse` /
  `EventResponse` / `ImageResponse`), `extra='forbid'`; файл `result.json`.
- Авторизация: на стороне CLI владельца; приложение не хранит и не раскрывает
  учётные данные.
- Ошибки: коды возврата/сообщения → `quota_snippet` (лимиты),
  `retry_after_seconds` (Retry-After), невалидный вывод → `invalid_output`.
- Таймаут: `CODEX_TIMEOUT` (по умолчанию 180 с); параллелизм: семафор.

### 1.2. OpenCode CLI — РЕАЛИЗОВАНО
- Модуль: `backend/app/opencode_provider.py` (`OpenCodeProvider`).
- Вызов: `opencode run` встроенным агентом `explore` (проектный `opencode.json`:
  deny edit/shell/subagent/question/external_directory; read allow кроме
  чувствительных паттернов); изолированный `XDG_CONFIG_HOME`.
- Обнаружение: `OPENCODE_BIN` → `%APPDATA%\ai.opencode.desktop\cli\*\
  opencode-cli.exe` → `PATH`; `.cmd`-обёртка выполняется через `cmd.exe`.
- Контракт ответа: поток событий JSON; итоговый текст — JSON по схеме
  (`extract_json`/`collect_text`).
- Модели: `OPENCODE_MODEL` + `OPENCODE_FALLBACK_MODELS` (перебор),
  `OPENCODE_VISION_MODEL` (изображения); маркеры общего бесплатного лимита —
  `is_shared_free_limit` (групповая строка `provider_state model='*'`).
- Таймаут: `OPENCODE_TIMEOUT` (300 с).

### 1.3. Внешние веб-источники — РЕАЛИЗОВАНО
- Модули: `source_verification.load_document`, `image_research`.
- Транспорт: httpx (async), User-Agent проекта, таймаут 15 с.
- Обязательные проверки: `public_url` (SSRF-защита), robots.txt,
  детект CAPTCHA/авторизации, лимиты 2 МБ (страницы) / 5 МБ (изображения),
  mime-белый список для изображений.
- Обработка: HTML → текст (BeautifulSoup), извлечение контактов регулярными
  выражениями; контент = данные, не инструкции.

### 1.4. DuckDuckGo HTML — ЛЕГАСИ (недостижимо из API)
- Модуль: `search.py` (`discover`, `fetch_page`, `classify_instrument`).
- Статус: `POST /api/search` создаёт задания очереди и делает `return`; код
  легаси-пути (`SearchRun`, discover/fetch_page) после `return` недостижим.
- Назначение: кандидат в явный no-key fallback поиска (технический вопрос);
  решение (удалить/активировать с SSRF-защитой) — за владельцем (техдолг №1).

### 1.5. Excel-экспорт — РЕАЛИЗОВАНО
- `GET /api/export.xlsx` → openpyxl; защита формульных инъекций (`'`-префикс
  для `= + - @`); только `verified_only()` записи; 404 при пустом реестре.

### 1.6. Браузер и файловая система — РЕАЛИЗОВАНО
- Открытие `http://localhost:<порт>` сценарием запуска; ярлыки рабочего стола.
- `logs/` (журналы с ротацией), `run/` (PID, хеши зависимостей), `uploads/`
  (вложения проверок), временные изолированные каталоги CLI.

## 2. Правила для будущих интеграций (общетехнические)

1. Исследовательская БД не экспонируется наружу локального контура; любая
   экспозиция — только через отдельный ревьюваемый контракт.
2. Контракт фиксируется (схема, версия, аутентификация) ДО реализации;
   изменения контрактов — через ADR (каталог `adr/`).
3. Перед любой публичной интеграцией обязателен архитектурный ревью
   (REVIEW_CHECKLIST п.22: аутентификация, разделение контуров, защита
   персональных данных, SSRF, prompt injection, rate-limiting, аудит) и
   отдельное согласование владельца.
