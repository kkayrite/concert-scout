# Concert Scout

Локальная разрабатываемая система поиска некоммерческих площадок для детско-юношеских академических концертов. Полная приёмка MVP ещё не пройдена.

## Быстрый запуск в Windows

Нужен Python 3.11+ и Node.js 20+. В двух PowerShell-окнах:

```powershell
cd concert-scout\backend
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --reload
```

```powershell
cd concert-scout\frontend
npm install
npm run dev
```

Откройте `http://localhost:5173`.

## Что реализовано в MVP

Поиск использует установленный и авторизованный Codex CLI (`codex exec` с JSON Schema и read-only sandbox). Если Codex недоступен или исчерпал лимит плана, задание автоматически повторяется через OpenCode CLI на бесплатных моделях. Результаты поступают в кандидаты; только точное совпадение названия, города и адреса с загруженным источником может создать карточку. Неоднозначные результаты остаются на проверке. Экспорт, доказательства концертов и очередь проблемных источников проверены на реальных данных.

Один запуск принимает не более 10 учреждений (`MAX_RESEARCH_ITEMS`), а по каждому учреждению — не более 10 событий; лишнее отбрасывается до импорта.

## Провайдеры моделей

`RESEARCH_PROVIDER=auto` (по умолчанию) — сначала Codex CLI, при ошибке лимита (`usage limit`, `quota_exceeded`, `429`) или отсутствии CLI — OpenCode CLI. После такого отказа Codex отключается на `CODEX_QUOTA_COOLDOWN` секунд, чтобы очередь не тратила время на повторные неудачные вызовы. `RESEARCH_PROVIDER=codex` или `opencode` фиксирует один провайдер.

Fallback выполняется встроенным агентом OpenCode `explore`, ужесточённым проектным `opencode.json`: правка файлов, оболочка, субагенты и чтение секретов запрещены, а `webfetch`/`websearch` и чтение проекта доступны. Ответ обязан быть JSON по схеме. Модели задаются через `OPENCODE_MODEL`, `OPENCODE_FALLBACK_MODELS` и `OPENCODE_VISION_MODEL` (для фотографий). Текущее состояние видно в `GET /api/provider-status`.

```powershell
$env:RESEARCH_PROVIDER = "auto"
$env:OPENCODE_MODEL = "opencode/deepseek-v4.1-flash-free"
$env:OPENCODE_FALLBACK_MODELS = "opencode/nemotron-3.5-lightning-free,opencode/flint-v1.1-free"
$env:MAX_RESEARCH_ITEMS = "10"
```

## Ограничения

Codex использует доступную авторизацию и лимиты; его ответы и доступность источников могут меняться. У бесплатных моделей OpenCode тоже есть короткий лимит запросов: если он исчерпан у всех моделей из списка, задание завершится ошибкой провайдера до сброса лимита. Автоматическая идентификация консервативна и не охватывает все типы организаций и форматы адресов. Достоверный анализ изображений, полнота контактов, карта, CRM, настройки лимитов и полная приёмка ещё не готовы. См. `WORK_STATUS.md` и `ACCEPTANCE_REPORT.md`.

## Структура репозитория

В git хранится только источник и документация:

| Путь | Содержание |
|---|---|
| `backend/app/` | FastAPI, модели SQLAlchemy, провайдеры Codex/OpenCode, миграция `migrate_research.py` |
| `backend/migrations/` | SQL-схема (`001_initial.sql`); то же создаёт SQLAlchemy при старте |
| `backend/tests/` | Автотесты; каждая проверка использует свою временную БД через `tmp_path` |
| `frontend/` | React + Vite (`src/main.tsx`, `index.html`, `tsconfig.json`) |
| `scripts/` | `start-windows.ps1` — подсказки по запуску в Windows |
| `opencode.json` | Права агента `explore` для fallback-исследования: без правки файлов, оболочки и чтения секретов |
| `.env.example` | Шаблон конфигурации: имена переменных и значения по умолчанию, без секретов |
| `*.md` | README, ARCHITECTURE, ROADMAP, CHANGELOG, AUDIT, WORK_STATUS, ACCEPTANCE_REPORT, GIT_AUDIT |

## Локальные рабочие данные (в git не попадают)

`.gitignore` исключает всё локальное состояние. На рабочей машине остаются:

- `concert_scout.db` и служебные файлы SQLite (`-wal`, `-shm`, `-journal`);
- резервные копии `concert_scout.db.pre-research-*.bak` и архивы проекта (`*.tar`, `*.zip`, `*.patch`);
- `research-work/` — промежуточные результаты поисковых сессий, снимки страниц, тестовые БД и изображения;
- `backend/.venv/`, `backend/.deps/`, `frontend/node_modules/`, `frontend/dist/`, кеши `__pycache__`/`.pytest_cache`;
- выгрузки: `exports/`, `*.xlsx`, `*.csv`; вложения `uploads/`, `attachments/`, скриншоты ручной проверки `screenshots/`, данные `crm/`;
- логи, PID-файлы, локальные настройки (`*.local`, `*.user`), `HELP.md`.

Эти файлы нужны только владельцу и не восстанавливаются из клона — не удаляйте их ради «чистоты» дерева.

## Конфигурация и секреты

Приложение читает конфигурацию **из переменных окружения процесса**; файл `.env` автоматически не загружается (зависимости `python-dotenv` в `requirements.txt` нет). Поэтому `.env.example` — справочный шаблон, а не подключаемый конфиг:

```powershell
Copy-Item .env.example .env   # личная копия, в git не входит
$env:DATABASE_URL = (Get-Content .env | Select-String '^DATABASE_URL=').Line.Split('=',2)[1]
```

Правила:

- реальные ключи, токены и пароли в репозиторий не коммитятся ни при каких условиях;
- `.env`, `.env.*` исключены, кроме шаблонов `.env.example` и `.env.template`;
- каталоги авторизации агентов исключены целиком: `.codex/` (auth.json, сессии, история) и содержимое `.opencode/`, кроме `!.opencode/agents/**` — там лежат только описания прав, без ключей;
- `opencode.json` содержит только запреты прав, поэтому хранится в git; учётные данные OpenCode живут в профиле пользователя вне проекта.

## Codex и OpenCode без хранения учётных данных

Оба провайдера вызываются как внешние CLI, которые уже авторизованы на машине владельца (`codex exec`, `opencode run`). Проект не хранит ни токенов, ни пути к ним: `CODEX_BIN`/`OPENCODE_BIN` по умолчанию пусты, исполняемые файлы ищутся в `PATH` и в стандартных каталогах установки. Для развёртывания из чистого клона авторизация не обязательна: приложение стартует, API отвечает, а задание исследования завершится ошибкой провайдера (`ProviderNotInstalled`) — это ожидаемое поведение, а не поломка.

## Резервное копирование

Перед миграцией создаётся копия `concert_scout.db.pre-research-<дата>-<время>.bak`; сами `.bak` и архивы проекта в git не попадают. Восстановление: остановить backend, заменить `concert_scout.db` из нужной `.bak`, запустить снова. Для переноса между машинами копируйте файл БД отдельно и защищённо — он содержит собранные контакты площадок.

## Развёртывание из чистого клона

```powershell
git clone <адрес-репозитория> concert-scout
cd concert-scout\backend
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m pytest -q          # 14 проверок на чистой копии
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Во втором окне: `cd ..\frontend`, `npm ci`, `npm run dev`. Интерфейс — `http://localhost:5173`, БД `concert_scout.db` создаётся автоматически при первом старте (`Base.metadata.create_all`).

Адрес API зашит в `frontend/src/main.tsx` (`http://127.0.0.1:8000/api`) и согласован с CORS-белым списком backend (`5173`). При смене порта или хоста нужно править оба места; отдельного `vite.config.*` с proxy в проекте нет.
