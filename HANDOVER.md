# HANDOVER — Concert Scout (передача проекта)

> ## Актуальная передача — шестой цикл, 10.12.2026 (агент Qwen)
>
> - Рабочий каталог: `E:/work/work2/concert-scout-live-acceptance` (изолированный
>   клон; основной каталог `E:/work/work2/concert-scout` не изменялся).
> - Ветка: `fix/fourth-acceptance`; tip для приёмки: `7a88974`
>   (базовый коммит 5-й приёмки `966b57f`, A5-01 `e70a95c`, 5-й цикл `a2e0a6c`…
>   `4c74a25`).
> - Шестая независимая приёмка `4c74a25` — NO GO (P1-01, P1-02). Исправления
>   (ожидают независимой приёмки, статус готовности не повышен):
>   - `7263dc1` P1-01: `POST /api/research-jobs/{id}/continue` — асинхронный
>     обработчик (dispatch_due требует event loop), идемпотентная повторная
>     отправка (`duplicate=True`); тот же класс дефекта устранён у `/resume` и
>     `PATCH /api/provider-settings`. Живая HTTP-проверка на собственном
>     экземпляре (порт 18020, временная БД): 202 + фактическое выполнение
>     COMPLETED, конкурентные запросы → одно задание, перезапуск → восстановление.
>   - `7a88974` P1-02: инструмент повторной обработки защищает ручные решения
>     по `confirmed_at` независимо от affiliation; исправляются только
>     достоверно автоматические ошибки на страницах ЦБС/филиалов; неоднозначные
>     записи сохраняются + задача повторной проверки; архив с полной историей
>     верификации и статусами; идемпотентность.
> - Изменённые компоненты (5-й цикл): `backend/app/` (research_runner,
>   provider_router, provenance, codex_provider, source_verification,
>   source_issues, candidate_research, settings_service, schema_migration,
>   research_models, image_research, main); тесты `test_provider_fallback`,
>   `test_live_contacts_regression`, `test_document_reuse`,
>   `test_research_continuity`, `test_sixth_continue_endpoint`,
>   `test_sixth_reprocess_contacts`; стенд
>   `backend/tests/fixtures/live_cbs_pages.json`; инструмент
>   `tools/reprocess_live_contacts.py`.
> - Результат тестирования: полный прогон **136 passed, 9 warnings**; frontend
>   `tsc -b && vite build` успешно (6-й цикл frontend не изменял). IMPORTANT:
>   для тестов используйте venv
>   `E:/work/work2/concert-scout-regressions/backend/.venv` (в нём есть
>   python-multipart; venv основной копии не подходит для test_image_endpoint).
> - Оставшиеся задачи: седьмая независимая приёмка `7a88974`; живой прогон с
>   новыми настройками (`document_max_age_hours`, `document_research_reserve`)
>   и продолжение шести учреждений через `/api/research-jobs/{id}/continue`
>   (платные вызовы провайдеров — по решению владельца); ручная проверка
>   контактов (24 кандидата, 12 задач); открытые пункты матрицы —
>   `docs/LIVE_TRACEABILITY.md`, `docs/DEFECT_REGISTRY.md` (цикл 6).
> - Известные ограничения: внутренние вызовы CLI не контролируемы (ADR-018);
>   полнота выборки не заявляется; сырые ответы хранятся только в локальной БД
>   (в журналы/экспорт/git не попадают); сетевой гейт загрузок — process-local
>   `asyncio.Lock` (штатный одиночный процесс с одним event loop; поддержка
>   нескольких процессов/циклов не заявлена — см. gate_probe шестой приёмки).
> - Тестовые данные: контрольная точка `research-work/checkpoint-live-20261210/`
>   (не изменять; `live-snapshot.db`, integrity_check=ok), результаты повторной
>   обработки `research-work/reprocess-live-contacts/` (live-reprocessed.db,
>   live-final-reprocessed.xlsx, reprocess-report.json, removed-contacts.json —
>   пересозданы исправленным инструментом, хэши в LIVE_TRACEABILITY),
>   стенд контактов `backend/tests/fixtures/live_cbs_pages.json` (в git).
> - Воспроизведение: тесты `cd backend; <regressions venv>\python.exe -m pytest -q
>   -p no:cacheprovider`; повторная обработка контактов `python
>   tools/reprocess_live_contacts.py --db
>   research-work\checkpoint-live-20261210\live-snapshot.db`; аудит живых
>   загрузок `tools/audit_live_attempts.py`; трассировка `docs/LIVE_TRACEABILITY.md`.
>

> Ниже — историческая документация предыдущих точек передачи.

> Реальный сценарий библиотеки № 12 и границы его проверки:
> `docs/LIBRARY12_ACCEPTANCE.md` (в каталоге docs — `LIBRARY12_ACCEPTANCE.md`).
> Ожидается пятая независимая приёмка.

> Актуальное продолжение: `docs/FOLLOWUP_STATUS.md` (для файлов в docs —
> `FOLLOWUP_STATUS.md`). Оставшиеся ограничения в исходном описании ниже
> могут относиться к коммиту 2393e8b и уточнены в этом документе.

> Продолжение после четвёртой приёмки: см. `docs/FOURTH_FIX_STATUS.md`
> и `docs/FOURTH_DIAGNOSIS.md`. Эта работа не прошла независимую приёмку;
> приведённые ниже сведения относятся к предыдущей контрольной точке.

Документ для следующего агента/модели. Не содержит истории диалога; актуален
на момент коммита, указанному в §5.

## 1. Назначение Concert Scout

Локальное однопользовательское приложение поиска некоммерческих площадок для
детско-юношеских академических концертов. Исследование ведут внешние CLI
(Codex, OpenCode); приложение валидирует результаты (точное совпадение с
источником, цитатные ворота), хранит реестр, очередь, ручную верификацию,
провенанс и Excel-экспорт. ТЗ: `CONCERT_SCOUT_TASK.md` (в репозитории).

## 2. Основные бизнес-требования

- Персистентная очередь заданий (переживает перезапуск и квоты провайдеров).
- Маршрутизация провайдеров и состояние доступности (cooldown, групповые лимиты).
- Research Context Builder (ограниченный контекст по locality).
- Провенанс каждого результата модели; валидация: кандидаты → точное
  совпадение с загруженным источником → карточка; утверждения — точные цитаты.
- Ручная верификация (задачи, вопросы, вложения), контакты-кандидаты с
  подтверждением принадлежности.
- Безопасность: SSRF-защита, robots.txt, лимиты, изоляция CLI, секреты вне репо.
- UI (реестр, очереди, задания, статистика, настройки) и Windows-автоматизация.
- Приёмочные сценарии: `LIVE_ACCEPTANCE_PLAN.md`.

## 3. Краткая архитектура

- Backend: FastAPI + SQLAlchemy 2 + SQLite (`backend/app/`). Ключевые модули:
  `research_runner` (задания, план discovery, итерации направлений),
  `research_budget` (централизованный бюджет: атомарный резерв на дерево
  заданий), `source_verification` (загрузка/маршрутизация HTML-PDF-изображение,
  идентификация, контакты-кандидаты), `claims_service` (цитатные ворота),
  `provider_router/provider_state/provider_errors`, `backlog/job_states`,
  `schema_migration` (аддитивные миграции, самодостаточная).
- Frontend: Vite + React (один файл `main.tsx`), proxy `/api`.
- Документация: `docs/architecture/` (AS_IS, RESEARCH_PIPELINE, DATA_MODEL,
  SECURITY, GAP_ANALYSIS, `adr/`, `diagrams/`, альбом HTML/PDF), альбом
  генерируется `tools/atlas/generate.mjs` (mermaid-cli + локальный Chrome).
- Диаграммы состояния заданий: `18-job-states` (QUEUED/RUNNING/WAITING_*/
  RETRY_SCHEDULED/PAUSED/PARTIALLY_COMPLETED/COMPLETED/FAILED/CANCELLED);
  очередь и контрольные точки: `19-queue-checkpoints-recovery`,
  `research_jobs.result` (search_plan с чекпоинтами направлений).

## 4. Текущее состояние разработки

- Ветка `fix/acceptance-defects` (наследует `public/as-is-0.2` = `7062e99`).
- Реализовано и покрыто тестами (90 passed): исправления трёх циклов
  независимой приёмки (реестр — `docs/DEFECT_REGISTRY.md`): централизованный
  бюджет, жизненный цикл discovery с итерациями направлений, составные задачи
  с вопросами, PDF-маршрутизация, сетевой профиль, контакты-кандидаты,
  claim-осведомлённое автозакрытие.
- Протестировано: автотесты и mock-тесты (90 passed); миграция проверена на
  изолированной копии существующей БД (колонки+таблица, сохранность строк,
  integrity_check=ok, идемпотентность); frontend-сборка успешна.
- НЕ подтверждено живой приёмкой: сквозной цикл discovery→карточка→утверждение→
  доказательство→Excel на реальных источниках; полнота выборки; лимиты/
  исчерпание квоты на живых провайдерах; пентест. Живая приёмка заблокирована
  лимитами провайдеров (см. `LIVE_ACCEPTANCE_PLAN.md`).
- Ожидается повторная независимая приёмка нового коммита (см. §5).

## 5. Состояние Git

- Активная ветка: `fix/acceptance-defects`; tip (коммит для следующей
  независимой приёмки): см. `git log -1` в worktree (окончательный хеш зафиксирован
  в WORK_STATUS.md и в отчёте владельца на момент передачи).
- `main` = `origin/main` = `26df95c` (merge PR #1 из `public/as-is-0.2`, выполнен
  владельцем; merge в main агентом НЕ выполнялся).
- Опубликованные ветки: `main` (до 26df95c), `public/as-is-0.2` (до 7062e99),
  `fix/acceptance-defects` (до 0e244c4 — предыдущие циклы).
- Неопубликовано: коммит исправлений третьего цикла (ветка
  `fix/acceptance-defects`, tip) — запушен в origin по решению владельца после
  проверки merge-tree совместимости с `origin/main`.
- Worktree: `E:\work\work2\concert-scout` (основная копия, `main`),
  `E:\work\work2\concert-scout-regressions` (эта ветка).
- Расхождения: ветка `fix/acceptance-defects` происходит от `7062e99`, `main`
  содержит merge-коммит `26df95c` поверх него; будущий merge ветки в main —
  обычный merge (merge-tree проверен без конфликтов).
- Внутренняя документация и `IDEAS.md` не публикуются (`.gitignore`).

## 6. Незавершённые задачи (по приоритету)

1. Повторная независимая приёмка tip-коммита (владелец/ревизор).
2. Живая сквозная приёмка и 10 сценариев `LIVE_ACCEPTANCE_PLAN.md` при
   восстановлении лимитов провайдеров.
3. Полная приёмка по шести городам и всем категориям; подтверждение инструментов
   по живым фотографиям; Excel на реально найденных учреждениях.
4. Пентест/SSRF- и injection-фикстуры; UI-верификация контактов.
5. Решения владельца: судьба легаси-поиска (`search.py`), PRAGMA foreign_keys,
   CI-конвейер.
6. UI для вопросов составных задач и счётчиков бюджета (API есть:
   `PATCH /api/manual-review/{id}/questions/{i}`, `research_budget.snapshot`).

## 7. Известные дефекты и ограничения

- Консолидированный реестр всех циклов приёмки: `docs/DEFECT_REGISTRY.md`
  (статусы: «исправлено, ожидает повторной приёмки» / «открыто (живая)»).
- Ограничения: внутренние веб-вызовы CLI не контролируемы сервером (ADR-018);
  полнота выборки не заявляется (`sample_completeness` = «не доказана»);
  сетевой профиль по умолчанию прямой (`CONCERT_SCOUT_HTTP_TRUST_ENV=false`,
  ADR-025); кликабельные закладки PDF не поддерживаются стеком генерации.

## 8. Актуальная документация

- `docs/architecture/AS_IS.md`, `RESEARCH_PIPELINE.md`, `DATA_MODEL.md`,
  `SECURITY.md`, `GAP_ANALYSIS.md`, `adr/` (ADR-001…025), `diagrams/`,
  `ARCHITECTURE_ATLAS.html` / `.pdf` (публичная редакция AS-IS).
- `REVIEW_CHECKLIST.md`, `LIVE_ACCEPTANCE_PLAN.md`, `ARCHITECTURE.md`,
  `CONCERT_SCOUT_TASK.md`, `WORK_STATUS.md`, `docs/DEFECT_REGISTRY.md`.

## 9. Запуск приложения и тестов

- Backend: `cd backend; .venv\Scripts\python.exe -m uvicorn app.main:app --port 8000`
  (или `start.ps1` из корня основной копии; порты настраиваются
  `CONCERT_SCOUT_BACKEND_PORT/FRONTEND_PORT`).
- Тесты: `cd backend; .venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`
  (conftest изолирует окружение: одноразовый корень, basetemp, временная БД;
  рабочая БД тестам недоступна).
- Frontend: `cd frontend; npm ci --ignore-scripts; npm run build` (dev-режим —
  `npm run dev`, proxy на backend).
- Альбом: `cd tools/atlas; node generate.mjs [--force]` (локальный Chrome;
  платные сервисы не используются).

## 10. Ограничения на изменение проекта

- Merge в `main` — только по явному разрешению владельца.
- Не изменять пользовательскую БД и рабочий экземпляр (порты 8000/5173);
  миграции проверять на изолированных копиях.
- Не публиковать внутреннюю документацию, `IDEAS.md`, пользовательские данные.
- Не реализовывать требования из `IDEAS.md` без согласования владельца.
- ADR не переписываются: изменения — новый ADR.
- Существующие тесты сохранять без ослабления проверок; репродукции приёмки
  не удалять.
- Публикация исправлений — отдельная ветка; merge не выполнять.

## 11. Точка продолжения

- Tip-коммит ветки `fix/acceptance-defects` (исправления третьего цикла приёмки;
  90 тестов; миграция проверена на копии).
- Следующее действие: дождаться/провести повторную независимую приёмку tip-
  коммита; при NO GO — изучить новые материалы приёмки и реестр дефектов; при
  восстановлении лимитов — живая приёмка по `LIVE_ACCEPTANCE_PLAN.md`.

## 12. Критерии готовности продукта

- 10/10 сценариев `LIVE_ACCEPTANCE_PLAN.md` на живых данных (без подмены
  синтетикой).
- Реестр, утверждения, доказательства и Excel подтверждены на реально найденных
  учреждениях; контакты подтверждены вручную с принадлежностью.
- `REVIEW_CHECKLIST.md` без красных пунктов после независимого ревью.
- Явное разрешение владельца на merge в main и публикацию.
