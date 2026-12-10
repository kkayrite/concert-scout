import uuid
from io import BytesIO
from pathlib import Path
from fastapi import FastAPI, Depends, HTTPException, File, UploadFile, Form, Request
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session, selectinload, object_session
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from openpyxl import Workbook
from .database import Base, engine, get_db
from .models import Institution, Contact, Source, Instrument, SearchRun
from .schemas import SearchRequest, InstitutionUpdate, ContactDecision, QuestionDecision
from .search import build_queries, discover, fetch_page, classify_instrument
from .research_models import ResearchJob, InstitutionCandidate, CandidateInstitution, CandidateDocument, InstitutionDuplicate, Claim, ClaimEvidence, Evidence, SourceDocument, ManualReviewTask, ManualReviewAction, SourceAssessment, ProviderCall, ReviewAttachment, ContactCandidate, ResearchOperationKey
from .research_runner import (cancel as cancel_research, dispatch_due, pause as pause_research,
                              recover_interrupted, resume as resume_research,
                              start_scheduler, stop_scheduler,
                              _create_continuation as create_continuation,
                              old_cycle_can_continue, pending_work)
from .provider_errors import ProviderUnavailable
from .provider_router import provider_status
from . import job_states, settings_service
from .provenance import for_entity
from .claims_service import score_claims, WEIGHTS
from .candidate_research import research_candidate
from .image_research import analyze_source_image
from .config import BASE_DIR, CORS_ORIGINS
from .timeutil import utcnow
from pydantic import BaseModel, Field

Base.metadata.create_all(bind=engine)
from .schema_migration import upgrade as upgrade_schema
upgrade_schema()
app = FastAPI(title="Concert Scout", version="0.1.0")
# CORS_ORIGINS comes from the environment (.env or process variables) so the
# API stays reachable from dev-server proxies and alternative test ports.
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])

class ResearchRequest(BaseModel):
    locality: str = Field(min_length=2, max_length=160)
    task: str = Field(min_length=3, max_length=3000)

class ImageRequest(BaseModel):
    document_id: int
    image_url: str = Field(min_length=8,max_length=2000)
    job_id: int | None = None

@app.post('/api/image-analysis')
async def analyze_image(body: ImageRequest):
    try:
        return await analyze_source_image(body.document_id,body.image_url,BASE_DIR,body.job_id)
    except ValueError as exc:
        raise HTTPException(422,str(exc))
    except ProviderUnavailable as exc:
        # Недоступность провайдера — честный 503, а не 500 и не «результат».
        raise HTTPException(503,f'Провайдер анализа изображений недоступен: {exc}')

class ReviewUpdate(BaseModel):
    status: str
    comment: str = Field(default='', max_length=5000)
    criterion: str | None = None
    decision: str | None = None
    evidence: str = Field(default='', max_length=10000)

@app.on_event('startup')
async def recover_jobs():
    recover_interrupted()
    start_scheduler(BASE_DIR)
    dispatch_due(BASE_DIR)

@app.on_event('shutdown')
async def stop_jobs():
    stop_scheduler()

def next_db():
    from .database import SessionLocal
    return SessionLocal()

def _job_dict(job: ResearchJob) -> dict:
    return {
        'id': job.id, 'task': job.task, 'provider': job.provider, 'model': job.model,
        'status': job.status, 'status_label': job_states.label(job.status),
        'kind': job.kind, 'parent_job_id': job.parent_job_id,
        'attempt_count': job.attempt_count,
        'technical_retries': job.technical_retries,
        'quota_waits': job.quota_waits,
        'provider_switches': job.provider_switches,
        'next_attempt_at': job.next_attempt_at.isoformat() if job.next_attempt_at else None,
        'total_discovered': job.total_discovered, 'processed_count': job.processed_count,
        'deferred': (job.result or {}).get('deferred', 0),
        'error': job.error, 'created_at': job.created_at.isoformat(),
        'updated_at': job.updated_at.isoformat(),
    }

@app.post('/api/research-jobs', status_code=202)
async def new_research(body: ResearchRequest, db: Session = Depends(get_db)):
    mode = settings_service.effective()['provider_mode']
    job = ResearchJob(provider=mode, task=body.task, requested_locality=body.locality,
                      status=job_states.QUEUED, kind='discovery')
    db.add(job); db.commit(); db.refresh(job)
    dispatch_due(BASE_DIR)
    return {'id': job.id, 'status': job.status}

# Состояния, в которых задание продолжения фактически может выполняться или
# быть возобновлено (E8-02/P1-06: решение НЕ принимается по одному названию
# статуса — PARTIALLY_COMPLETED оценивается по очереди и бюджету в шагах 4-5).
_ACTIVE_CONTINUE_STATUSES = (
    job_states.QUEUED, job_states.RUNNING, job_states.WAITING_PROVIDER,
    job_states.WAITING_QUOTA, job_states.RETRY_SCHEDULED, job_states.PAUSED,
)


def _lookup_operation_key(db: Session, key: str):
    """Задание, привязанное к идентификатору операции (таблица ключей с
    уникальностью БД: один ключ — одно задание, задание — несколько ключей)."""
    return db.scalar(
        select(ResearchJob).join(
            ResearchOperationKey, ResearchOperationKey.job_id == ResearchJob.id
        ).where(ResearchOperationKey.operation_key == key))


def _bind_operation_key(db: Session, key: str | None, job_id: int) -> bool:
    """Принятый ключ сохраняется транзакционно ДО успешного HTTP-ответа.
    False — ключ уже принадлежит другому заданию (конкурентная отправка):
    вызывающий повторляет поиск по ключу."""
    if not key:
        return True
    try:
        db.add(ResearchOperationKey(operation_key=key, job_id=job_id))
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def _continue_response(job, root_id, duplicate, reason):
    return {'id': job.id, 'status': job.status, 'continues_root': root_id,
            'duplicate': duplicate, 'reason': reason}


@app.post('/api/research-jobs/{job_id}/continue', status_code=202)
async def continue_research(job_id: int, request: Request,
                            db: Session = Depends(get_db)):
    """Штатное продолжение содержательного исследования накопленных
    результатов корневого задания (§ преемственности): задание со свежим
    бюджетом, связанным с корнем через ``continues_root`` и ссылки на уже
    найденные учреждения. Повторный discovery не выполняется; сохранённые
    актуальные документы переиспользуются без сетевых загрузок; исторические
    счётчики бюджета исходного задания не сбрасываются; накопленные документы,
    утверждения, доказательства и контрольные точки сохраняются.

    Обработчик асинхронный: ``dispatch_due`` создаёт task текущего event
    loop; синхронный обработчик исполняется в threadpool и приводил к
    RuntimeError(no running event loop) → HTTP 500 при уже закоммиченном
    задании (P1-01 шестой приёмки). Обработчик не имеет точек приостановки
    между проверкой и записью — конкурентные запросы сериализуются;
    уникальность ключа дополнительно защищена ограничением БД.

    Контракт идемпотентности и циклов (E8-01/E8-02 восьмой приёмки).
    Заголовок ``Idempotency-Key`` — идентификатор операции клиента
    (до 200 символов), хранится в таблице ``research_operation_keys``:

    1. повтор любого РАНЕЕ ПРИНЯТОГО ключа возвращает то же задание при
       ЛЮБОМ его состоянии (включая COMPLETED/FAILED/CANCELLED и
       PARTIALLY_COMPLETED) — потерянный HTTP-ответ не создаёт оплачиваемую
       работу; один ключ соответствует одному заданию, одно задание может
       иметь несколько ключей;
    2. активное продолжение корня (QUEUED, RUNNING, WAITING_PROVIDER,
       WAITING_QUOTA, RETRY_SCHEDULED, PAUSED) — возвращается как есть
       (защита оплачиваемой работы); ключ привязывается к нему транзакционно;
    3. активное внутреннее продолжение дерева (остаток, перенесённый в
       очередь) — возвращается так же; ключ привязывается;
    4. есть pending-работа очереди старого корня И ресурсы цикла ещё
       позволяют — существующий цикл штатно продолжается внутренним
       продолжением (старый бюджет); новое задание-цикл не создаётся;
    5. иначе (предыдущий цикл завершён, в том числе частично вследствие
       исчерпания ресурсов; либо продолжаться в выделенных ресурсах нельзя) —
       создаётся НОВОЕ намеренное продолжение с НОВЫМ бюджетом, связанным с
       корнем; ключ привязывается в той же транзакции, что и задание;
    6. возобновление существующего задания (PAUSED → /resume) не смешивается
       с созданием нового цикла.

    Ответ: ``id``, ``status``, ``continues_root``, ``duplicate``,
    ``reason`` (created / idempotency_key / active_continuation /
    internal_continuation).
    """
    key = (request.headers.get('Idempotency-Key') or '').strip()[:200] or None
    job = db.get(ResearchJob, job_id)
    if job is None:
        raise HTTPException(404, 'Задание не найдено')
    root_id = job.id if job.kind != 'backlog' else (job.parent_job_id or job.id)
    root = db.get(ResearchJob, root_id)
    if root is None:
        raise HTTPException(404, 'Корневое задание не найдено')

    # 1) Повтор принятого ключа операции: то же задание, любое состояние.
    if key:
        replay = _lookup_operation_key(db, key)
        if replay is not None:
            return _continue_response(
                replay, (replay.result or {}).get('continues_root') or root_id,
                True, 'idempotency_key')

    def _replay_or_fail(candidate, reason):
        """Привязать ключ к возвращаемому заданию; при конкурентной гонке
        повторить поиск по ключу (уникальность БД)."""
        if not _bind_operation_key(db, key, candidate.id):
            replay = _lookup_operation_key(db, key) if key else None
            if replay is not None:
                return _continue_response(replay, root_id, True, 'idempotency_key')
        return _continue_response(candidate, root_id, True, reason)

    # 2) Активное продолжение корня.
    for candidate in db.scalars(select(ResearchJob).where(
            ResearchJob.kind == 'backlog').order_by(ResearchJob.id.desc())):
        result = candidate.result or {}
        if (result.get('continues_root') == root_id
                and job_states.normalize(candidate.status)
                in _ACTIVE_CONTINUE_STATUSES):
            return _replay_or_fail(candidate, 'active_continuation')

    # 3) Активное внутреннее продолжение дерева.
    for candidate in db.scalars(select(ResearchJob).where(
            ResearchJob.parent_job_id == root_id,
            ResearchJob.kind == 'backlog').order_by(ResearchJob.id.desc())):
        if job_states.normalize(candidate.status) in _ACTIVE_CONTINUE_STATUSES:
            return _replay_or_fail(candidate, 'internal_continuation')

    # 4) Pending-работа старого корня + ресурсы: штатное продолжение цикла
    #    внутренним продолжением (старый бюджет сохраняется).
    candidate_pending, event_pending = pending_work(root_id)
    if candidate_pending + event_pending > 0 and old_cycle_can_continue(root_id):
        child_id = create_continuation(root_id, 0, job.provider, job.model,
                                       job.task, job.requested_locality)
        child = db.get(ResearchJob, child_id)
        return _replay_or_fail(child, 'internal_continuation')

    # 5) Новое намеренное продолжение: новый бюджет, наследование состояния
    #    корня; ключ привязывается в той же транзакции, что и задание.
    root_result = dict(root.result or {})
    child_result = {'continues_root': root_id,
                    'identified': list(root_result.get('identified', [])),
                    'events_done': list(root_result.get('events_done', []))}
    child = ResearchJob(
        provider=settings_service.effective()['provider_mode'],
        task=(f'Продолжение содержательного исследования учреждений корневого '
              f'задания #{root_id}: история музыкальных мероприятий, наличие '
              f'акустического инструмента, участие внешних исполнителей, '
              f'условия выступлений, наличие аудитории, корректные контакты. '
              f'Повторный поиск площадок не требуется; используй сохранённые '
              f'источники и ранее выполненные направления.'),
        requested_locality=root.requested_locality,
        status=job_states.QUEUED, kind='backlog', parent_job_id=None,
        attempt_count=0, next_attempt_at=utcnow(),
        result=child_result)
    db.add(child)
    try:
        db.flush()
        if key:
            db.add(ResearchOperationKey(operation_key=key, job_id=child.id))
        db.commit()
    except IntegrityError:
        db.rollback()
        replay = _lookup_operation_key(db, key) if key else None
        if replay is not None:
            return _continue_response(replay, root_id, True, 'idempotency_key')
        raise
    db.refresh(child)
    dispatch_due(BASE_DIR)
    return _continue_response(child, root_id, False, 'created')

@app.get('/api/research-jobs')
def research_jobs(db: Session = Depends(get_db)):
    return [_job_dict(j) for j in db.scalars(
        select(ResearchJob).order_by(ResearchJob.id.desc()))]

@app.get('/api/provider-status')
def research_providers():
    return provider_status()

@app.get('/api/provider-settings')
def provider_settings():
    settings = settings_service.effective()
    return {'settings': settings, 'defaults': settings_service._defaults(),
            'modes': list(settings_service.PROVIDER_MODES)}

class ProviderSettingsUpdate(BaseModel):
    provider_mode: str | None = None
    batch_size: int | None = None
    max_parallel_jobs: int | None = None
    max_attempts: int | None = None
    retry_base_seconds: int | None = None
    retry_max_seconds: int | None = None
    retry_jitter: float | None = None
    cooldown_seconds: int | None = None
    model_order: list[dict] | None = None
    vision_model: str | None = None

@app.patch('/api/provider-settings')
async def update_provider_settings(body: ProviderSettingsUpdate):
    # Асинхронный обработчик: dispatch_due требует текущего event loop
    # (тот же класс дефекта, что и P1-01).
    patch = {key: value for key, value in body.model_dump().items() if value is not None}
    try:
        updated = settings_service.update(patch)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc))
    dispatch_due(BASE_DIR)
    return {'settings': updated}

@app.post('/api/research-jobs/{job_id}/cancel')
async def stop_research(job_id: int):
    if not cancel_research(job_id): raise HTTPException(404, 'Активное задание не найдено')
    return {'status': 'отменяется'}

@app.get('/api/provider-stats')
def provider_stats(db: Session = Depends(get_db)):
    """Честная статистика по фактическим вызовам и заданиям.

    Число запусков, успехи/неудачи, длительности, найденные учреждения,
    обработанные источники, технические повторы и ожидания квоты — всё из
    реальных данных. Остатки лимитов не выдумываются: доступность и cooldown
    живут в /api/provider-status.
    """
    calls = db.execute(select(ProviderCall.provider, ProviderCall.kind,
                              ProviderCall.status, ProviderCall.started_at,
                              ProviderCall.finished_at,
                              ProviderCall.error_reason)).all()
    by_provider: dict = {}
    for provider, kind, status, started, finished, error_reason in calls:
        p = by_provider.setdefault(provider, {'calls': 0, 'success': 0, 'failed': 0,
                                              'duration_seconds': 0.0, 'kinds': {},
                                              'error_reasons': {}})
        p['calls'] += 1
        if status == 'success':
            p['success'] += 1
        else:
            p['failed'] += 1
            if error_reason:
                p['error_reasons'][error_reason] = p['error_reasons'].get(error_reason, 0) + 1
        p['kinds'][kind] = p['kinds'].get(kind, 0) + 1
        if started and finished:
            p['duration_seconds'] += max(0.0, (finished - started).total_seconds())
    provider_rows = []
    for name in sorted(by_provider):
        p = by_provider[name]
        provider_rows.append({
            'provider': name, 'calls': p['calls'], 'success': p['success'],
            'failed': p['failed'], 'kinds': p['kinds'],
            'error_reasons': p['error_reasons'],
            'duration_total_seconds': round(p['duration_seconds'], 1),
            'duration_avg_seconds': round(p['duration_seconds'] / p['calls'], 1)
            if p['calls'] else None})
    jobs = db.scalars(select(ResearchJob)).all()
    job_rows: dict = {}
    totals = {'jobs_total': len(jobs), 'discovered': 0, 'processed': 0,
              'technical_retries': 0, 'quota_waits': 0, 'provider_switches': 0,
              'by_status': {}}
    for job in jobs:
        key = job.provider or 'unknown'
        row = job_rows.setdefault(key, {'provider': key, 'jobs': 0, 'completed': 0,
                                        'failed': 0, 'discovered': 0, 'processed': 0,
                                        'technical_retries': 0, 'quota_waits': 0,
                                        'provider_switches': 0})
        row['jobs'] += 1
        if job.status == job_states.COMPLETED: row['completed'] += 1
        if job.status == job_states.FAILED: row['failed'] += 1
        row['discovered'] += job.total_discovered or 0
        row['processed'] += job.processed_count or 0
        row['technical_retries'] += job.technical_retries or 0
        row['quota_waits'] += job.quota_waits or 0
        row['provider_switches'] += job.provider_switches or 0
        totals['discovered'] += job.total_discovered or 0
        totals['processed'] += job.processed_count or 0
        totals['technical_retries'] += job.technical_retries or 0
        totals['quota_waits'] += job.quota_waits or 0
        totals['provider_switches'] += job.provider_switches or 0
        totals['by_status'][job.status] = totals['by_status'].get(job.status, 0) + 1
    sources = {
        'discovered': db.scalar(select(func.count()).select_from(SourceDocument)) or 0,
        'loaded': db.scalar(select(func.count()).select_from(SourceDocument)
                            .where(SourceDocument.load_status == 'загружен')) or 0,
        'unavailable': db.scalar(select(func.count()).select_from(SourceAssessment)
                                 .where(SourceAssessment.loading == 'ошибка')) or 0,
    }
    return {'providers': provider_rows,
            'jobs_by_provider': sorted(job_rows.values(),
                                       key=lambda item: item['provider']),
            'jobs': totals, 'sources': sources, 'reported_limits': None}

@app.post('/api/research-jobs/{job_id}/pause')
def pause_job(job_id: int):
    if not pause_research(job_id): raise HTTPException(404, 'Задание нельзя приостановить')
    return {'status': job_states.PAUSED}

@app.post('/api/research-jobs/{job_id}/resume')
async def resume_job(job_id: int):
    # Асинхронный обработчик: resume вызывает dispatch_due (create_task
    # текущего event loop) — синхронный handler в threadpool дал бы тот же
    # сбой, что и P1-01.
    if not resume_research(job_id, BASE_DIR): raise HTTPException(404, 'Задание не приостановлено')
    return {'status': job_states.QUEUED}

@app.get('/api/candidates')
def candidates(db: Session = Depends(get_db)):
    return [{'id': c.id, 'name': c.name, 'category': c.category, 'locality': c.locality,
             'address': c.address, 'status': c.status,
             'processing_status': c.processing_status,
             'provenance': for_entity(db, 'candidate', c.id)}
            for c in db.scalars(select(InstitutionCandidate).order_by(
                InstitutionCandidate.id.desc()))]

@app.post('/api/candidates/{candidate_id}/research')
async def recheck_candidate(candidate_id:int, locality:str, db:Session=Depends(get_db)):
    if not db.get(InstitutionCandidate,candidate_id): raise HTTPException(404,'Кандидат не найден')
    return await research_candidate(candidate_id,locality)

@app.get('/api/manual-review')
def manual_review(db: Session = Depends(get_db)):
    rows=db.execute(select(ManualReviewTask,InstitutionCandidate,SourceDocument).join(InstitutionCandidate,ManualReviewTask.candidate_id==InstitutionCandidate.id).join(SourceDocument,ManualReviewTask.document_id==SourceDocument.id).order_by(ManualReviewTask.id.desc())).all()
    attachments={}
    for a in db.scalars(select(ReviewAttachment).order_by(ReviewAttachment.id)):
        attachments.setdefault(a.task_id,[]).append({'id':a.id,'filename':a.filename,'size_bytes':a.size_bytes,'comment':a.comment,'uploaded_by':a.uploaded_by,'created_at':a.created_at.isoformat()})
    return [{'id':t.id,'name':c.name,'url':d.url,'reason':t.reason,'question':t.question,'potential_value':t.potential_value,'priority':t.priority,'status':t.status,'created_at':t.created_at.isoformat(),'attachments':attachments.get(t.id,[])} for t,c,d in rows]

@app.get('/api/source-stats')
def source_stats(db: Session = Depends(get_db)):
    total=db.scalar(select(func.count(func.distinct(SourceDocument.canonical_url))).where(SourceDocument.source_type!='ручная проверка')) or 0
    successful=db.scalar(select(func.count(func.distinct(SourceDocument.canonical_url))).where(SourceDocument.load_status=='загружен',SourceDocument.source_type!='ручная проверка')) or 0
    unavailable=db.scalar(select(func.count(func.distinct(SourceDocument.canonical_url))).join(SourceAssessment,SourceAssessment.document_id==SourceDocument.id).where(SourceAssessment.loading=='ошибка')) or 0
    return {'discovered':total,'processed':successful,'unavailable':unavailable,
            'retry_pending':0,
            'manual_pending':db.scalar(select(func.count()).select_from(ManualReviewTask).where(ManualReviewTask.status.in_(['ожидает','отложено']))) or 0,
            'manual_done':db.scalar(select(func.count()).select_from(ManualReviewTask).where(ManualReviewTask.status=='выполнено')) or 0}

@app.patch('/api/manual-review/{task_id}')
def update_review(task_id:int, body:ReviewUpdate, db:Session=Depends(get_db)):
    task=db.get(ManualReviewTask,task_id)
    if not task: raise HTTPException(404,'Задача не найдена')
    if body.status not in ('ожидает','отложено','выполнено','окончательно недоступен'): raise HTTPException(422,'Недопустимый статус')
    claim_id=None
    if body.decision:
        allowed=set(WEIGHTS)|{'concert_history','instrument_ownership','instrument_condition','instrument_tuned','instrument_available'}
        if body.decision not in ('подтверждено','опровергнуто','не установлено') or body.criterion not in allowed:
            raise HTTPException(422,'Недопустимое утверждение')
        if not body.evidence.strip(): raise HTTPException(422,'Укажите основание ручного решения')
        link=db.get(CandidateInstitution,task.candidate_id)
        if not link: raise HTTPException(409,'Учреждение ещё не идентифицировано')
        doc=SourceDocument(url=f'manual:review:{task.id}',canonical_url=f'manual:review:{task.id}',title='Ручная проверка',text=body.evidence,load_status='загружен',source_type='ручная проверка')
        db.add(doc); db.flush()
        claim=Claim(institution_id=link.institution_id,kind=body.criterion,value={'exists':body.decision=='подтверждено'},status=body.decision,confidence=1,method='ручная проверка',comment=body.comment,manually_confirmed=True)
        db.add(claim); db.flush()
        claim_id=claim.id
        evidence=Evidence(document_id=doc.id,kind='ручная проверка',quotation=body.evidence,extraction_method='пользователь',confidence=1)
        db.add(evidence); db.flush()
        relation={'подтверждено':'подтверждает','опровергнуто':'опровергает','не установлено':'недостаточно для вывода'}[body.decision]
        db.add(ClaimEvidence(claim_id=claim.id,evidence_id=evidence.id,relation=relation))
    task.status=body.status; task.comment=body.comment; task.updated_at=utcnow()
    db.add(ManualReviewAction(task_id=task.id,status=body.status,decision=body.decision,criterion=body.criterion,comment=body.comment,claim_id=claim_id))
    state=db.get(SourceAssessment,task.document_id)
    if state: state.manual_review=body.status
    db.commit(); return {'status':task.status}

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
ALLOWED_ATTACHMENT_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp',
                                 '.pdf', '.txt', '.md', '.docx'}

@app.post('/api/manual-review/{task_id}/attachments')
async def add_review_attachment(task_id: int, file: UploadFile = File(...),
                                comment: str = Form(''), db: Session = Depends(get_db)):
    """Прикрепить файл-доказательство к задаче ручной проверки.

    Имя файла пользователя не используется для хранения: файл ложится в
    uploads/ (вне git и вне веб-корня) под сгенерированным именем; исходное
    имя — только для отображения. Ограничения: 10 МБ и список типов.
    """
    task = db.get(ManualReviewTask, task_id)
    if not task:
        raise HTTPException(404, 'Задача ручной проверки не найдена')
    original = Path(file.filename or '').name
    suffix = Path(original).suffix.lower()
    if suffix not in ALLOWED_ATTACHMENT_EXTENSIONS:
        raise HTTPException(422, f'Недопустимый тип вложения: {suffix or "без расширения"}')
    dest_dir = BASE_DIR / 'uploads' / 'manual-review' / str(task_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    stored = dest_dir / (uuid.uuid4().hex + suffix)
    size = 0
    with open(stored, 'wb') as out:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_ATTACHMENT_BYTES:
                out.close()
                stored.unlink(missing_ok=True)
                raise HTTPException(413, 'Размер вложения превышает 10 МБ')
            out.write(chunk)
    attachment = ReviewAttachment(task_id=task_id, filename=original[:250],
                                  stored_path=str(stored),
                                  content_type=(file.content_type or '')[:120] or None,
                                  size_bytes=size, comment=comment[:2000] or None)
    db.add(attachment); db.commit(); db.refresh(attachment)
    return {'id': attachment.id, 'filename': attachment.filename,
            'size_bytes': attachment.size_bytes, 'comment': attachment.comment}

@app.get('/api/manual-review/attachments/{attachment_id}')
def download_review_attachment(attachment_id: int, db: Session = Depends(get_db)):
    attachment = db.get(ReviewAttachment, attachment_id)
    if not attachment or not Path(attachment.stored_path).is_file():
        raise HTTPException(404, 'Вложение не найдено')
    return FileResponse(attachment.stored_path, filename=attachment.filename)
DEFAULT_SETTINGS = {"categories":[{"name":"Библиотеки","priority":1},{"name":"Военные госпитали","priority":1},{"name":"Реабилитационные центры","priority":1},{"name":"Пансионаты для пожилых","priority":1},{"name":"Центры активного долголетия","priority":1}],"exclusions":["Дом культуры","Дворец культуры","караоке","ночной клуб","конкурс"],"weights":{"instrument":30,"classical_events":20,"external_artists":15,"audience":15,"free":10,"contact":5,"transport":5}}
def verified_only():
    quarantined=Institution.id.in_(select(InstitutionCandidate.legacy_id).where(InstitutionCandidate.legacy_id.is_not(None)))
    confirmed=Institution.id.in_(select(CandidateInstitution.institution_id))
    return ((~quarantined | confirmed) & ~Institution.id.in_(select(InstitutionDuplicate.duplicate_id)))
def as_dict(x):
    db=object_session(x); evaluation=score_claims(db,x.id)
    claims=[]
    for claim in db.scalars(select(Claim).where(Claim.institution_id==x.id)):
        evidence=[]
        for item,doc in db.execute(select(Evidence,SourceDocument).join(ClaimEvidence,ClaimEvidence.evidence_id==Evidence.id).join(SourceDocument,SourceDocument.id==Evidence.document_id).where(ClaimEvidence.claim_id==claim.id)):
            evidence.append({'quotation':item.quotation,'url':doc.url,'page_number':item.page_number,
                             'provenance':for_entity(db,'evidence',item.id)})
        claims.append({'kind':claim.kind,'status':claim.status,'evidence':evidence,
                       'provenance':for_entity(db,'claim',claim.id)})
    documents=db.scalars(select(SourceDocument).join(CandidateDocument,CandidateDocument.document_id==SourceDocument.id).join(CandidateInstitution,CandidateInstitution.candidate_id==CandidateDocument.candidate_id).where(CandidateInstitution.institution_id==x.id,SourceDocument.load_status=='загружен')).all()
    images=[{'document_id':d.id,'url':url,'source_url':d.url,'published_at':d.published_at.isoformat() if d.published_at else None} for d in documents for url in (d.image_urls or [])]
    visual=[{'id':e.id,'image_url':e.image_url,'description':e.visual_description,'source_url':d.url,'status':'требует проверки','provenance':for_entity(db,'image_evidence',e.id)} for e,d in db.execute(select(Evidence,SourceDocument).join(SourceDocument,SourceDocument.id==Evidence.document_id).join(CandidateDocument,CandidateDocument.document_id==SourceDocument.id).join(CandidateInstitution,CandidateInstitution.candidate_id==CandidateDocument.candidate_id).where(CandidateInstitution.institution_id==x.id,Evidence.kind=='визуальное предположение модели')).all()]
    return {"id":x.id,"name":x.name,"category":x.category,"category_priority":x.category_priority,"locality":x.locality,"address":x.address,"website":x.website,"description":x.description,"distance_km":x.distance_km,"freshness_status":x.freshness_status,"research_status":x.research_status,"crm_status":x.crm_status,"score":evaluation['confirmed'],"potential_score":evaluation['potential'],"score_details":evaluation['details'],"completeness":evaluation['completeness'],"claims":claims,"images":images,"visual_evidence":visual,"user_notes":x.user_notes,"checked_at":x.checked_at.isoformat() if x.checked_at else None,"contacts":[{"id":c.id,"full_name":c.full_name,"role":c.role,"phone":c.phone,"email":c.email,"source_url":c.source_url,"affiliation":c.affiliation,"confirmed_at":c.confirmed_at.isoformat() if c.confirmed_at else None} for c in x.contacts],"contact_candidates":[{"id":cc.id,"phone":cc.phone,"email":cc.email,"affiliation_hint":cc.affiliation_hint,"source_url":cc.source_url,"status":cc.status} for cc in db.scalars(select(ContactCandidate).where(ContactCandidate.institution_id==x.id,ContactCandidate.status=='не подтверждён')).all()],"sources":[{"id":s.id,"url":s.url,"title":s.title,"source_type":s.source_type,"extracted_text":s.extracted_text} for s in x.sources],"instruments":[{"id":i.id,"kind":i.kind,"confidence":i.confidence,"evidence_url":i.evidence_url,"owned_by_institution":i.owned_by_institution,"available_for_performance":i.available_for_performance} for i in x.instruments]}
@app.patch("/api/contacts/candidates/{candidate_pk}")
def decide_contact_candidate(candidate_pk:int, body:ContactDecision, db:Session=Depends(get_db)):
    """Ручное решение по контакту-кандидату: подтверждение или опровержение
    принадлежности. Подтверждённый контакт получает принадлежность и
    confirmed_at; неподтверждённые кандидаты не публикуются и не выгружаются."""
    cc=db.get(ContactCandidate,candidate_pk)
    if not cc: raise HTTPException(404,"Кандидат контакта не найден")
    if cc.status!='не подтверждён': raise HTTPException(409,"Кандидат уже решён")
    cc.decided_at=utcnow()
    if body.decision=='подтвердить':
        cc.status='подтверждён'
        db.add(Contact(institution_id=cc.institution_id,phone=cc.phone,email=cc.email,
                       source_url=cc.source_url,
                       affiliation=body.affiliation or cc.affiliation_hint or 'не установлено',
                       confirmed_at=utcnow()))
    else:
        cc.status='опровергнут'
    db.commit(); return {"ok":True}
@app.patch("/api/manual-review/{task_id}/questions/{q_index}")
def decide_review_question(task_id:int, q_index:int, body:QuestionDecision, db:Session=Depends(get_db)):
    """Ручное разрешение обязательного вопроса составной задачи. Задача
    закрывается только когда разрешены ВСЕ обязательные вопросы; частичное
    разрешение оставляет задачу открытой; история решений сохраняется."""
    task=db.get(ManualReviewTask,task_id)
    if not task: raise HTTPException(404,"Задача ручной проверки не найдена")
    questions=task.questions or []
    if not (0 <= q_index < len(questions)): raise HTTPException(404,"Вопрос не найден")
    questions=[dict(x) for x in questions]  # копии: мутация JSON in-place не детектируется
    q=questions[q_index]
    q['resolved']=body.decision=='resolved'
    q['resolved_at']=utcnow().isoformat() if q['resolved'] else None
    if q['resolved']:
        if body.evidence_id is not None:
            evidence=db.get(Evidence,body.evidence_id)
            if evidence is None: raise HTTPException(404,'Доказательство не найдено')
        else:
            text=(body.comment or f'Ручное решение: вопрос {q_index} разрешён').strip()
            manual_url=f'manual:question:{task.id}:{uuid.uuid4()}'
            doc=SourceDocument(url=manual_url, canonical_url=manual_url,
                title='Ручная проверка вопроса',text=text,load_status='загружен',
                source_type='ручная проверка')
            db.add(doc); db.flush()
            evidence=Evidence(document_id=doc.id,kind='ручная проверка',
                quotation=text,extraction_method='пользователь',confidence=1)
            db.add(evidence); db.flush()
        q['evidence_id']=evidence.id
    else:
        q.pop('evidence_id',None)
    task.questions=questions
    db.add(ManualReviewAction(task_id=task.id,status=task.status,
                              criterion='ручное разрешение вопроса',
                              comment=body.comment or f'вопрос {q_index}: {body.decision}'))
    if questions and all(x.get('resolved') for x in questions):
        task.status='выполнено'; task.updated_at=utcnow()
        db.add(ManualReviewAction(task_id=task.id,status='выполнено',
                                  criterion='все обязательные вопросы разрешены',
                                  comment='Задача закрыта после разрешения всех вопросов'))
    db.commit()
    return {"ok":True,"status":task.status,
            "questions":[{'subject':x.get('subject'),'resolved':x.get('resolved')} for x in questions]}
@app.get("/api/health")
def health(): return {"status":"ok"}
@app.get("/api/settings")
def settings(): return DEFAULT_SETTINGS
@app.get("/api/dashboard")
def dashboard(db: Session = Depends(get_db)):
    items=db.scalars(select(Institution).where(verified_only())).all()
    evaluations={i.id:score_claims(db,i.id) for i in items}
    return {'total':len(items),'promising':sum(evaluations[i.id]['confirmed']>=50 for i in items),
            'with_acoustic':sum(any(d['criterion']=='acoustic_instrument' and d['points']>0 for d in evaluations[i.id]['details']) for i in items),
            'needs_review':sum(i.research_status=='требует ручной проверки' for i in items),
            'negotiating':sum(i.crm_status=='ведутся переговоры' for i in items), 'agreed':sum(i.crm_status=='получено согласие' for i in items)}
@app.get("/api/institutions")
def list_institutions(q:str="", category:str="", db: Session=Depends(get_db)):
    stmt=select(Institution).where(verified_only()).options(selectinload(Institution.contacts),selectinload(Institution.sources),selectinload(Institution.instruments)).order_by(Institution.score.desc(),Institution.name)
    if q: stmt=stmt.where(Institution.name.ilike(f"%{q}%"))
    if category: stmt=stmt.where(Institution.category==category)
    return [as_dict(x) for x in db.scalars(stmt).all()]
@app.get("/api/institutions/{item_id}")
def institution(item_id:int, db:Session=Depends(get_db)):
    x=db.scalar(select(Institution).options(selectinload(Institution.contacts),selectinload(Institution.sources),selectinload(Institution.instruments)).where(Institution.id==item_id,verified_only()))
    if not x: raise HTTPException(404,"Учреждение не найдено")
    return as_dict(x)
@app.patch("/api/institutions/{item_id}")
def update_institution(item_id:int, body:InstitutionUpdate, db:Session=Depends(get_db)):
    x=db.scalar(select(Institution).where(Institution.id==item_id,verified_only()))
    if not x: raise HTTPException(404,"Учреждение не найдено")
    for k,v in body.model_dump(exclude_none=True).items(): setattr(x,k,v)
    db.commit(); return {"ok":True}
@app.post("/api/search")
async def search(body:SearchRequest, db:Session=Depends(get_db)):
    jobs=[]
    for locality in body.localities:
        task = f'Найди реально существующие учреждения: {", ".join(body.categories)}. Населённый пункт: {locality}, Московская область. Исключить: {", ".join(body.excluded_terms)}. Для каждого укажи официальное название, адрес точно как на странице, категорию, город и URL открытых первоисточников.'
        mode = settings_service.effective()['provider_mode']
        # Жёсткий серверный лимит: план направлений (география × категории)
        # обрезается по query_limit; рекомендации для модели сервером не
        # гарантируются и отдельным текстом помечены как рекомендация.
        task += (f' Жёсткий серверный лимит задания: не более {body.query_limit} '
                 f'поисковых направлений. Формат и полнота ответа модели — '
                 f'рекомендация, сервер её не гарантирует.')
        job=ResearchJob(provider=mode,task=task,requested_locality=locality,
                        status=job_states.QUEUED,kind='discovery',
                        query_limit=body.query_limit)
        db.add(job); db.flush()
        plan=[{'locality':locality,'category':cat} for cat in body.categories]
        truncated=False
        if len(plan) > body.query_limit:
            plan=plan[:body.query_limit]; truncated=True
        job.result={'search_plan':[{'id':i,'locality':d['locality'],
                                    'category':d['category'],'status':'pending'}
                                   for i,d in enumerate(plan)],
                    'plan_truncated':truncated,
                    'sample_completeness':'не доказана',
                    'discovery_volume_done':False}
        db.commit(); db.refresh(job); jobs.append(job.id)
    dispatch_due(BASE_DIR)
    return {'status':'запущено','job_ids':jobs}
    run=SearchRun(parameters=body.model_dump()); db.add(run); db.commit(); db.refresh(run); log=[]; found=0; errors=0
    for query in build_queries(body.localities,body.categories,body.excluded_terms):
        try:
            results=await discover(query,body.query_limit)
            for result in results:
                title=result["title"]
                if any(term.lower() in (title+result["text"]).lower() for term in body.excluded_terms): continue
                existing=db.scalar(select(Institution).where(Institution.website==result["url"]))
                if existing: continue
                item=Institution(name=title[:400],category=next((c for c in body.categories if c.lower() in (title+result['text']).lower()),body.categories[0]),locality=next((p for p in body.localities if p.lower() in (title+result['text']).lower()),None),website=result["url"],description=result["text"],research_status="ожидает исследования")
                db.add(item); db.flush(); db.add(Source(institution_id=item.id,url=result["url"],source_type="поисковая выдача",title=title,extracted_text=result["text"])); found+=1
                try:
                    text,emails,phones=await fetch_page(result["url"])
                    db.add(Source(institution_id=item.id,url=result["url"],source_type="страница учреждения",title=title,extracted_text=text)); item.checked_at=utcnow(); item.completeness=30
                    for email in emails[:3]: db.add(Contact(institution_id=item.id,email=email,source_url=result["url"],is_primary=True))
                    for phone in phones[:2]: db.add(Contact(institution_id=item.id,phone=phone,source_url=result["url"]))
                    kind,confidence=classify_instrument(text)
                    if kind: db.add(Instrument(institution_id=item.id,kind=kind,confidence=confidence,evidence_url=result["url"])); item.score=30; item.completeness=45
                except Exception as exc: log.append(f"Страница недоступна: {result['url']}: {type(exc).__name__}")
            db.commit()
        except Exception as exc: errors+=1; log.append(f"Запрос не выполнен: {query}: {type(exc).__name__}")
    run.status="completed"; run.finished_at=utcnow(); run.found_count=found; run.errors=errors; run.log="\n".join(log); db.commit()
    return {"run_id":run.id,"found":found,"errors":errors,"log":log}
@app.get("/api/search-runs")
def runs(db:Session=Depends(get_db)):
    return [{"id":x.id,"started_at":x.started_at.isoformat(),"status":x.status,"found_count":x.found_count,"errors":x.errors,"log":x.log} for x in db.scalars(select(SearchRun).order_by(SearchRun.id.desc())).all()]
@app.get("/api/export.xlsx")
def export_xlsx(db:Session=Depends(get_db)):
    if not db.scalar(select(func.count()).select_from(Institution).where(verified_only())):
        raise HTTPException(404, "Реестр пуст: нет данных для экспорта")
    book=Workbook(); sheet=book.active; sheet.title="Площадки"; sheet.append(["Название","Город","Категория","Адрес","Сайт","Контакты","Источники","Подтверждённый рейтинг","Полнота","Статус переговоров","Музыкальное мероприятие","Цитата"])
    def safe(value):
        return "'"+value if isinstance(value,str) and value.lstrip().startswith(('=','+','-','@')) else value
    for x in db.scalars(select(Institution).where(verified_only()).order_by(Institution.name)):
        scores=score_claims(db,x.id)
        # Экспорт: только подтверждённые контакты (Contact). confirmed_at
        # подтверждает ДАННЫЕ контакта, а не его принадлежность учреждению
        # (E8-03/P1-07): принадлежность показывается явно — общий контакт
        # головной организации/библиотечной системы помечается своей
        # принадлежностью, неустановленная — явной отметкой, чтобы контакт
        # не выглядел подтверждённым контактом конкретного филиала.
        # Неподтверждённые кандидаты в экспорт не попадают.
        contacts='; '.join(filter(None,[
            (c.phone or c.email) + (f' [{c.affiliation}]' if c.affiliation
                                    and c.affiliation != 'не установлено'
                                    else ' [принадлежность не подтверждена]')
            for c in x.contacts]))
        evidence_urls=db.scalars(select(SourceDocument.url).join(Evidence,Evidence.document_id==SourceDocument.id).join(ClaimEvidence,ClaimEvidence.evidence_id==Evidence.id).join(Claim,Claim.id==ClaimEvidence.claim_id).where(Claim.institution_id==x.id)).all()
        sources='; '.join(dict.fromkeys([s.url for s in x.sources]+list(evidence_urls)))
        music=db.scalar(select(Claim).where(Claim.institution_id==x.id,Claim.kind=='music_event',Claim.status=='подтверждено'))
        quotation=db.scalar(select(Evidence.quotation).join(ClaimEvidence,ClaimEvidence.evidence_id==Evidence.id).where(ClaimEvidence.claim_id==music.id,ClaimEvidence.relation=='подтверждает')) if music else None
        sheet.append([safe(v) for v in [x.name,x.locality,x.category,x.address,x.website,contacts,sources,scores['confirmed'],scores['completeness'],x.crm_status,'подтверждено' if music else 'не установлено',quotation]])
    data=BytesIO(); book.save(data); data.seek(0)
    return StreamingResponse(data,media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",headers={"Content-Disposition":"attachment; filename=concert-scout.xlsx"})
