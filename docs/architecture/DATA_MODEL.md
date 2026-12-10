# DATA_MODEL — ER-диаграмма и описание сущностей

Фактическая схема SQLite — **27 таблиц** (5 реестровых в `models.py` +
22 исследовательских в `research_models.py`), созданная
`Base.metadata.create_all` при старте; аддитивные колонки —
`schema_migration.py`. Все метки времени — наивный UTC в SQLite
(timezone-aware на уровне приложения, `timeutil.py`).
Диаграммы разделены по контурам для читаемости; связи соответствуют
фактическим ForeignKey в `models.py` и `research_models.py`.

Обозначения: `PK` — первичный ключ, `FK` — внешний ключ.

## 1. Контур реестра (проверенные площадки)

```mermaid
erDiagram
    institutions ||--o{ contacts : "имеет"
    institutions ||--o{ sources : "имеет"
    institutions ||--o{ instruments : "имеет"
    search_runs ||--o{ raw_search_results : "журнал легаси-поиска (не используется конвейером)"

    institutions {
        int id PK
        string name "название, индекс"
        string legal_name
        string category "индекс"
        int category_priority
        string locality "индекс"
        string address
        float latitude
        float longitude
        string website
        text description
        float distance_km
        datetime discovered_at
        datetime checked_at
        string freshness_status
        string research_status
        string crm_status
        int score "подтверждённый рейтинг (claims)"
        int completeness
        text user_notes
    }
    contacts {
        int id PK
        int institution_id FK
        string full_name
        string role
        string phone
        string email
        string source_url
        datetime checked_at
        bool is_primary
        string affiliation "принадлежность: головная организация/филиал/не установлено"
        datetime confirmed_at "nullable; заполняется ручной проверкой кандидата"
    }
    sources {
        int id PK
        int institution_id FK
        string url
        string source_type
        string title
        datetime published_at
        datetime fetched_at
        text extracted_text
        string availability
    }
    instruments {
        int id PK
        int institution_id FK
        string kind
        string maker
        string model
        string condition
        string owned_by_institution
        string available_for_performance
        float confidence
        string evidence_url
        datetime confirmed_at
    }
    search_runs {
        int id PK
        json parameters
        datetime started_at
        datetime finished_at
        string status
        int found_count
        int updated_count
        int processed_sources
        int errors
        text log
    }
```

Примечания:
- Карточка видима в API только через `verified_only()`: исключены карантин
  (`InstitutionCandidate.legacy_id`), дубли (`InstitutionDuplicate`),
  объединённые без карточки.
- `contacts`/`sources`/`instruments` — каскадное удаление вместе с
  учреждением (relationship cascade).
- `search_runs` — легаси-журнал; в текущем конвейере не заполняется
  (unreachable-код `POST /api/search`, см. AS-IS §3.2).

## 2. Контур исследования: кандидаты, источники, утверждения, доказательства

```mermaid
erDiagram
    institution_candidates ||--o{ candidate_documents : "источники-кандидата"
    source_documents ||--o{ candidate_documents : ""
    institution_candidates ||--o{ candidate_institutions : "идентификация"
    institutions ||--o{ candidate_institutions : ""
    institutions ||--o{ institution_duplicates : "canonical"
    institutions ||--o{ institution_duplicates : "duplicate (скрыт, обратимо)"
    institutions ||--o{ claims : "утверждения"
    source_documents ||--o{ evidence : "доказательства"
    claims ||--o{ claim_evidence : ""
    evidence ||--o{ claim_evidence : ""
    institution_candidates ||--o{ manual_review_tasks : "задачи проверки"

    institution_candidates {
        int id PK
        text name
        json alternative_names
        text category
        text address
        text locality
        text website
        float confidence
        json possible_duplicates
        string status "требует ручной проверки / подтверждён / ..."
        text rejection_reason
        string processing_status "ожидает обработки / в очереди / обработано"
        datetime processed_at
        int source_job_id
        datetime discovered_at
        datetime researched_at
        int legacy_id "уникальный: карантин легаси"
        json legacy_payload
    }
    source_documents {
        int id PK
        text url
        text canonical_url
        text title
        string source_type
        datetime published_at
        datetime fetched_at
        text text
        json image_urls
        string checksum "sha256 контента"
        string load_status "загружен / не загружен"
        string analysis_status
        string reliability
        string content_type "фактический тип содержимого: text/html / application/pdf"
        int page_count "nullable; число страниц PDF"
    }
    document_search_links {
        int document_id PKFK
        int result_id PKFK
    }
    raw_search_results {
        int id PK
        int run_id FK
        string provider
        text query
        int position
        text title
        text url
        text snippet
        json provider_response
        datetime fetched_at
        string status
    }
    candidate_documents {
        int candidate_id PKFK
        int document_id PKFK
    }
    candidate_institutions {
        int candidate_id PKFK
        int institution_id PKFK
    }
    institution_duplicates {
        int id PK
        int duplicate_id FK
        int canonical_id FK
        text reason
        datetime created_at
    }
    claims {
        int id PK
        int institution_id FK
        string kind "concert_history и др."
        json value
        string status "подтверждено/опровергнуто/противоречивые сведения/..."
        float confidence
        datetime valid_at
        datetime checked_at
        string method "цитата / ручная проверка"
        text comment
        bool manually_confirmed
        int job_id
        int call_id
        string provider
        string model
        string prompt_version
        string schema_version
        string validation_result
    }
    evidence {
        int id PK
        int document_id FK
        string kind "текст / ручная проверка / визуальное предположение модели"
        text quotation "точная цитата"
        string image_url
        text visual_description
        datetime event_at
        datetime published_at
        datetime fetched_at
        string extraction_method
        string model
        float confidence
        text comment
        int job_id
        int call_id
        string provider
        string prompt_version
        string schema_version
        string validation_result
    }
    claim_evidence {
        int claim_id PKFK
        int evidence_id PKFK
        string relation "подтверждает/опровергает"
    }
```

Примечания:
- `claim.institution_id` и `claim.kind` — один claim на вид/критерий;
  противоречие ручному решению создаёт отдельный claim
  «противоречивые сведения» (не перезапись).
- `evidence.quotation` обязана содержаться в тексте загруженного источника
  (`claims_service.add_concert_evidence`).
- `institution_duplicates` — обратимое скрытие дублей: originals сохраняются,
  слияние — `merge_service.merge_exact_duplicate`.
- Поля `job_id/call_id/provider/model/prompt_version/schema_version/
  validation_result` в `claims`/`evidence` — происхождение результата
  (дублируют связи через `ResultProvenance`).

## 3. Контур очереди, провайдеров и провенанса

```mermaid
erDiagram
    research_jobs ||--o{ research_backlog : "root_job_id"
    research_jobs ||--o{ research_backlog : "parent_job_id"
    institution_candidates ||--o{ research_backlog : "candidate_id"
    institutions ||--o{ research_backlog : "institution_id"
    research_jobs ||--o{ candidate_job_links : ""
    institution_candidates ||--o{ candidate_job_links : ""
    research_jobs ||--o{ provider_calls : "job_id (nullable)"
    provider_calls ||--o{ result_provenance : "call_id (nullable)"
    research_jobs ||--o{ result_provenance : "job_id (nullable)"

    research_jobs {
        int id PK
        string provider
        string model
        text task
        string requested_locality
        string status "QUEUED/RUNNING/WAITING_*/RETRY_SCHEDULED/PAUSED/PARTIALLY_COMPLETED/COMPLETED/FAILED/CANCELLED"
        string kind "discovery/backlog"
        int parent_job_id
        int attempt_count "фактические попытки выполнения"
        int technical_retries "технические повторы (бюджет max_attempts)"
        int quota_waits "переходы в ожидание квоты"
        int provider_switches "переключения провайдеров"
        int query_limit "сохранённый лимит запросов поисковой сессии"
        datetime next_attempt_at
        int total_discovered
        int processed_count
        datetime created_at
        datetime updated_at
        json result "контрольные точки: discovery_done, identified, events_done, deferred, search_plan (направления с чекпоинтами), discovery_volume_done, sample_completeness (всегда 'не доказана'), research_limit_reached"
        text error
    }
    research_backlog {
        int id PK
        int root_job_id FK
        int parent_job_id FK
        string kind "candidate/event"
        int candidate_id FK
        int institution_id FK
        string dedupe_key "уникальность (root_job_id, kind, dedupe_key)"
        json payload
        string status "pending/processed/failed"
        datetime created_at
        datetime processed_at
        text last_error
    }
    candidate_job_links {
        int candidate_id PKFK
        int job_id PKFK
    }
    provider_states {
        int id PK
        string provider
        string model "'*' — групповая строка (общие лимиты)"
        bool available
        datetime last_success_at
        text last_error
        text unavailable_reason "quota/not_installed/invalid_output/error/timeout/unavailable"
        datetime next_allowed_at
        int consecutive_errors
        int cooldown_seconds
        datetime updated_at
    }
    provider_calls {
        int id PK
        int job_id FK
        string kind "research/events/image"
        string provider
        string model
        datetime started_at
        datetime finished_at
        string prompt_version
        string schema_version
        text raw_response "до 1 МБ"
        bool validated
        string validation_result
        text validation_error
        string status "success/error"
        string error_reason
        float retry_after_seconds
    }
    result_provenance {
        int id PK
        int call_id FK
        int job_id FK
        string entity_type "candidate/claim/evidence/image_evidence"
        int entity_id
        string provider
        string model
        datetime executed_at
        string prompt_version
        string schema_version
        bool validated
        string validation_result
    }
    app_settings {
        string key PK
        json value "переопределения: provider_mode, batch_size, model_order, ..."
        datetime updated_at
    }
```

Примечания:
- Уникальность `provider_states`: (provider, model); групповая строка
  `model='*'` блокирует все модели провайдера (общее окно бесплатных лимитов
  OpenCode).
- Уникальность `result_provenance`: (call_id, entity_type, entity_id).
- `research_jobs.result` — JSON контрольных точек; повторный запуск не
  повторяет завершённые этапы.
- `app_settings` переопределяет дефолты `config.py`; переживает перезапуск.

## 4. Контур доступности источников и ручной верификации

```mermaid
erDiagram
    source_documents ||--|| source_assessments : "оценка доступности (PK=document_id)"
    source_documents ||--o{ source_attempts : "попыт"
    institution_candidates ||--o{ source_attempts : ""
    research_jobs ||--o{ source_attempts : ""
    manual_review_tasks ||--o{ manual_review_actions : "история"
    manual_review_tasks ||--o{ review_attachments : "вложения"
    claims ||--o{ manual_review_actions : "claim_id (nullable)"

    source_assessments {
        int document_id PKFK
        string availability "доступен/доступ ограничен/не установлено"
        string loading "загружен/ошибка/не загружен"
        string extraction
        string analysis
        string credibility
        string manual_review
        datetime last_attempt
        int attempt_count
        text last_error
        string error_code
    }
    source_attempts {
        int id PK
        int document_id FK
        int candidate_id "Integer (без FK-ограничения)"
        int job_id "Integer (без FK-ограничения)"
        datetime attempted_at
        string status "успешно/ошибка"
        string error_code
        text message
    }
    manual_review_tasks {
        int id PK
        int document_id FK
        int candidate_id FK
        text reason
        text question
        text potential_value
        string priority "обычный/высокий"
        string status "ожидает/отложено/выполнено/окончательно недоступен"
        string claim_subject "утверждение задачи: идентификация/доступность источника/состояние концерта/инструмент/контакты; автозакрытие claim-осведомлённое"
        json questions "обязательные вопросы составной задачи: [{subject,text,resolved,resolved_at}]; автозакрытие только при resolved всех вопросов"
        datetime created_at
        datetime updated_at
        text comment
    }
    research_budget {
        int id PK
        int root_job_id FK "уникальный; дерево заданий"
        int provider_calls "резервы вызовов провайдера"
        int document_loads "резервы загрузок источников (включая вложенные)"
        int event_calls "резервы вызовов исследования мероприятий"
        int image_calls "резервы анализа изображений"
        datetime updated_at
    }
    contact_candidates {
        int id PK
        int institution_id FK "nullable"
        int candidate_id FK "nullable"
        string phone "nullable"
        string email "nullable"
        string affiliation_hint "головная организация/филиал/NULL при конфликте маркеров"
        string source_url "nullable"
        string status "не подтверждён/подтверждён/опровергнут"
        datetime created_at
        datetime decided_at "nullable"
    }
    manual_review_actions {
        int id PK
        int task_id FK
        datetime created_at
        string status
        string decision "подтверждено/опровергнуто/не установлено"
        string criterion
        text comment
        int claim_id FK "созданный claim ручной проверки"
    }
    review_attachments {
        int id PK
        int task_id FK
        string filename "исходное имя (только отображение)"
        string stored_path "uploads/... (вне git и веб-корня)"
        string content_type
        int size_bytes
        text comment
        string uploaded_by
        datetime created_at
    }
```

Примечания:
- `source_assessments` имеет PK = `document_id` (1:1 с источником).
- `source_attempts.candidate_id/job_id` — целые без FK-ограничений (легаси-
  совместимость); связь обеспечивается приложением.
- `manual_review_actions` — полная история решений (включая автоматические
  закрытия: `criterion='автоматическое закрытие'`).
- `review_attachments.stored_path` — сгенерированное имя в `uploads/`
  (вне git и веб-корня); исходное `filename` — только для отображения.

## 5. Правила целостности и миграции

- Новое создание схемы: `Base.metadata.create_all` (все таблицы).
- Существующая БД: только аддитивные колонки (`schema_migration._ADDITIVE`:
  research_jobs.model/kind/parent_job_id/attempt_count/next_attempt_at/
  total_discovered/processed_count/technical_retries/quota_waits/
  provider_switches; institution_candidates.processing_status/processed_at/
  source_job_id; evidence.*; claims.*). Удаление/переименование колонок
  не выполняется (forward-only).
- Легаси-учреждения: `migrate_research.migrate()` — резервная копия БД,
  карантин через `InstitutionCandidate.legacy_id/legacy_payload`.
- Проверено на новой БД и на копии живой БД: сохранность данных, аддитивные
  колонки, идемпотентность (ACCEPTANCE_REPORT.md).
- Внешние ключи в SQLite не форсируются движком по умолчанию
  (`PRAGMA foreign_keys` не включается); целостность обеспечивается
  порядком записи и приложения — зафиксировано как известное ограничение
  (REVIEW_CHECKLIST п.14).
## 6. Дополнения после живой приёмки 10.12.2026 (аддитивные)

- `provider_calls.followup_provider` (VARCHAR(60), nullable, миграция
  `schema_migration._ADDITIVE`): провайдер, успешно ответивший после данного
  отклонённого/неудачного вызова в том же маршруте fallback-цепочки. Связывает
  сохранённый сырой отклонённый ответ (`raw_response`) с последующим fallback.
  `raw_response` отклонённых вызовов сохраняется до нормализации и валидации;
  потолок длины объявляется в `validation_error` (никогда не тихий).
- `source_attempts.status` дополнен значением `переиспользован`: сохранённый
  актуальный документ использован без сетевой загрузки (бюджет не тратился).
  `source_attempts.message` хранит причину повторной загрузки (истечение срока
  актуальности / предыдущая неуспешная загрузка).
- `research_jobs.result.continues_root` (JSON, без миграции): ссылка нового
  задания-продолжения на корень накопленных результатов; состояние
  `identified`/`events_done` дерева остаётся в корневом задании.
- Настройки бюджета/актуальности: `document_max_age_hours` (срок
  переиспользования документа), `document_research_reserve` (резерв общего
  бюджета загрузок для содержательного этапа). См.
  `docs/architecture/RESEARCH_PIPELINE.md` §9.
