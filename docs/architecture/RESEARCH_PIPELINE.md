# RESEARCH_PIPELINE — исследовательский конвейер

Описание фактического конвейера (`research_runner.py` и связанные модули,
коммит `473c563`). Все утверждения проверяемы по коду и тестам.

## 1. Обзор стадий

```mermaid
flowchart TD
    A["POST /api/search или /api/research-jobs<br/>(main.py): ResearchJob(QUEUED, kind=discovery)"] --> B["dispatch_due: планировщик/триггер<br/>guard _active, лимит MAX_PARALLEL_JOBS,<br/>next_attempt_at <= now"]
    B --> C["execute_job: захват (status ∈ DISPATCHABLE → RUNNING,<br/>attempt_count += 1)"]
    C --> D{"kind=discovery и<br/>не discovery_done?"}
    D -- да --> E["_discover: Research Context Builder →<br/>промпт → provider.research (роутер: fallback по эндпоинтам)"]
    D -- нет (продолжение/повтор) --> F["_drain_candidates: выборка из ResearchBacklog<br/>порциями ≤ batch − used"]
    E --> G["import_research: ВСЕ результаты → InstitutionCandidate;<br/>партия ≤ MAX_RESEARCH_ITEMS → immediate,<br/>остаток → backlog (kind=candidate, дедупликация)"]
    G --> H["_process_candidate (immediate): load_document (SSRF/robots/CAPTCHA),<br/>save_document, identify_candidate (точное совпадение)"]
    H --> I["_research_events: по каждому identified-учреждению<br/>provider.research_events; immediate + overflow → backlog (kind=event)"]
    I --> J["_process_event: загрузка публикации, точная цитата →<br/>add_concert_evidence (Claim + Evidence + ClaimEvidence)"]
    J --> K{"needs_more?<br/>(pending backlog / unfinished events)"}
    K -- да --> L["_create_continuation: один backlog-континуант<br/>на корень; PARTIALLY_COMPLETED"]
    K -- нет --> M["COMPLETED (или PARTIALLY_COMPLETED при failures)"]
    L --> N["Планировщик: континуант drain'ит остаток;<br/>итерация E–K до опустошения очереди"]
```

Каждая стадия фиксируется в `research_jobs.result` (контрольные точки):
`discovery_done`, `deferred`, `identified`, `events_done`, `discovery_call_id`,
`events_call_id`. Повторный запуск не повторяет завершённые этапы и не
обрабатывает сохранённое заново (тест `test_quota_budget.py`, проверка
`test_checkpoint_continuation_skips_discovery_and_no_duplicates`).

Стадия discovery управляемая (ADR-019): план направлений поиска
(`result.search_plan`: населённый пункт × категория) выполняется по
очереди, чекпоинт на каждое направление; промпт направления включает
ранее обнаруженные учреждения (не повторять); жёсткие серверные лимиты
(ADR-018): вызовы провайдера на дерево заданий
(`max_provider_calls_per_job`), загружаемые источники
(`max_documents_per_job`), направления поиска (`query_limit` обрезает
план), повторы (`technical_retries`); критерии остановки: план выполнен
или бюджет исчерпан или провайдер недоступен. `discovery_volume_done`
(выполнен выделенный объём) отличается от доказанной полноты:
`sample_completeness` всегда «не доказана». Промпт-квоты нет; партия
(`MAX_RESEARCH_ITEMS`) ограничивает только обработку.

После подтверждения идентичности из подтверждённого источника
контакты извлекаются как кандидаты (`ContactCandidate`: происхождение
`source_url`, подсказка принадлежности; ADR-020); в подтверждённый
`Contact` контакт попадает только после ручной проверки
(`PATCH /api/contacts/candidates/{id}`); для страниц-филиалов и
контактов головной организации создаётся задача раздельной проверки
(`claim_subject='контакты'`). Экспорт и UI показывают принадлежность и
степень подтверждения; неподтверждённые кандидаты не публикуются.
Автозакрытие ручных проверок claim-осведомлённое: закрытие только по
предмету утверждения; задачи без однозначного предмета и составные
содержательные вопросы остаются открытыми (ADR-015, ADR-020).

Третья приёмка (ADR-021/022/023/024/025):

- **Централизованный бюджет** (`app/research_budget.py`, таблица
  `research_budget`): атомарная проверка и резервирование перед каждой
  контролируемой операцией (вызовы провайдера, загрузка документов и
  вложенных источников, вызовы мероприятий, анализ изображений, повторные
  вызовы); семантика учёта успешных/неуспешных/отменённых/прерванных
  операций задокументирована в модуле; счётчики в БД переживают
  перезапуск; конкурентный резерв последнего слота выигрывает один
  исполнитель. Внутренние вызовы веб-поиска CLI негарантируемы.
- **Жизненный цикл discovery**: независимое состояние направлений и
  чекпоинты; итерации внутри направления с альтернативными формулировками
  и ранее обнаруженными результатами; критерии остановки (итерации,
  stale-порядок, бюджет, отмена, недоступность провайдера);
  `discovery_done` только при закрытии всех направлений; resume через
  фактический `execute_job`; `discovery_volume_done` ≠ полнота выборки
  (`sample_completeness` всегда «не доказана»).
- **Составные задачи**: `questions` — обязательные вопросы; автозакрытие
  только при resolved всех вопросов; частичное разрешение оставляет
  задачу открытой; ручное разрешение вопроса — API-эндпоинт; история —
  `ManualReviewAction`.
- **PDF-источники**: маршрутизация по фактическому типу (HTML/PDF/
  изображение); текстовый слой PDF с маркерами `[стр. N]` и `page_count`;
  PDF без текстового слоя — ручная проверка/визуальный анализ, не
  доказательство.
- **Сетевой профиль**: явные настройки (`CONCERT_SCOUT_HTTP_TRUST_ENV`,
  `CONCERT_SCOUT_FETCH_PROXY`, `CONCERT_SCOUT_FETCH_TIMEOUT`); защиты
  (TLS/robots/SSRF) не отключаются (ADR-025, SECURITY §10).

## 2. Машина состояний задания

```mermaid
stateDiagram-v2
    [*] --> QUEUED: создание задания (API)
    QUEUED --> RUNNING: захват dispatch_due/execute_job
    RUNNING --> COMPLETED: все этапы завершены, без failures
    RUNNING --> PARTIALLY_COMPLETED: failures или остаток в очереди (континуант создан)
    RUNNING --> WAITING_QUOTA: AllProvidersUnavailable(reason=quota) → _park
    RUNNING --> WAITING_PROVIDER: AllProvidersUnavailable(reason=provider/validation) → _park
    RUNNING --> RETRY_SCHEDULED: временная ошибка → _retry_or_fail (technical_retries ≤ max_attempts)
    RUNNING --> FAILED: technical_retries > max_attempts ИЛИ PERMANENT_ERRORS
    RUNNING --> CANCELLED: task.cancel() (ручная отмена)
    WAITING_QUOTA --> QUEUED: next_attempt_at ≤ now, dispatch_due
    WAITING_PROVIDER --> QUEUED: next_attempt_at ≤ now, dispatch_due
    WAITING_QUOTA --> CANCELLED: ручная отмена
    WAITING_PROVIDER --> CANCELLED: ручная отмена
    RETRY_SCHEDULED --> RUNNING: next_attempt_at ≤ now
    QUEUED --> PAUSED: ручная пауза
    WAITING_QUOTA --> PAUSED: ручная пауза
    PAUSED --> QUEUED: ручное возобновление (resume)
    COMPLETED --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
    note right of WAITING_QUOTA
        Ожидание квоты НЕ расходует бюджет
        технических повторов и не ведёт к FAILED
        из-за длительности или числа циклов
    end note
```

Легаси-состояния (русские значения прежних версий) нормализуются
`job_states.normalize`; `recover_interrupted` при старте возвращает
RUNNING → QUEUED («Возобновлено после перезапуска»), WAITING_* сохраняются.

## 3. Sequence: исследование с fallback провайдера и парковкой квоты

```mermaid
sequenceDiagram
    participant S as Планировщик (dispatch_due)
    participant R as execute_job
    participant Ctx as research_context
    participant P as ResearchProvider (роутер)
    participant PS as provider_state (SQLite)
    participant CLI as Codex/OpenCode CLI
    participant DB as research_jobs/backlog

    S->>R: захват задания (RUNNING, attempt_count+=1)
    R->>Ctx: build_research_context(job)
    Ctx-->>R: ограниченный контекст (locality-связанный)
    R->>P: research(prompt + контекст)
    P->>PS: is_available(codex/default)?
    alt Codex доступен
        P->>CLI: codex exec --sandbox read-only --output-schema
        CLI-->>P: QuotaExceeded (лимит)
        P->>PS: record_failure('quota', cooldown)
    end
    P->>PS: is_available(opencode/*)?
    alt OpenCode доступен
        P->>CLI: opencode run (агент explore)
        CLI-->>P: JSON по схеме
        P->>PS: record_success
        P-->>R: ResearchResponse
    else все эндпоинты недоступны
        P-->>R: AllProvidersUnavailable(reason, retry_after)
        R->>PS: (неудачные попытки → ProviderCall status='error')
        R->>DB: _park → WAITING_QUOTA/WAITING_PROVIDER,<br/>quota_waits+=1 или ожидание,<br/>next_attempt_at = now + backoff/Retry-After
        Note over R,DB: задание переживёт перезапуск;<br/>планировщик возобновит в разрешённый момент
    end
    R->>DB: import_research: кандидаты (все), immediate + backlog
    R->>DB: _process_candidate: load_document → identify_candidate
    opt обнаружен остаток
        R->>DB: _create_continuation → PARTIALLY_COMPLETED
    end
```

## 4. Бюджеты, счётчики и backoff

| Механизм | Поведение | Код |
|---|---|---|
| Фактические попытки | `attempt_count += 1` при каждом захвате (RUNNING) | `execute_job` |
| Технические повторы | `technical_retries += 1` → RETRY_SCHEDULED; `> max_attempts` → FAILED | `_retry_or_fail` |
| Ожидание квоты | `quota_waits += 1` → WAITING_QUOTA; backoff `retry_base·2^min(k−1,16)` ≤ `retry_max`, `max(delay, Retry-After)`; без FAILED | `_park` |
| Недоступность провайдера | WAITING_PROVIDER; `delay = max(Retry-After, retry_base)`; без FAILED | `_park` |
| Неисправимые ошибки | `TypeError/AttributeError/NameError/...` → немедленный FAILED | `PERMANENT_ERRORS` |
| Переключения | `provider_switches += 1` при смене фактического провайдера | `_note_provider` |
| Backoff технических повторов | `min(base·2^(n−1), cap)·(1±jitter)`, ≥1s | `_backoff` |

## 5. Дедупликация и защита от повторной обработки

- Кандидаты: `_find_match` (нормализованные название+город+адрес) — повторный
  импорт не создаёт дублей (`test_import_remains_unverified_and_deduplicates`).
- Backlog: уникальность `(root_job_id, kind, dedupe_key)`; `dedupe_key`
  кандидатов `candidate:{id}`, событий `event:{url}:{anchor}`.
- События: `events_done` в контрольных точках — учреждение обрабатывается один раз.
- Обработка кандидатов: `processing_status` ('ожидает обработки' → 'в очереди'
  → 'обработано') — повторный импорт пропускает обработанное.
- Идентификация: только точное совпадение; неопределённость → задача ручной
  проверки; дубли реестра → обратимое слияние (`merge_service`).

## 6. Происхождение (провенанс) каждого результата

```mermaid
flowchart LR
    CALL["provider.research / research_events / analyze_image"] --> PC["ProviderCall:<br/>provider, model, prompt/schema_version,<br/>raw_response, validated, status<br/>(success И error-попытки)"]
    PC --> RP["ResultProvenance:<br/>call_id + entity_type + entity_id"]
    RP --> ENT["InstitutionCandidate / Claim / Evidence /<br/>visual_evidence (image_evidence)"]
    ENT --> API["GET /api/... → поле provenance<br/>(for_entity)"]
```

Название модели не является критерием достоверности: валидация — цитаты,
точные совпадения, ручная верификация (ТЗ §4).

## 7. Взаимодействие с ручной верификацией

- Отказ источника → `source_issues.record_failure`: статусы
  (`source_assessments`, `source_attempts`), `ManualReviewTask('ожидает')`.
- Успешная загрузка/идентификация → `auto_close_tasks`: утратившие актуальность
  задачи закрываются (история в `ManualReviewAction`), ручные решения не
  переписываются.
- Решение ручной проверки → Claim/Evidence с `method='ручная проверка'`,
  `manually_confirmed=true`; противоречия помечаются отдельным claim.

## 8. Тестовое покрытие конвейера

| Аспект | Тесты |
|---|---|
| Партия/переполнение/дедупликация (учреждения) | `test_research_service.py` (3) |
| Переполнение мероприятий | `test_research_service.py::test_event_overflow_goes_to_backlog` |
| Бюджеты квоты/повторов, контрольные точки, отмена/пауза | `test_quota_budget.py` (13) |
| Восстановление после перезапуска | `test_recovery.py`, `test_queue.py` |
| Fallback/классификация провайдеров | `test_provider_fallback.py` (5), `test_quota_budget.py` |
| Валидация источников/утверждений | `test_claims.py`, `test_source_issues.py`, `test_identity.py` |
| Ручная верификация/вложения/автозакрытие | `test_manual_review.py`, `test_manual_attachments.py`, `test_auto_close.py` |
| Статистика/происхождение | `test_provider_stats.py` |

## 9. Переиспользование документов, резерв и чередование этапов (обновление после живой приёмки 10.12.2026)

Изменения в фактическом поведении конвейера (дефекты LIVE-03…LIVE-05,
`docs/DEFECT_REGISTRY.md` цикл 5):

- **Переиспользование документов.** Перед любой сетевой загрузкой (кандидаты,
  вложенные ссылки каталога, источники мероприятий, ручной маршрут) проверяется
  наличие ранее успешно загруженного актуального документа того же
  `canonical_url` (`document_max_age_hours`, по умолчанию 168 ч). Переиспользование
  не выполняется сетью и не расходует бюджет `document_load`; связь с учреждением
  (`CandidateDocument`) создаётся отдельно — идентичность документа не смешивается
  с принадлежностью. Повторная загрузка допускается при отсутствии документа,
  истечении срока актуальности, предыдущей неуспешной загрузке или явном
  запросе оператора; причина фиксируется в истории попыток (`SourceAttempt`
  со статусом `переиспользован` или сообщением о причине перезагрузки).
  История версий — отдельные строки `SourceDocument` при изменении checksum;
  повторное подтверждение того же содержимого обновляет `fetched_at`, а не
  создаёт дублик.
- **Сетевой гейт.** Все загрузки документов в процессе сериализуются одним
  `asyncio.Lock`: конкурентные обращения к одному URL не вызывают параллельных
  дублей — вторая задача ждёт и переиспользует сохранённый результат.
- **Резерв содержательного этапа.** Настройка `document_research_reserve`
  (по умолчанию 8, не более половины лимита) удерживает часть общего бюджета
  загрузок от discovery/идентификации, пока есть незавершённая содержательная
  работа (мероприятия уже обнаруженных учреждений). Чередование:
  Discovery → Identification → Research → Claims & Evidence → следующая
  порция Discovery (в continuations). Атомарный контроль бюджета
  (`research_budget.reserve`) не изменён; общий лимит не увеличивался.
- **Преемственность заданий.** Состояние дерева (`identified`, `events_done`)
  принадлежит корневому заданию: дочерние continuation-задания читают результаты
  корня, а не собственный пустой контекст; отметки выполняемых направлений
  пишутся в корень, поэтому перезапуск и последующие продолжения не повторяют
  выполненные этапы и не создают дубликаты. Штатный путь продолжения накопленных
  результатов: `POST /api/research-jobs/{id}/continue` — новое задание с новым
  бюджетом, связка через `result.continues_root` и ссылки на уже найденные
  учреждения; повторный discovery не выполняется, исходный бюджет не сбрасывается.
- **Этап мероприятий** в `execute_job` получает собственную партию (`batch_size`)
  и ограничивается бюджетами `event_call`/`document_load`, а не остатком
  batch после discovery-шагов (ранее при исчерпании batch мероприятия не
  начинались никогда).

Регрессии: `tests/test_document_reuse.py`, `tests/test_research_continuity.py`,
`tests/test_live_contacts_regression.py`; диагностика живого запуска —
`docs/LIVE_BUDGET_DIAGNOSIS.md`, `tools/audit_live_attempts.py`.
## 10. Инварианты исследовательского цикла и контракт `/continue` (цикл 8)

### 10.1 Инварианты цикла

1. Бюджет заданий атомарен и принадлежит корню дерева (`ResearchBudget`);
   исторические счётчики не сбрасываются ни продолжением, ни новым циклом.
2. Накопленные результаты (документы, Claims, Evidence, контрольные точки
   `identified`/`events_done`/`search_plan`) переживают перезапуск и
   продолжения; новое продолжение наследует состояние корня, а не копирует
   данные.
3. Один исследовательский цикл = одно задание с одним бюджетным корнем;
   внутреннее продолжение (остаток в очереди) продолжает ЦИКЛ, задание
   `continues_root` с новым бюджетом открывает НОВЫЙ связанный цикл.
4. Повторная отправка операции не создаёт оплачиваемую работу: идентификатор
   операции (заголовок `Idempotency-Key`, таблица `research_operation_keys`,
   уникальность БД) связан с заданием транзакционно до HTTP-ответа; один ключ
   — одно задание, одно задание — несколько ключей; привязки переживают
   завершение задания и перезапуск приложения.

### 10.2 Таблица допустимых переходов `POST /api/research-jobs/{id}/continue`

| Состояние предыдущего продолжения | Очередь/ресурсы | Повтор принятого ключа | Новый ключ / без ключа |
|---|---|---|---|
| QUEUED / RUNNING / WAITING_PROVIDER / WAITING_QUOTA / RETRY_SCHEDULED / PAUSED | — | то же задание (`idempotency_key`) | то же задание (`active_continuation`), ключ привязывается |
| PARTIALLY_COMPLETED / COMPLETED / FAILED / CANCELLED | есть pending-задачи И ресурсы цикла не исчерпаны | то же задание (`idempotency_key`) | внутреннее продолжение старого цикла (`internal_continuation`) |
| PARTIALLY_COMPLETED / COMPLETED / FAILED / CANCELLED | pending нет ИЛИ ресурсы исчерпаны | то же задание (`idempotency_key`) | НОВОЕ задание-цикл с новым бюджетом (`created`) |

Правила: решение НЕ принимается по одному названию статуса (PARTIALLY_COMPLETED
оценивается по фактической очереди и бюджету); возобновление PAUSED — только
`/resume` (новый цикл поверх активного задания не создаётся); активное
внутреннее продолжение дерева возвращается как есть; старый бюджет, документы,
утверждения и доказательства при новом цикле сохраняются.

### 10.3 Представление контактов (E8-03)

Подтверждённость ДАННЫХ контакта (`confirmed_at`) и принадлежность
учреждению (`affiliation`) — независимые свойства:

- ручной общий контакт ЦБС с нерешённой принадлежностью обозначается как
  «головная организация» (основание документируется в архиве инструмента);
  ручное решение о подтверждённости данных и вручную выбранная принадлежность
  не изменяются;
- Excel и карточка всегда показывают явный маркер принадлежности:
  «[головная организация]» / «[филиал]» / «[принадлежность не подтверждена]»;
  контакт без подтверждённой принадлежности не выглядит подтверждённым
  контактом конкретного филиала;
- frontend рендерит обе оси отдельно: принадлежность — всегда, подтверждение
  данных — отдельной меткой.

Регрессии: `tests/test_eighth_acceptance.py`, `tests/test_eighth_contacts.py`,
`tests/test_sixth_continue_endpoint.py` (матрица состояний).
