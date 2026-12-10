"""Persisted research layers; search output is never an institution."""
from datetime import datetime
from sqlalchemy import String, Text, Integer, Float, Boolean, DateTime, ForeignKey, JSON, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from .database import Base
from .timeutil import utcnow

class RawSearchResult(Base):
    __tablename__ = 'raw_search_results'
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey('search_runs.id'))
    provider: Mapped[str] = mapped_column(String(100))
    query: Mapped[str] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    snippet: Mapped[str] = mapped_column(Text, default='')
    provider_response: Mapped[dict] = mapped_column(JSON)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(40), default='получен')

class SourceDocument(Base):
    __tablename__ = 'source_documents'
    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    canonical_url: Mapped[str] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    source_type: Mapped[str] = mapped_column(String(100), default='не установлено')
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    text: Mapped[str | None] = mapped_column(Text)
    image_urls: Mapped[list] = mapped_column(JSON, default=list)
    checksum: Mapped[str | None] = mapped_column(String(64))
    load_status: Mapped[str] = mapped_column(String(50))
    analysis_status: Mapped[str] = mapped_column(String(50), default='ожидает анализа')
    reliability: Mapped[str] = mapped_column(String(50), default='не установлено')
    # Фактический тип содержимого и маршрут обработки (HTML/PDF/изображение):
    content_type: Mapped[str | None] = mapped_column(String(40))
    page_count: Mapped[int | None] = mapped_column(Integer)

class DocumentSearchLink(Base):
    __tablename__ = 'document_search_links'
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'), primary_key=True)
    result_id: Mapped[int] = mapped_column(ForeignKey('raw_search_results.id'), primary_key=True)

class InstitutionCandidate(Base):
    __tablename__ = 'institution_candidates'
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(Text)
    alternative_names: Mapped[list] = mapped_column(JSON, default=list)
    category: Mapped[str | None] = mapped_column(Text)
    address: Mapped[str | None] = mapped_column(Text)
    locality: Mapped[str | None] = mapped_column(Text)
    website: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float, default=0)
    possible_duplicates: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(60), default='требует ручной проверки')
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    # Batch processing state: discovery never discards overflow, it queues it.
    processing_status: Mapped[str] = mapped_column(String(40), default='ожидает обработки')
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)
    source_job_id: Mapped[int | None] = mapped_column(Integer)
    discovered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    researched_at: Mapped[datetime | None] = mapped_column(DateTime)
    legacy_id: Mapped[int | None] = mapped_column(Integer, unique=True)
    legacy_payload: Mapped[dict | None] = mapped_column(JSON)

class CandidateDocument(Base):
    __tablename__ = 'candidate_documents'
    candidate_id: Mapped[int] = mapped_column(ForeignKey('institution_candidates.id'), primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'), primary_key=True)

class CandidateInstitution(Base):
    __tablename__ = 'candidate_institutions'
    candidate_id: Mapped[int] = mapped_column(ForeignKey('institution_candidates.id'), primary_key=True)
    institution_id: Mapped[int] = mapped_column(ForeignKey('institutions.id'))

class InstitutionDuplicate(Base):
    __tablename__ = 'institution_duplicates'
    duplicate_id: Mapped[int] = mapped_column(ForeignKey('institutions.id'), primary_key=True)
    canonical_id: Mapped[int] = mapped_column(ForeignKey('institutions.id'))
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

class Claim(Base):
    __tablename__ = 'claims'
    id: Mapped[int] = mapped_column(primary_key=True)
    institution_id: Mapped[int] = mapped_column(ForeignKey('institutions.id'))
    kind: Mapped[str] = mapped_column(String(120))
    value: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(60), default='не установлено')
    confidence: Mapped[float] = mapped_column(Float, default=0)
    valid_at: Mapped[datetime | None] = mapped_column(DateTime)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    method: Mapped[str | None] = mapped_column(String(100))
    comment: Mapped[str | None] = mapped_column(Text)
    manually_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    # Provenance of the model call that produced the underlying evidence.
    job_id: Mapped[int | None] = mapped_column(Integer)
    call_id: Mapped[int | None] = mapped_column(Integer)
    provider: Mapped[str | None] = mapped_column(String(60))
    model: Mapped[str | None] = mapped_column(String(200))
    prompt_version: Mapped[str | None] = mapped_column(String(60))
    schema_version: Mapped[str | None] = mapped_column(String(60))
    validation_result: Mapped[str | None] = mapped_column(String(60))

class Evidence(Base):
    __tablename__ = 'evidence'
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'))
    kind: Mapped[str] = mapped_column(String(60))
    quotation: Mapped[str | None] = mapped_column(Text)
    page_number: Mapped[int | None] = mapped_column(Integer)
    image_url: Mapped[str | None] = mapped_column(Text)
    visual_description: Mapped[str | None] = mapped_column(Text)
    event_at: Mapped[datetime | None] = mapped_column(DateTime)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    extraction_method: Mapped[str | None] = mapped_column(String(80))
    model: Mapped[str | None] = mapped_column(String(200))
    confidence: Mapped[float] = mapped_column(Float, default=0)
    comment: Mapped[str | None] = mapped_column(Text)
    job_id: Mapped[int | None] = mapped_column(Integer)
    call_id: Mapped[int | None] = mapped_column(Integer)
    provider: Mapped[str | None] = mapped_column(String(60))
    prompt_version: Mapped[str | None] = mapped_column(String(60))
    schema_version: Mapped[str | None] = mapped_column(String(60))
    validation_result: Mapped[str | None] = mapped_column(String(60))

class ClaimEvidence(Base):
    __tablename__ = 'claim_evidence'
    claim_id: Mapped[int] = mapped_column(ForeignKey('claims.id'), primary_key=True)
    evidence_id: Mapped[int] = mapped_column(ForeignKey('evidence.id'), primary_key=True)
    relation: Mapped[str] = mapped_column(String(60))

class ResearchJob(Base):
    __tablename__ = 'research_jobs'
    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(60))
    model: Mapped[str | None] = mapped_column(String(200))
    task: Mapped[str] = mapped_column(Text)
    requested_locality: Mapped[str] = mapped_column(String(160))
    # Сохранённый лимит запросов поисковой сессии (SearchRequest.query_limit):
    # сохраняется, включается в задание и проверяем в UI/API.
    query_limit: Mapped[int | None] = mapped_column(Integer)
    # Canonical durable state; see app.job_states.
    status: Mapped[str] = mapped_column(String(60), default='QUEUED')
    kind: Mapped[str] = mapped_column(String(40), default='discovery')
    parent_job_id: Mapped[int | None] = mapped_column(Integer)
    # Фактические попытки выполнения (инкремент при переходе в RUNNING).
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    # Независимые счётчики: ожидание квоты и недоступность провайдера —
    # временные состояния ресурсов, они НЕ расходуют бюджет технических
    # повторов и не переводят задание в FAILED.
    technical_retries: Mapped[int] = mapped_column(Integer, default=0)
    quota_waits: Mapped[int] = mapped_column(Integer, default=0)
    provider_switches: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    total_discovered: Mapped[int] = mapped_column(Integer, default=0)
    processed_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    result: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)

class CandidateJobLink(Base):
    __tablename__ = 'candidate_job_links'
    candidate_id: Mapped[int] = mapped_column(ForeignKey('institution_candidates.id'), primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey('research_jobs.id'), primary_key=True)

class SourceAssessment(Base):
    __tablename__ = 'source_assessments'
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'), primary_key=True)
    availability: Mapped[str] = mapped_column(String(60), default='не установлено')
    loading: Mapped[str] = mapped_column(String(60), default='не загружен')
    extraction: Mapped[str] = mapped_column(String(60), default='не выполнялось')
    analysis: Mapped[str] = mapped_column(String(60), default='не выполнялся')
    credibility: Mapped[str] = mapped_column(String(60), default='не установлено')
    manual_review: Mapped[str] = mapped_column(String(60), default='не проводилась')
    last_attempt: Mapped[datetime | None] = mapped_column(DateTime)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    error_code: Mapped[str | None] = mapped_column(String(100))

class SourceAttempt(Base):
    __tablename__ = 'source_attempts'
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'))
    candidate_id: Mapped[int | None] = mapped_column(ForeignKey('institution_candidates.id'))
    job_id: Mapped[int | None] = mapped_column(ForeignKey('research_jobs.id'))
    attempted_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(60))
    error_code: Mapped[str | None] = mapped_column(String(100))
    message: Mapped[str | None] = mapped_column(Text)

class ManualReviewTask(Base):
    __tablename__ = 'manual_review_tasks'
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'))
    candidate_id: Mapped[int] = mapped_column(ForeignKey('institution_candidates.id'))
    reason: Mapped[str] = mapped_column(Text)
    question: Mapped[str] = mapped_column(Text)
    potential_value: Mapped[str] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(String(30), default='обычный')
    status: Mapped[str] = mapped_column(String(40), default='ожидает')
    # Утверждение, проверка которого constitui задачу ('идентификация',
    # 'доступность источника', 'состояние концерта', 'инструмент', 'контакты').
    # Автоматическое закрытие claim-осведомлённое: подтверждение одного
    # утверждения не закрывает задачу о другом утверждении.
    claim_subject: Mapped[str | None] = mapped_column(String(60))
    # Составные задачи: список проверяемых утверждений
    # [{'subject', 'text', 'resolved', 'resolved_at'}]. Автозакрытие
    # возможно только когда resolved ВСЕХ обязательных вопросов.
    questions: Mapped[object] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    comment: Mapped[str | None] = mapped_column(Text)

class ManualReviewAction(Base):
    __tablename__ = 'manual_review_actions'
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey('manual_review_tasks.id'))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(50))
    decision: Mapped[str | None] = mapped_column(String(60))
    criterion: Mapped[str | None] = mapped_column(String(100))
    comment: Mapped[str | None] = mapped_column(Text)
    claim_id: Mapped[int | None] = mapped_column(ForeignKey('claims.id'))


class ReviewAttachment(Base):
    """User file attached to a manual review task as alternative evidence.

    Files live in ``uploads/`` (never in git) under a generated name; the
    original filename is kept for display only.
    """
    __tablename__ = 'review_attachments'
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey('manual_review_tasks.id'))
    filename: Mapped[str] = mapped_column(String(250))
    stored_path: Mapped[str] = mapped_column(String(500))
    content_type: Mapped[str | None] = mapped_column(String(120))
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    comment: Mapped[str | None] = mapped_column(Text)
    uploaded_by: Mapped[str] = mapped_column(String(40), default='пользователь')
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ResearchBacklog(Base):
    """Overflow discovered by a model but not processed in the current batch.

    Rows are durable, so an application restart loses nothing. ``root_job_id``
    ties every batch of one discovery tree together; a continuation job drains
    a bounded slice and enqueues the next slice until the queue is empty.
    """
    __tablename__ = 'research_backlog'
    __table_args__ = (UniqueConstraint('root_job_id', 'kind', 'dedupe_key', name='uq_backlog_item'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    root_job_id: Mapped[int] = mapped_column(ForeignKey('research_jobs.id'))
    parent_job_id: Mapped[int | None] = mapped_column(ForeignKey('research_jobs.id'))
    kind: Mapped[str] = mapped_column(String(40))
    candidate_id: Mapped[int | None] = mapped_column(ForeignKey('institution_candidates.id'))
    institution_id: Mapped[int | None] = mapped_column(ForeignKey('institutions.id'))
    dedupe_key: Mapped[str] = mapped_column(String(400))
    payload: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(30), default='pending')
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)


class ProviderState(Base):
    """Durable availability of one provider/model endpoint.

    ``model == '*'`` is the provider-wide group row. It lets the router honour
    a shared quota without pretending that switching a model frees resources.
    """
    __tablename__ = 'provider_states'
    __table_args__ = (UniqueConstraint('provider', 'model', name='uq_provider_model'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(60))
    model: Mapped[str] = mapped_column(String(200), default='*')
    available: Mapped[bool] = mapped_column(Boolean, default=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    unavailable_reason: Mapped[str | None] = mapped_column(Text)
    next_allowed_at: Mapped[datetime | None] = mapped_column(DateTime)
    consecutive_errors: Mapped[int] = mapped_column(Integer, default=0)
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ProviderCall(Base):
    """Immutable record of one external model call and its raw answer."""
    __tablename__ = 'provider_calls'
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey('research_jobs.id'))
    kind: Mapped[str] = mapped_column(String(40))
    provider: Mapped[str] = mapped_column(String(60))
    model: Mapped[str] = mapped_column(String(200))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    prompt_version: Mapped[str | None] = mapped_column(String(60))
    schema_version: Mapped[str | None] = mapped_column(String(60))
    raw_response: Mapped[str | None] = mapped_column(Text)
    validated: Mapped[bool] = mapped_column(Boolean, default=False)
    validation_result: Mapped[str | None] = mapped_column(String(60))
    validation_error: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(30), default='success')
    error_reason: Mapped[str | None] = mapped_column(String(60))
    retry_after_seconds: Mapped[float | None] = mapped_column(Float)
    # Провайдер, который ответил успешно после данного отклонённого/неудачного
    # вызова в том же маршруте (связь отклонённого ответа с последующим
    # fallback). None — если в этом вызове маршрута успешного продолжения не
    # было или оно ещё не произошло на момент записи.
    followup_provider: Mapped[str | None] = mapped_column(String(60))


class ResearchOperationKey(Base):
    """Идентемпотентность операций API (дефект E8-01/P1-05): ключ операции
    связан ровно с одним заданием; одно задание может иметь несколько ключей
    (повторы клиента, конкурентные запросы). Каждый принятый ключ фиксируется
    в транзакции до успешного HTTP-ответа и переживает завершение задания и
    перезапуск приложения. Уникальность ключа обеспечивается ограничением БД.
    """
    __tablename__ = 'research_operation_keys'
    __table_args__ = (UniqueConstraint('operation_key', name='uq_research_operation_key'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    operation_key: Mapped[str] = mapped_column(String(200), index=True)
    job_id: Mapped[int] = mapped_column(ForeignKey('research_jobs.id'))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ResultProvenance(Base):
    """Links one stored result (candidate, evidence, claim) to its model call."""
    __tablename__ = 'result_provenance'
    __table_args__ = (UniqueConstraint('call_id', 'entity_type', 'entity_id', name='uq_result_provenance'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    call_id: Mapped[int | None] = mapped_column(ForeignKey('provider_calls.id'))
    job_id: Mapped[int | None] = mapped_column(ForeignKey('research_jobs.id'))
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[int] = mapped_column(Integer)
    provider: Mapped[str] = mapped_column(String(60))
    model: Mapped[str] = mapped_column(String(200))
    executed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    prompt_version: Mapped[str | None] = mapped_column(String(60))
    schema_version: Mapped[str | None] = mapped_column(String(60))
    validated: Mapped[bool] = mapped_column(Boolean, default=False)
    validation_result: Mapped[str | None] = mapped_column(String(60))


class AppSetting(Base):
    __tablename__ = 'app_settings'
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[object] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ContactCandidate(Base):
    """Контакт-кандидат: извлечён из источника, принадлежность НЕ подтверждена.

    Разделение обнаружения и подтверждения: regex-извлечение находит телефон/
    email в тексте документа, но не устанавливает, филиалу ли он принадлежит
    или головной организации. Кандидат хранит источник и подсказку
    принадлежности; в Contact запись создаётся только ручной проверкой.
    """
    __tablename__ = 'contact_candidates'
    id: Mapped[int] = mapped_column(primary_key=True)
    institution_id: Mapped[int | None] = mapped_column(ForeignKey('institutions.id'))
    candidate_id: Mapped[int | None] = mapped_column(ForeignKey('institution_candidates.id'))
    phone: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(250))
    affiliation_hint: Mapped[str | None] = mapped_column(String(40))
    source_url: Mapped[str | None] = mapped_column(String(1000))
    status: Mapped[str] = mapped_column(String(30), default='не подтверждён')
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)


class ResearchBudget(Base):
    """Централизованный бюджет исследования на дерево заданий (root).

    Атомарная проверка и резервирование перед каждой ограничиваемой
    операцией (UPDATE ... WHERE counter < limit); счётчики хранятся в БД
    и переживают перезапуск. Семантика: резерв ставится в начале операции;
    неуспешная сетевая/разборная операция удерживает резерв (издержки
    понесены); AllProvidersUnavailable (вызов не состоялся) освобождает
    резерв; прерывание процесса оставляет резерв (консервативно);
    отмена до начала операции резерва не создаёт.
    """
    __tablename__ = 'research_budget'
    id: Mapped[int] = mapped_column(primary_key=True)
    root_job_id: Mapped[int] = mapped_column(ForeignKey('research_jobs.id'), unique=True)
    provider_calls: Mapped[int] = mapped_column(Integer, default=0)
    document_loads: Mapped[int] = mapped_column(Integer, default=0)
    event_calls: Mapped[int] = mapped_column(Integer, default=0)
    image_calls: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
