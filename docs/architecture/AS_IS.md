# AS-IS — фактическая архитектура Concert Scout

Документ описывает текущее состояние **на основании фактического исходного кода**
(ветка `main`/`fix/post-audit-regressions`, коммит `473c563`, дата 10.12.2026).
Планируемая функциональность и стратегические планы вне границ данного
репозитория; документ описывает только фактическое состояние кода.
Диаграммы: `C4.md`, `DATA_MODEL.md`, `RESEARCH_PIPELINE.md`.
Модель безопасности: `SECURITY.md`. Интеграции: `INTEGRATION.md`.

## 1. Назначение и границы системы

Concert Scout — локальное однопользовательское приложение поиска
некоммерческих площадок для детско-юношеских академических концертов.
Система:

- ищет реальные учреждения (библиотеки, дома культуры — с исключениями,
  госпитали, реабилитационные центры, пансионаты, центры «Активное долголетие»,
  музеи и др.) через внешние исследовательские CLI;
- сохраняет результаты только после валидации: кандидаты → точное совпадение
  с загруженным источником → карточка реестра; утверждения подтверждаются
  точными цитатами;
- ведёт единую персистентную очередь заданий, переживает перезапуски и
  исчерпание лимитов провайдеров;
- предоставляет REST API, веб-интерфейс, Excel-экспорт, ручную верификацию.

Система НЕ является многопользовательской: API без аутентификации, один
экземпляр на машине (контроль PID/портов в сценариях запуска).

## 2. Технологический стек (фактический)

| Слой | Технологии | Файлы |
|---|---|---|
| Backend | Python 3.11+, FastAPI, SQLAlchemy 2.x (ORM, DeclarativeBase), uvicorn, httpx, BeautifulSoup4, openpyxl, python-dotenv, python-multipart | `backend/app/`, `backend/requirements.txt` |
| Хранилище | SQLite (файл `concert_scout.db` в корне проекта; аддитивные миграции) | `backend/app/database.py`, `schema_migration.py` |
| Frontend | React 19 + TypeScript, Vite 8 (dev-сервер с proxy `/api`), единый файл `src/main.tsx` | `frontend/` |
| Исследовательские провайдеры | Внешние CLI: Codex (`codex exec`), OpenCode (`opencode run`, агент `explore`); авторизация — на стороне CLI, приложением не хранится | `codex_provider.py`, `opencode_provider.py` |
| Автоматизация Windows | PowerShell 5.1+ (`start.ps1`/`stop.ps1`), BAT-точки входа, WMI для изолированного запуска | `start.ps1`, `stop.ps1`, `*.bat` |
| Тесты | pytest (19 файлов, 53 проверки), изолированное окружение | `backend/tests/`, `conftest.py`, `pytest.ini` |

## 3. Компонентная архитектура backend

### 3.1. Ядро и инфраструктура

| Модуль | Роль |
|---|---|
| `main.py` | FastAPI-приложение: все REST-эндпоинты; при импорте выполняет `Base.metadata.create_all` + `schema_migration.upgrade()`; startup: `recover_interrupted()` → `start_scheduler()` → `dispatch_due()`; shutdown: `stop_scheduler()`; CORS из `config.CORS_ORIGINS` |
| `config.py` | Загрузка `.env` из корня проекта (независимо от cwd), приоритет переменных окружения процесса, валидация с понятными сообщениями (сырые значения не повторяются), относительный `DATABASE_URL` от корня |
| `database.py` | `engine`, `SessionLocal`, `Base`, `get_db` |
| `timeutil.py` | timezone-aware UTC: `utcnow()`, `as_utc()`, `to_iso_utc()` (SQLite хранит наивный UTC; API сериализует в прежнем формате) |
| `settings_service.py` | Настройки в таблице `app_settings`: режим провайдера, порядок/включение моделей, размер партии, параллельность, повторы, cooldown; значения по умолчанию из `config.py`; валидация `_coerce` |
| `schema_migration.py` | Аддитивные колонки существующих таблиц (forward-only) |
| `migrate_research.py` | Разовая легаси-миграция: резервная копия БД, карантин учреждений через `InstitutionCandidate.legacy_id` |

### 3.2. Слой реестра (`models.py`)

`Institution`, `Contact`, `Source`, `Instrument`, `SearchRun`. Видимость
реестра — через `verified_only()` в `main.py`: исключены карантинные записи
(`legacy_id`), дубли (`InstitutionDuplicate`), объединённые без карточки.

**Честное замечание (мёртвый код):** `POST /api/search` создаёт задания
очереди и делает `return`; код после `return` (легаси-путь `SearchRun`,
`search.discover`, `fetch_page`, `classify_instrument`) недостижим из API.
Модуль `search.py` (DuckDuckGo HTML fallback) сохранён в дереве, но в
фактическом конвейере не используется. Техдолг зафиксирован в
`REVIEW_CHECKLIST.md`.

### 3.3. Исследовательские слои (`research_models.py`, 22 таблицы)

Кандидаты (`InstitutionCandidate`, `CandidateDocument`,
`CandidateInstitution`, `InstitutionDuplicate`), источники
(`SourceDocument`, `SourceAssessment`, `SourceAttempt`), утверждения и
доказательства (`Claim`, `Evidence`, `ClaimEvidence`, `RawSearchResult`),
очередь (`ResearchJob`, `ResearchBacklog`, `CandidateJobLink`), провайдеры и
происхождение (`ProviderState`, `ProviderCall`, `ResultProvenance`), ручная
верификация (`ManualReviewTask`, `ManualReviewAction`, `ReviewAttachment`),
настройки (`AppSetting`). Полное описание — `DATA_MODEL.md`.

### 3.4. Единая персистентная очередь (`research_runner.py`, `backlog.py`, `job_states.py`)

- Состояния заданий: `QUEUED, RUNNING, WAITING_PROVIDER, WAITING_QUOTA,
  RETRY_SCHEDULED, PAUSED, PARTIALLY_COMPLETED, COMPLETED, FAILED, CANCELLED`
  + нормализация легаси-русских значений (`job_states.normalize`).
- Выполнение: `dispatch_due` (планировщик, интервал `SCHEDULER_INTERVAL`,
  лимит `MAX_PARALLEL_JOBS`, guard `_active` от повторного запуска в
  процессе) → `execute_job` (захват: статус ∈ DISPATCHABLE → RUNNING,
  инкремент `attempt_count`) → этапы → терминал/парковка/повтор.
- `MAX_RESEARCH_ITEMS` — размер партии обработки: `import_research`
  сохраняет ВСЕ обнаруженные учреждения; первая партия обрабатывается сразу,
  остаток — в `ResearchBacklog` (дедупликация `root_job_id+kind+dedupe_key`);
  продолжение — `_create_continuation` (один активный backlog-континуант на
  корень), `_drain_candidates`/`_drain_events`.
- Контрольные точки в `job.result`: `discovery_done`, `deferred`,
  `identified`, `events_done`, `discovery_call_id` — повторный запуск не
  повторяет завершённые этапы и не обрабатывает сохранённое заново.
- Парковка vs повторы: `_park` (квота/недоступность — WAITING_*, без FAILED),
  `_retry_or_fail` (технические ошибки — бюджет `technical_retries` ≤
  `max_attempts`; неисправимые `PERMANENT_ERRORS` — немедленный FAILED).
  Счётчики: `attempt_count`, `technical_retries`, `quota_waits`,
  `provider_switches` — независимы.
- Восстановление: `recover_interrupted` (RUNNING → QUEUED после перезапуска;
  WAITING_* переживают перезапуск как есть), `_backoff` (exponential,
  потолок `retry_max`, jitter), учёт `Retry-After` и cooldown провайдеров.
- Ручное управление: `cancel`/`pause`/`resume` (+ API-эндпоинты);
  отмена активного задания — `task.cancel()` → `CancelledError` → CANCELLED.

### 3.5. Маршрутизация и состояние провайдеров

- `provider_router.ResearchProvider._call`: выбор эндпоинтов из
  `settings_service` (`selected_endpoints`), проверка доступности через
  `provider_state.is_available` (строка модели + групповая строка `model='*'`),
  вызов CLI, классификация исходов:
  - `QuotaExceeded` → `record_failure('quota', cooldown=CODEX_QUOTA_COOLDOWN,
    group=shared)`;
  - `ProviderNotInstalled` → `'not_installed'`;
  - `ProviderUnavailable` → `failure_reason(...)` (`unavailable`,
    `invalid_output`, `timeout`);
  - `ValueError` (схема/JSON) → `'invalid_output'` (охлаждение эндпоинта);
  - прочие `Exception` (временная ошибка CLI/сети) → `failure_reason`
    (`error`/`timeout`) — охлаждение и переключение, бюджет задания не тратится.
- Если все эндпоинты недоступны — `AllProvidersUnavailable` с классификацией
  `quota`/`validation`/`provider` (в т.ч. наследование причины заблокированных
  эндпоинтов) и `retry_after` до ближайшего разрешённого момента.
- `provider_state`: персистентная доступность в SQLite — последняя ошибка,
  причина, время следующей попытки, cooldown, последовательные ошибки;
  групповые лимиты (`model='*'`) для общих окон (бесплатные модели OpenCode).
- `provider_status()` — сводка для UI: эндпоинты, исполнитель, задания по
  состояниям, причины переключений, manifest изоляции; `reported_limits=None`
  (остатки лимитов не выдумываются).
- `provider-stats`-агрегация в `main.py`: вызовы/успехи/неудачи/длительности
  из `ProviderCall` (включая `status='error'` для неудачных попыток),
  счётчики заданий, источники.

### 3.6. Провайдеры CLI

- `codex_provider.CodexAgentProvider`: `codex exec --skip-git-repo-check
  --sandbox read-only --ephemeral --ignore-user-config --ignore-rules
  --output-schema <schema> -o result.json`; JSON-схемы Pydantic
  (`ResearchResponse`, `EventResponse`, `ImageResponse`); промпты версии
  `research-v2`/`events-v2`/`image-v1`; обнаружение CLI: `CODEX_BIN`/
  `CODEX_CLI_PATH` → PATH → `%LOCALAPPDATA%\OpenAI\Codex\bin`.
- `opencode_provider.OpenCodeProvider`: `opencode run` встроенным агентом
  `explore`; проект `opencode.json` ужесточён (edit/shell/subagent/question/
  external_directory — deny; read — allow, кроме чувствительных паттернов);
  изолированный `XDG_CONFIG_HOME`; разбор ответа `extract_json`/
  `collect_text`; перебор моделей из `OPENCODE_MODELS`; маркеры общего
  бесплатного лимита (`is_shared_free_limit`).
- Оба провайдера не хранят учётные данные: авторизация — на стороне CLI
  владельца (`CODEX_BIN`/`OPENCODE_BIN` по умолчанию пусты).

### 3.7. Общая исследовательская память (`research_context.py`)

`build_research_context(session, job)` — ограниченный (пороги: 12 учреждений,
10 источников, 8 вопросов, 4000 символов) контекст, привязанный к
населённому пункту задания: ранее обнаруженные учреждения, недоступные
источники с причинами, открытые вопросы ручной проверки. `compose_prompt`
добавляет контекст к заданию в `_discover`. Контекст подаётся как зацепки,
не как доказательство. Агент не получает доступа к БД/секретам/файлам —
только подготовленные структурированные данные (ADR-006).

### 3.8. Валидация источников, утверждений и доказательств

- `source_verification.load_document`: проверка URL (`public_url`: схемы
  http/https, отсутствие userinfo, порты 80/443, DNS → только глобальные
  адреса — SSRF-защита), robots.txt, детект CAPTCHA/страниц авторизации,
  лимит 2 МБ, HTML-only.
- `identify_candidate`: карточка создаётся ТОЛЬКО при точном совпадении
  нормализованных названия (≥12 символов, в тексте и в заголовке), города,
  адреса и категориального маркера; неопределённые случаи — задача ручной
  проверки (`ManualReviewTask`), дубли — `InstitutionDuplicate` +
  `merge_service.merge_exact_duplicate` (обратимое скрытие, originals
  сохраняются).
- `claims_service.add_concert_evidence`: утверждение о концерте только при
  цитате, содержащейся в загруженном источнике, привязке к учреждению
  (subject_anchor ≥6 символов), географии и признаках состоявшегося концерта;
  ручные решения не перезаписываются, противоречия — отдельное утверждение
  «противоречивые сведения».
- `source_issues.record_failure`: недоступные источники сохраняются со
  статусами и задачей ручной проверки; `auto_close_tasks` — автоматическое
  закрытие утративших актуальность задач при альтернативном подтверждении
  (источник загружен / учреждение подтверждено), история в
  `ManualReviewAction`.
- `image_research.analyze_source_image`: изображение должно быть связано с
  ЗАГРУЖЕННЫМ источником; robots.txt; лимит 5 МБ; mime-белый список;
  результат — «визуальное предположение модели» (confidence 0) + задача
  ручной проверки; принадлежность/доступность инструмента не утверждаются.

### 3.9. Происхождение результатов (`provenance.py`)

Каждый вызов CLI → `ProviderCall` (провайдер, модель, версии промпта/схемы,
исходный ответ ≤1 МБ, результат валидации, статус `success`/`error`,
`error_reason`, `retry_after_seconds`). `ResultProvenance` связывает
сохранённые сущности (кандидат/утверждение/доказательство/визуальное
предположение) с вызовом (`for_entity` — выдача в API). Название модели не
используется как критерий достоверности.

### 3.10. REST API (фактические эндпоинты)

| Метод и путь | Назначение |
|---|---|
| GET `/api/health` | готовность |
| GET `/api/settings` | константы категорий/исключений/весов (`DEFAULT_SETTINGS`) |
| GET `/api/dashboard`, `/api/institutions`, `/api/institutions/{id}`, PATCH `/api/institutions/{id}` | реестр (только `verified_only`) |
| POST `/api/search` | запуск поисковой сессии → задания очереди |
| GET `/api/search-runs` | легаси-журнал сессий (пуст в новом конвейере) |
| GET `/api/export.xlsx` | Excel-экспорт реестра (защита формул `'`-префиксом) |
| GET/POST `/api/research-jobs`, POST `.../{id}/cancel|pause|resume` | очередь заданий |
| GET `/api/provider-status`, GET/PATCH `/api/provider-settings`, GET `/api/provider-stats` | провайдеры, настройки, статистика |
| GET `/api/candidates`, POST `/api/candidates/{id}/research` | кандидаты, повторная проверка |
| GET/PATCH `/api/manual-review`, POST `/api/manual-review/{id}/attachments`, GET `/api/manual-review/attachments/{id}` | ручная верификация, вложения |
| GET `/api/source-stats` | статистика источников |
| POST `/api/image-analysis` | анализ изображения (503 при недоступности провайдера) |

### 3.11. Интерфейс (frontend)

Единый `src/main.tsx`: карточки реестра с claims/контактами/источниками/
изображениями, панель «Провайдеры и очередь» (доступность эндпоинтов,
настройки с валидацией), «Задания» (счётчики, пауза/продолжение/отмена),
«Кандидаты», «Требует ручной проверки» (решения, критерии, вложения),
«Статистика», Excel-экспорт. Адрес API — относительный `/api` (Vite proxy,
`BACKEND_URL`) или `VITE_API_URL` при независимой сборке. Опрашивание 5 с.

### 3.12. Запуск и управление процессами (Windows)

`start.ps1`: путь от файла сценария; проверка Python 3.11+/Node 20+; venv и
зависимости по хешу файла (без переустановки без изменения); проверка БД;
запуск backend/frontend через **WMI `Win32_Process.Create`** с обёрткой
`cmd /S /c ""... >> log 2>&1""` (полная изоляция дескрипторов — launcher не
удерживается); ожидание фактической готовности (`/api/health`, корень
frontend); PID-файлы в `run/` с проверкой принадлежности (командная строка);
занятый чужой порт — ошибка без завершения чужого процесса; браузер;
`CONCERT_SCOUT_*_PORT` для тестовых окружений. `stop.ps1`: `taskkill /T /F`
только собственных PID; состояние очереди сохранено в SQLite (recover при
старте). Журналы `logs/` с ротацией 5 МБ. BAT-точки входа, ярлыки.

### 3.13. Изменения после независимой приёмки (10.12.2026)

- **Discovery без промпт-квоты**: промпты Codex/OpenCode не ограничивают
  количество возвращаемых результатов; партия ограничивает только обработку
  (очередь/backlog). Регрессия: `test_independent_acceptance.py`.
- **Claim-осведомлённое автозакрытие**: `manual_review_tasks.claim_subject`;
  подтверждение идентичности закрывает только задачи идентификации; загрузка
  источника — только задачи доступности; задачи о других утверждениях
  (инструмент, состояние концерта, контакты) остаются открытыми.
  Регрессии: `test_claim_aware_autoclose.py`.
- **Военная категория**: `category_supported` требует независимых признаков
  военной принадлежности для квалифицированных категорий.
- **Контакты**: `extract_contacts` в `identify_candidate` (телефон/email с
  `source_url`); страницы-филиалы → задача раздельной проверки контактов.
- **query_limit**: сохраняется в `research_jobs.query_limit`, включается в
  текст задания, проверяем через API/UI.
- **Текущий исполнитель**: `provider_status.current_executor` — только
  активный (незавершённый) вызов; завершённые — `last_completed_call`.

Повторная независимая приёмка (NO GO по fe127c4) и последующие исправления:

- **Управляемое продолжение discovery**: план направлений поиска в
  `result.search_plan` (населённый пункт × категория), чекпоинт на
  направление, жёсткий бюджет вызовов, критерии остановки;
  `discovery_volume_done` (объём) ≠ `sample_completeness` («не доказана»).
- **Жёсткие серверные лимиты** (ADR-018): вызовы провайдера на задание,
  загружаемые источники, направления поиска (query_limit), повторы;
  внутренние вызовы веб-поиска CLI не контролируются — ограничение
  задокументировано, рекомендация не выдаётся за гарантию.
- **Контакты-кандидаты** (ADR-020): regex-находка → `ContactCandidate`
  с происхождением и подсказкой принадлежности; в `Contact` — только
  после ручной проверки (`affiliation`, `confirmed_at`); экспорт и UI
  показывают принадлежность и степень подтверждения.
- **Автозакрытие задач**: закрытие только по предмету утверждения
  (claim_subject/вывод из вопроса); задачи без однозначного предмета,
  составные содержательные вопросы и задачи о других утверждениях
  остаются открытыми; совпадение учреждения/кандидата/документа и
  загрузка источника не являются основанием для закрытия.
- **Недоступность источников**: расследование ConnectError (см.
  SECURITY.md §«Сетевое окружение»): DNS и TLS-рукопожатие исправны,
  HTTP-запросы к отдельным хостам сбрасываются сетевым фильтром
  окружения; защитные механизмы не отключались; при недоступности
  источника материалы сохраняются для ручной проверки, исследование
  продолжается по альтернативным источникам.

## 4. Данные и миграции

SQLite, один файл; схема создаётся `create_all` при старте; аддитивные
колонки — `schema_migration._ADDITIVE` (включая `research_jobs.query_limit`
и `manual_review_tasks.claim_subject` после независимой приёмки); разовая
легаси-миграция — `migrate_research.migrate()` с резервной копией
`*.pre-research-*.bak`.
Проверено: новая БД (все таблицы) и копия живой БД (сохранность данных,
аддитивные колонки, идемпотентность).

## 5. Конфигурация

`.env` в корне проекта (или `CONCERT_SCOUT_ENV_FILE`); приоритет — переменные
окружения процесса; валидация при импорте с сообщениями без сырых значений;
настройки рантайма (режим, модели, партия, параллельность, повторы, cooldown)
— в `app_settings` (переживают перезапуск), дефолты — из `config.py`.
Полный перечень переменных — `.env.example`.

## 6. Тесты

21 файл, 67 проверок, изолированное окружение (одноразовый корень, явный
basetemp, полная схема до импорта приложения, рабочая БД недоступна).
Наборы: каталог/идентичность/утверждения/источники/ручная верификация/HTTP;
миграция; провайдеры (fallback, квота, классификация); очередь (восстановление,
бюджеты квоты, чекпоинты, отмена/пауза); конфиг; вложения; автозакрытие;
статистика; анализ изображений (503/422); репродукции шести дефектов
независимой приёмки; claim-осведомлённое автозакрытие, контакты, query_limit
и текущий исполнитель. Живые вызовы CLI в тестах исключены — только адаптеры.

## 7. Известные ограничения (честный перечень)

1. Живые интеграционные проверки с Codex/OpenCode не выполнены (лимиты);
   приёмка — в `LIVE_ACCEPTANCE_PLAN.md`.
2. Мёртвый код легаси-поиска (`search.py`, `SearchRun`, unreachable-участок
   `/api/search`) — не удалён (решение владельца), в конвейере не используется.
3. API без аутентификации и rate-limiting — рассчитан на локальный запуск.
4. Атомарность захвата заданий опирается на single-process dispatch (`_active`
   guard), сериализацию записи SQLite и проверка статуса; меппроцессная
   конкурентность не поддерживается (сценарии запуска не допускают второй
   экземпляр). см. `REVIEW_CHECKLIST.md` п.3.
5. Frontend — один файл `main.tsx` (плотный стиль); отдельной компонентызации нет.
6. `attempt_count` исторически использовался и для парковки; новая семантика —
   «фактические попытки»; легаси-строки БД сохранены без пересчёта.
7. Удалённый репозиторий публичный; рабочие данные/секреты в индексе отсутствуют
   (GIT_AUDIT), история приёмки содержит публичные наименования учреждений.
