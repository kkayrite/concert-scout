"""Durable research job execution.

A job is a row in SQLite. It is claimed atomically, runs one bounded batch,
persists any overflow, and either completes, partially completes with a
continuation job, waits for a provider, or is retried with exponential backoff
and jitter. Nothing is lost on a provider outage or an application restart.
"""
import asyncio
import random
import re
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select

from . import backlog, job_states, provenance, research_budget, research_context, settings_service
from .claims_service import add_concert_evidence, add_music_event_evidence, find_subject_anchor
from .database import SessionLocal
from .models import Institution
from .provider_errors import (AllProvidersUnavailable, ProviderUnavailable,
                              failure_reason)
from .provider_router import ResearchProvider
from .research_models import (CandidateDocument, CandidateInstitution,
                              CandidateJobLink, InstitutionCandidate,
                              ProviderCall, ResearchJob, SourceAttempt,
                              SourceDocument)
from .research_service import import_research, normalized
from .source_issues import record_failure, record_success
from .source_verification import identify_candidate, load_document, save_document
from .timeutil import utcnow, as_utc

_active: dict[int, asyncio.Task] = {}
_scheduler_task: asyncio.Task | None = None
MAX_ERROR_CHARS = 4000


def matching_catalog_links(content, candidate_name):
    return [link for label, link in content['links']
            if normalized(label) == normalized(candidate_name)
            and urlsplit(link).hostname == urlsplit(content['url']).hostname
            and link != content['url']][:3]


# ---------------------------------------------------------------------------
# Переиспользование сохранённых документов (диагностика живой приёмки:
# 11 из 40 загрузок были необоснованными повторными обращениями).
# ---------------------------------------------------------------------------

# Единый сетевой гейт загрузок документов: параллельные задачи не скачивают
# один и тот же ресурс одновременно — вторая задача ждёт, затем переиспользует
# сохранённый документ. Для локального однопользовательского приложения это
# отражает фактический последовательный режим загрузчика с паузами между
# запросами и исключает гонки при любом max_parallel_jobs.
_DOWNLOAD_GATE = asyncio.Lock()


def _reusable_document(session, url: str):
    """Ранее успешно загруженный ещё актуальный документ этого URL.

    Переиспользование не выполняет сетевых обращений и не расходует бюджет
    загрузок. Повторная загрузка допускается только при отсутствии сохранённого
    документа, истечении срока актуальности или предыдущей неуспешной
    загрузке (причину фиксирует вызывающая сторона через ``_reload_reason``).
    Идентичность документа (URL+checksum) отделена от его принадлежности
    учреждениям: связь с кандидатом создаётся отдельно (CandidateDocument).
    """
    age_hours = int(settings_service.effective().get('document_max_age_hours') or 0)
    if age_hours <= 0:
        return None
    docs = session.scalars(select(SourceDocument).where(
        SourceDocument.canonical_url == url,
        SourceDocument.load_status == 'загружен',
        SourceDocument.text.isnot(None))).all()
    docs = [d for d in docs if as_utc(d.fetched_at) is not None]
    if not docs:
        return None
    newest = max(docs, key=lambda d: as_utc(d.fetched_at))
    if utcnow() - as_utc(newest.fetched_at) > timedelta(hours=age_hours):
        return None  # устарел: перезагрузка с сохранением истории версий
    return newest


def _reload_reason(session, url: str) -> str | None:
    """Причина повторной загрузки для истории попыток (SourceAttempt)."""
    docs = session.scalars(select(SourceDocument).where(
        SourceDocument.canonical_url == url)).all()
    if any(d.load_status == 'загружен' for d in docs):
        return 'повторная загрузка: срок актуальности документа истёк'
    if docs:
        return 'повторная загрузка: предыдущая загрузка неуспешна'
    return None  # документ ранее не загружался — обычная первая загрузка


def _mark_reused(session, doc, candidate_id: int | None, job_id: int, message: str) -> None:
    """Фиксация переиспользования в истории attempts без сетевой операции."""
    if candidate_id is not None and not session.get(CandidateDocument,
                                                    (candidate_id, doc.id)):
        session.add(CandidateDocument(candidate_id=candidate_id, document_id=doc.id))
    session.add(SourceAttempt(document_id=doc.id, candidate_id=candidate_id,
                              job_id=job_id, status='переиспользован',
                              message=message[:1000]))


def _reuse_saved_document(job_id: int, candidate_id: int, document_id: int,
                          locality: str, identified: list[tuple]) -> None:
    """Привязать сохранённый документ к кандидату и идентифицировать
    учреждение без сети; результат попадает в общую выдачу как обычно."""
    with SessionLocal.begin() as session:
        candidate = session.get(InstitutionCandidate, candidate_id)
        doc = session.get(SourceDocument, document_id)
        if not candidate or doc is None:
            return
        _mark_reused(session, doc, candidate_id, job_id,
                     'актуальный сохранённый документ использован без повторной загрузки')
        institution = identify_candidate(session, candidate, doc, locality)
        if institution:
            identified.append((institution.id, institution.name,
                               institution.locality, candidate_id))


def _root_id(job: ResearchJob) -> int:
    return job.id if job.kind != 'backlog' else (job.parent_job_id or job.id)


def _result(job: ResearchJob) -> dict:
    return dict(job.result or {})


def _backoff(settings: dict, attempt: int, retry_after: float | None = None) -> float:
    base = settings['retry_base_seconds']
    cap = settings['retry_max_seconds']
    delay = min(base * (2 ** max(0, attempt - 1)), cap)
    jitter = settings['retry_jitter']
    delay *= 1 + random.uniform(-jitter, jitter)
    if retry_after:
        delay = max(delay, retry_after)
    return max(1.0, delay)


def recover_interrupted() -> int:
    """Normalize old states and requeue jobs that were running at shutdown."""
    recovered = 0
    with SessionLocal.begin() as session:
        for job in session.scalars(select(ResearchJob)).all():
            canonical = job_states.normalize(job.status)
            if job.status != canonical:
                # Old "ожидает проверки источников" rows already imported their
                # results; keep them terminal instead of repeating discovery.
                if job.status == 'ожидает проверки источников':
                    canonical = job_states.PARTIALLY_COMPLETED
                job.status = canonical
            if job.status == job_states.RUNNING:
                job.status = job_states.QUEUED
                job.error = 'Возобновлено после перезапуска'
                job.next_attempt_at = utcnow()
                job.updated_at = utcnow()
                recovered += 1
    return recovered


def _capture(session, job_id: int, provider: ResearchProvider) -> ProviderCall:
    return provenance.create_call(
        session, job_id=job_id, kind=provider.last_kind or 'research',
        provider=provider.last_provider or 'unknown',
        model=provider.last_model or 'unknown',
        prompt_version=provider.last_prompt_version,
        schema=provider.last_schema_version,
        raw_response=provider.last_raw,
        validated=provider.last_validated,
        validation_result=provider.last_validation_result,
        validation_error=provider.last_validation_error)


def _record_failed_calls(session, job_id: int, provider) -> None:
    """Persist the failed endpoint attempts of the last router call.

    Honest provider statistics need failures too, not only successes: one job
    run may fail on some endpoints and succeed (or wait) through others.
    """
    for attempt in getattr(provider, 'last_attempt_failures', None) or []:
        provenance.create_call(
            session, job_id=job_id, kind=attempt.get('kind') or 'research',
            provider=attempt.get('provider') or 'unknown',
            model=attempt.get('model') or 'unknown',
            prompt_version=attempt.get('prompt_version'), schema=attempt.get('schema_version'),
            raw_response=attempt.get('raw_response'),
            validated=False, validation_result='rejected', status='error',
            validation_error=attempt.get('validation_error'),
            error_reason=attempt.get('reason'),
            retry_after_seconds=attempt.get('retry_after'),
            followup_provider=attempt.get('followup_provider'))


def _remember(job: ResearchJob, **values) -> None:
    result = _result(job)
    result.update(values)
    job.result = result


def _reserve_fallback(root: int, operation: str) -> None:
    with SessionLocal.begin() as session:
        research_budget.reserve(session, root, operation)


def _add_identified(result: dict, institution_id: int, name: str, locality: str,
                    candidate_id: int) -> dict:
    entries = list(result.get('identified', []))
    if all(item['institution_id'] != institution_id for item in entries):
        entries.append({'institution_id': institution_id, 'name': name,
                        'locality': locality, 'candidate_id': candidate_id})
    result['identified'] = entries
    return result


async def _load_candidate_source(job_id: int, candidate_id: int, url: str,
                                 root: int, locality: str,
                                 identified: list[tuple]) -> tuple[str, str | None, dict | None]:
    """Одна загрузка источника кандидата под сетевым гейтом.

    Возвращает ``(status, message, content)``:
    - ``reused``/``downloaded`` — успех; ``content`` только при реальной загрузке;
    - ``exhausted`` — бюджет исчерпан, операция не состоялась;
    - ``failed`` — ошибка загрузки (фиксируется в истории попыток).
    Гейт захватывается ровно один раз: вложенные ссылки каталога загружаются
    отдельными вызовами этой же функции, без вложенного захвата.
    """
    async with _DOWNLOAD_GATE:
        # Переиспользование проверяется под гейтом: параллельная задача могла
        # сохранить документ между проверкой и загрузкой. Идентификатор
        # снимается в той же транзакции: объект ORM не живёт за её пределами.
        with SessionLocal.begin() as session:
            reusable = _reusable_document(session, url)
            reusable_id = reusable.id if reusable is not None else None
        if reusable_id is not None:
            _reuse_saved_document(job_id, candidate_id, reusable_id, locality,
                                  identified)
            return 'reused', None, None
        # Централизованный бюджет: резерв на КАЖДЫЙ загружаемый источник
        # (включая вложенные ссылки), атомарная проверка и резервирование.
        try:
            with SessionLocal.begin() as session:
                research_budget.reserve(session, root, 'document_load')
        except research_budget.BudgetExhausted as exc:
            return ('exhausted',
                    f'{url}: {exc}; загрузка пропущена, кандидат останется в очереди',
                    None)
        with SessionLocal() as session:
            note = _reload_reason(session, url)
        try:
            await asyncio.sleep(1)
            content = await load_document(url)
            with SessionLocal.begin() as session:
                candidate = session.get(InstitutionCandidate, candidate_id)
                doc = save_document(session, candidate, content)
                record_success(session, doc, candidate_id, job_id, note=note)
                institution = identify_candidate(session, candidate, doc, locality)
                if institution:
                    identified.append((institution.id, institution.name,
                                       institution.locality, candidate_id))
            return 'downloaded', None, content
        except Exception as exc:
            with SessionLocal.begin() as session:
                record_failure(session, candidate_id, job_id, url, exc)
            return 'failed', f'{url}: {type(exc).__name__}: {exc}', None


async def _process_candidate(job_id: int, candidate_id: int) -> tuple[list[tuple], list[str]]:
    """Load sources of one candidate. Network work is idempotent and bounded.

    Сохранённый актуальный документ того же URL переиспользуется без сети и
    без расхода бюджета загрузок; параллельные обращения к одному URL
    сериализуются общим гейтом, повторная загрузка допускается только по
    основаниям из ``_reload_reason`` и фиксируется в истории попыток.
    """
    with SessionLocal() as session:
        candidate = session.get(InstitutionCandidate, candidate_id)
        if not candidate:
            return [], [f'кандидат {candidate_id} не найден']
        root = _root_id_of(session, job_id)
        locality = session.get(ResearchJob, job_id).requested_locality
        name = candidate.name
        urls = list(dict.fromkeys(session.scalars(
            select(SourceDocument.url).join(
                CandidateDocument, CandidateDocument.document_id == SourceDocument.id
            ).where(CandidateDocument.candidate_id == candidate_id)).all()))
        attempted = set(session.scalars(select(SourceDocument.url).join(
            SourceAttempt, SourceAttempt.document_id == SourceDocument.id
        ).where(SourceAttempt.candidate_id == candidate_id)).all())
        urls = [url for url in urls if url not in attempted]
    identified: list[tuple] = []
    failures: list[str] = []
    for url in urls:
        before = len(identified)
        status, message, content = await _load_candidate_source(
            job_id, candidate_id, url, root, locality, identified)
        if message:
            failures.append(message)
        if status == 'exhausted':
            break
        if status != 'downloaded' or content is None or len(identified) > before:
            continue
        # Учреждение не идентифицировано: страница может быть каталогом
        # со ссылкой на само учреждение — проверить вложенные ссылки.
        for link in matching_catalog_links(content, name):
            link_status, link_message, _ = await _load_candidate_source(
                job_id, candidate_id, link, root, locality, identified)
            if link_message:
                failures.append(link_message)
            if link_status == 'exhausted':
                break
    with SessionLocal.begin() as session:
        candidate = session.get(InstitutionCandidate, candidate_id)
        if candidate:
            candidate.processing_status = 'обработано'
            candidate.processed_at = utcnow()
    return identified, failures


def _event_prompt(name: str, locality: str) -> str:
    return ('Найди публикации о состоявшихся концертах конкретно в учреждении ' + name +
            ', ' + locality +
            '. Верни URL источника и точную непрерывную цитату из страницы, где вместе '
            'указаны учреждение, город и проведённый концерт. '
            'Ищи также отчёты об итогах мероприятий, библиотечных акций и концертах '
            'учащихся музыкальной школы. subject_anchor: отличительная часть названия '
            'учреждения из цитаты, не менее шести букв. Анонсы будущих событий не включай.')


async def _process_event(job_id: int, payload: dict, institution_id: int,
                         candidate_id: int | None, call: ProviderCall | None) -> None:
    quotation = payload.get('quotation') or ''
    anchor = payload.get('subject_anchor') or ''
    url = payload.get('url') or ''
    async with _DOWNLOAD_GATE:
        # Сохранённый актуальный документ источника мероприятия
        # переиспользуется без сети и без расхода бюджета загрузок.
        reusable_id = None
        note = None
        content = None
        with SessionLocal.begin() as session:
            reusable = _reusable_document(session, url)
            reusable_id = reusable.id if reusable is not None else None
        if reusable_id is None:
            # Централизованный бюджет: загрузка источника мероприятия проходит
            # через тот же механизм резервирования, что и загрузка кандидатов.
            with SessionLocal.begin() as session:
                research_budget.reserve(session, _root_id_of(session, job_id),
                                        'document_load')
            with SessionLocal() as session:
                note = _reload_reason(session, url)
            await asyncio.sleep(1)
            content = await load_document(url)
    with SessionLocal.begin() as session:
        candidate = session.get(InstitutionCandidate, candidate_id) if candidate_id else None
        institution = session.get(Institution, institution_id)
        if not institution:
            raise ValueError('Учреждение не найдено')
        doc = None
        if reusable_id is not None:
            doc = session.get(SourceDocument, reusable_id)
            if doc is None:
                raise ValueError('Сохранённый документ недоступен')
            _mark_reused(session, doc, candidate_id, job_id,
                         'актуальный сохранённый документ источника мероприятия '
                         'использован без повторной загрузки')
        else:
            doc = save_document(session, candidate, content) if candidate else None
            if doc is None:
                doc = session.scalar(select(SourceDocument).where(
                    SourceDocument.canonical_url == content['url'],
                    SourceDocument.checksum == content['checksum']))
            if doc is None:
                raise ValueError('Источник не сохранён')
            record_success(session, doc, candidate_id, job_id, note=note)
        passages = [quotation] + re.split(r'(?<=[.!?])\s+', doc.text or '')
        for passage in passages:
            try:
                found = find_subject_anchor(institution.name, passage) or anchor
                add_concert_evidence(session, institution, doc, passage.strip(), found,
                                     job_id=job_id, call=call)
                return
            except ValueError:
                try:
                    add_music_event_evidence(session, institution, doc, passage.strip())
                    return
                except ValueError:
                    continue
    raise ValueError('Не найдено точное подтверждение концерта в публикации')


async def _drain_candidates(provider: ResearchProvider, job_id: int, root: int,
                            slots: int, result: dict, failures: list[str]) -> int:
    used = 0
    with SessionLocal.begin() as session:
        rows = backlog.pending(session, root, 'candidate', slots)
        row_ids = [(row.id, row.candidate_id) for row in rows]
    for row_id, candidate_id in row_ids:
        if not _candidates_may_run(root):
            # Приоритет содержательного исследования: строки очереди
            # остаются pending и будут обработаны продолжением.
            break
        with SessionLocal.begin() as session:
            row = session.get(backlog.ResearchBacklog, row_id)
            if candidate_id is None:
                if row:
                    backlog.mark_processed(session, row, 'пустая запись очереди')
                continue
        identified, problems = await _process_candidate(job_id, candidate_id)
        failures.extend(problems)
        with SessionLocal.begin() as session:
            job = session.get(ResearchJob, job_id)
            job.processed_count = (job.processed_count or 0) + 1
            if identified:
                _write_identified_tree(session, job, identified)
            row = session.get(backlog.ResearchBacklog, row_id)
            if row:
                backlog.mark_processed(session, row, '; '.join(problems) if problems else None)
        used += 1
    return used


async def _drain_events(provider: ResearchProvider, job_id: int, root: int,
                        slots: int, failures: list[str]) -> int:
    used = 0
    with SessionLocal.begin() as session:
        rows = backlog.pending(session, root, 'event', slots)
        row_ids = [(row.id, row.institution_id, row.candidate_id, dict(row.payload or {}))
                   for row in rows]
    for row_id, institution_id, candidate_id, payload in row_ids:
        call = None
        call_id = payload.get('call_id')
        if call_id:
            with SessionLocal() as session:
                call = provenance.call_view(session.get(ProviderCall, call_id))
        try:
            await _process_event(job_id, payload, institution_id, candidate_id, call)
            error = None
        except Exception as exc:
            error = f'{payload.get("url")}: {type(exc).__name__}: {exc}'
            failures.append(error)
            with SessionLocal.begin() as session:
                record_failure(session, candidate_id, job_id, str(payload.get('url')), exc)
        with SessionLocal.begin() as session:
            row = session.get(backlog.ResearchBacklog, row_id)
            backlog.mark_processed(session, row, error)
        used += 1
    return used


def _root_job_ids(session, root: int) -> list[int]:
    ids = [root]
    ids += [j.id for j in session.scalars(select(ResearchJob).where(
        ResearchJob.parent_job_id == root)).all()]
    return ids


def _root_id_of(session, job_id: int) -> int:
    job = session.get(ResearchJob, job_id)
    return _root_id(job) if job else job_id


def _known_names(session, root: int) -> list[str]:
    """Ранее обнаруженные учреждения/кандидаты дерева заданий: последующие
    направления исследования используют их и не перепроверяют."""
    ids = _root_job_ids(session, root)
    cand_ids = list(session.scalars(select(CandidateJobLink.candidate_id).where(
        CandidateJobLink.job_id.in_(ids))).all())
    names = list(session.scalars(select(InstitutionCandidate.name).where(
        InstitutionCandidate.id.in_(cand_ids or [0]))).all())
    inst_ids = list(session.scalars(select(CandidateInstitution.institution_id).where(
        CandidateInstitution.candidate_id.in_(cand_ids or [0]))).all())
    names += list(session.scalars(select(Institution.name).where(
        Institution.id.in_(inst_ids or [0]))).all())
    return list(dict.fromkeys(names))


def _mark_direction_done(session, job_id: int, direction_id: int) -> None:
    job = session.get(ResearchJob, job_id)
    current = _result(job)
    plan = current.get('search_plan') or []
    for direction in plan:
        if direction.get('id') == direction_id:
            direction['status'] = 'done'
    _remember(job, search_plan=plan)


_DIRECTION_FORMULATIONS = (
    '',
    ' Альтернативные формулировки запроса: синонимы, официальное название, '
    'сайт учреждения.',
    ' Иные источники: каталоги и агрегаторы, официальные страницы и '
    'соцсети учреждения.',
)


async def _discover(provider: ResearchProvider, job_id: int, root: int, batch: int,
                    result: dict, failures: list[str]) -> int:
    """Управляемое продолжение discovery (ADR-022): план направлений с
    независимым состоянием и чекпоинтами; итерации внутри направления
    (альтернативные формулировки, ранее обнаруженные результаты);
    централизованный бюджет вызовов; критерии остановки: итерации,
    «нет новых результатов», исчерпание бюджета, отмена, недоступность
    провайдера. Признак полного завершения discovery ставится только
    когда все направления плана закрыты; полнота выборки не заявляется."""
    used = 0
    discovered_total = 0
    settings = settings_service.effective()
    directions = list(result.get('search_plan') or [])
    if not directions:
        # Legacy-путь без плана: один вызов на задание (поведение сохранено);
        # итерации внутри направления применяются к плановым направлениям.
        directions = [{'id': 0, 'locality': None, 'category': None,
                       'status': 'pending'}]
        with SessionLocal.begin() as session:
            _remember(session.get(ResearchJob, job_id), search_plan=directions,
                      legacy_discovery=True)
        max_iter = 1
        stale_limit = 1
    else:
        max_iter = 1 if result.get('legacy_discovery') else int(settings.get('direction_max_iterations') or 3)
        stale_limit = 1 if result.get('legacy_discovery') else int(settings.get('direction_stale_iterations') or 2)
    for direction in directions:
        if direction.get('status') == 'done':
            continue
        seen_names: set[str] = set(direction.get('seen_names') or [])
        iterations = int(direction.get('iterations') or 0)
        stale = int(direction.get('stale') or 0)
        reason = 'iterations_exhausted'
        limit_reached = False
        while iterations < max_iter:
            with SessionLocal() as session:
                job_row = session.get(ResearchJob, job_id)
                if job_row.status == job_states.CANCELLED:
                    reason = 'cancelled'
                    break
                task = job_row.task
                context = research_context.build_research_context(session, job_row)
                known = _known_names(session, root)
            scope = ''
            if direction.get('locality'):
                scope = (f' Направление поиска {direction["id"] + 1}: населённый пункт '
                         f'{direction["locality"]}, категория {direction["category"]}.')
            known_line = (' Ранее обнаружены: ' + ', '.join(known)
                          + '. Для неподтверждённых учреждений ищи независимые'
                            ' альтернативные источники, если прежние недоступны;'
                            ' повтори точное название, адрес и новый URL.') if known else ''
            prompt = research_context.compose_prompt(
                task + scope + _DIRECTION_FORMULATIONS[min(iterations, 2)] + known_line,
                context)
            try:
                with SessionLocal.begin() as s:
                    research_budget.reserve(s, root, 'provider_call')
            except research_budget.BudgetExhausted:
                with SessionLocal.begin() as s:
                    _remember(s.get(ResearchJob, job_id),
                              research_limit_reached=True)
                reason = 'budget_exhausted'
                limit_reached = True
                break
            try:
                provider.fallback_reserve = lambda: _reserve_fallback(root, 'provider_call')
                response = await provider.research(prompt)
            except research_budget.BudgetExhausted:
                with SessionLocal.begin() as s:
                    _record_failed_calls(s, job_id, provider)
                    _remember(s.get(ResearchJob, job_id), research_limit_reached=True)
                reason = 'budget_exhausted'
                limit_reached = True
                break
            except AllProvidersUnavailable:
                if not getattr(provider, 'last_attempt_started', False):
                    with SessionLocal.begin() as s:
                        research_budget.release(s, root, 'provider_call')
                raise
            iterations += 1
            new_count = sum(1 for item in response.institutions
                            if item.name not in seen_names)
            seen_names.update(item.name for item in response.institutions)
            stale = stale + 1 if new_count == 0 else 0
            with SessionLocal.begin() as session:
                job = session.get(ResearchJob, job_id)
                call = _capture(session, job_id, provider)
                _record_failed_calls(session, job_id, provider)
                immediate, deferred = import_research(session, job, response,
                                                      call=call, batch_size=batch)
                discovered_total += len(response.institutions)
                _note_provider(job, provider)
                current = _result(job)
                plan = current.get('search_plan') or []
                # Копии записей: мутация JSON-колонки in-place не детектируется
                # SQLAlchemy (старое и новое значение равны) — переприсваиваем
                # новую структуру, иначе изменение не попадёт в транзакцию.
                new_plan = [dict(d) for d in plan]
                for d in new_plan:
                    if d.get('id') == direction['id']:
                        d['iterations'] = iterations
                        d['last_call_id'] = call.id
                        d['stale'] = stale
                        d['seen_names'] = sorted(seen_names)
                _remember(job, search_plan=new_plan, deferred=len(deferred),
                          discovery_call_id=call.id)
            used += 1
            # Чередование этапов: пока бюджет загрузок близок к резерву,
            # а содержательная работа ещё не выполнена, партия кандидатов
            # откладывается в очередь — исследование уже найденных учреждений
            # имеет приоритет перед бесконтрольным расширением выборки.
            postponed: list[int] = []
            for candidate_id in immediate:
                if not _candidates_may_run(root):
                    postponed.append(candidate_id)
                    continue
                identified, problems = await _process_candidate(job_id, candidate_id)
                failures.extend(problems)
                with SessionLocal.begin() as session:
                    job = session.get(ResearchJob, job_id)
                    job.processed_count = (job.processed_count or 0) + 1
                    if identified:
                        _write_identified_tree(session, job, identified)
                used += 1
            if postponed:
                with SessionLocal.begin() as session:
                    for candidate_id in postponed:
                        backlog.enqueue(
                            session, root_job_id=root, parent_job_id=job_id,
                            kind='candidate',
                            dedupe_key=f'candidate:{candidate_id}',
                            candidate_id=candidate_id)
                    _remember(session.get(ResearchJob, job_id),
                              deferred_immediate=len(postponed))
            if stale >= stale_limit:
                reason = 'stale_no_new_results'
                break
        with SessionLocal.begin() as session:
            job = session.get(ResearchJob, job_id)
            current = _result(job)
            plan = current.get('search_plan') or []
            new_plan = [dict(d) for d in plan]
            for d in new_plan:
                if d.get('id') == direction['id']:
                    d['status'] = 'done'
                    d['reason'] = reason
                    d['iterations'] = iterations
            _remember(job, search_plan=new_plan)
    with SessionLocal.begin() as session:
        job = session.get(ResearchJob, job_id)
        current = _result(job)
        plan = current.get('search_plan') or []
        all_done = bool(plan) and all(d.get('status') == 'done' for d in plan)
        limit_reached = bool(current.get('research_limit_reached'))
        _remember(job, discovery_done=all_done,
                  discovery_volume_done=all_done and not limit_reached,
                  sample_completeness='не доказана')
    return used


async def _research_events(provider: ResearchProvider, job_id: int, root: int,
                           entries: list[dict], events_done: set[int], slots: int,
                           result: dict, failures: list[str]) -> int:
    used = 0
    for entry in entries:
        if slots - used <= 0:
            break
        institution_id = entry['institution_id']
        if institution_id in events_done:
            continue
        # Централизованный бюджет: вызов исследования мероприятий резервируется
        # до вызова провайдера (единый механизм для всех путей вызова).
        try:
            with SessionLocal.begin() as session:
                research_budget.reserve(session, root, 'event_call')
        except research_budget.BudgetExhausted as exc:
            with SessionLocal.begin() as session:
                _record_failed_calls(session, job_id, provider)
            failures.append(f'events: {exc}')
            break
        try:
            provider.fallback_reserve = lambda: _reserve_fallback(root, 'event_call')
            response = await provider.research_events(_event_prompt(entry['name'], entry['locality']))
        except research_budget.BudgetExhausted as exc:
            failures.append(f'events: {exc}')
            break
        except AllProvidersUnavailable:
            if not getattr(provider, 'last_attempt_started', False):
                with SessionLocal.begin() as session:
                    research_budget.release(session, root, 'event_call')
            raise
        with SessionLocal.begin() as session:
            job = session.get(ResearchJob, job_id)
            call = _capture(session, job_id, provider)
            _record_failed_calls(session, job_id, provider)
            call = provenance.call_view(call)
            current = _result(job)
            immediate = response.events[:max(0, slots - used)]
            overflow = response.events[len(immediate):]
            for event in overflow:
                data = event.model_dump(mode='json')
                data['call_id'] = call.id
                backlog.enqueue(
                    session, root_job_id=root, parent_job_id=job_id, kind='event',
                    dedupe_key=f'event:{data["url"]}:{normalized(data.get("subject_anchor", ""))}',
                    institution_id=institution_id, payload=data)
            current.setdefault('events_done', [])
            if institution_id not in current['events_done']:
                current['events_done'].append(institution_id)
            _remember(job, events_done=current['events_done'],
                      events_call_id=call.id)
            _note_provider(job, provider)
            # Состояние дерева: отметка видна корневому заданию и
            # последующим продолжениям (нет повторных вызовов и дублей).
            _add_events_done_tree(session, job, institution_id)
        for event in immediate:
            try:
                await _process_event(job_id, event.model_dump(mode='json'), institution_id,
                                     entry.get('candidate_id'), call)
            except Exception as exc:
                message = f'{event.url}: {type(exc).__name__}: {exc}'
                failures.append(message)
                with SessionLocal.begin() as session:
                    record_failure(session, entry.get('candidate_id'), job_id,
                                   str(event.url), exc, 'анализ')
            used += 1
    return used


def _pending_counts(root: int) -> tuple[int, int]:
    with SessionLocal() as session:
        return (backlog.pending_count(session, root, 'candidate'),
                backlog.pending_count(session, root, 'event'))


def pending_work(root: int) -> tuple[int, int]:
    """Публичная обёртка: число.pending-задач очереди дерева (кандидаты,
    события). Используется маршрутом /continue для решения: продолжает ли
    существующий цикл работу или требуется новый цикл."""
    return _pending_counts(root)


def old_cycle_can_continue(root: int) -> bool:
    """Можно ли существующему исследовательскому циклу продолжаться в
    рамках выделенных ресурсов (E8-02/P1-06).

    Частичное завершение вследствие исчерпания бюджетов означает, что цикл
    в выделенных ресурсах продолжаться не может: намеренный новый запрос
    должен получить связанный цикл с НОВЫМ бюджетом. Исторические счётчики
    бюджетов не сбрасываются ни при продолжении, ни при новом цикле;
    накопленные документы/утверждения/доказательства/контрольные точки
    сохраняются в обоих случаях."""
    settings = settings_service.effective()
    with SessionLocal() as session:
        snap = research_budget.snapshot(session, root)
    doc_limit = int(settings.get('max_documents_per_job') or 0)
    ev_limit = int(settings.get('max_event_calls_per_job') or 0)
    doc_left = (doc_limit - snap['document_loads']) if doc_limit > 0 else 1
    ev_left = (ev_limit - snap['event_calls']) if ev_limit > 0 else 1
    return doc_left > 0 or ev_left > 0


# ---------------------------------------------------------------------------
# Преемственность заданий и чередование этапов (P0 после живой приёмки).
# Состояние дерева (identified/events_done) принадлежит корневому заданию:
# дочернее задание continuation читает результаты корневого исследования, а
# не собственный пустой контекст, и не начинает выполненные этапы заново.
# ---------------------------------------------------------------------------

def _tree_owner(session, job):
    """Задание-владелец разделяемого состояния дерева заданий."""
    if job is None:
        return None
    if job.kind == 'backlog' and job.parent_job_id:
        root = session.get(ResearchJob, job.parent_job_id)
        if root is not None:
            return root
    return job


def _write_identified_tree(session, job, entries: list[tuple]) -> None:
    """Идентифицированные учреждения — в результат текущего задания и в
    состояние корня дерева (без дублей; существующие связи заданий не
    копируют данные, а используют общие записи)."""
    owner = _tree_owner(session, job)
    targets = [job] if owner is None or owner.id == job.id else [job, owner]
    for target in targets:
        result = _result(target)
        changed = False
        for institution_id, name, locality, candidate_id in entries:
            if any(item['institution_id'] == institution_id
                   for item in result.get('identified', [])):
                continue
            result = _add_identified(result, institution_id, name, locality,
                                     candidate_id)
            changed = True
        if changed:
            target.result = result
            target.updated_at = utcnow()


def _add_events_done_tree(session, job, institution_id: int) -> None:
    """Отметка выполненного направления мероприятий в состоянии дерева."""
    owner = _tree_owner(session, job)
    targets = [job] if owner is None or owner.id == job.id else [job, owner]
    for target in targets:
        result = _result(target)
        done = list(result.get('events_done', []))
        if institution_id not in done:
            done.append(institution_id)
            result['events_done'] = done
            target.result = result
            target.updated_at = utcnow()


def _document_reserve(limit: int) -> int:
    reserve = int(settings_service.effective().get('document_research_reserve') or 0)
    return max(0, min(reserve, limit // 2)) if limit > 0 else 0


def _documents_left(root: int) -> int | None:
    settings = settings_service.effective()
    limit = int(settings.get('max_documents_per_job') or 0)
    if limit <= 0:
        return None
    with SessionLocal() as session:
        return limit - research_budget.snapshot(session, root)['document_loads']


def _substantive_work_pending(root: int) -> bool:
    """Есть ли незавершённая содержательная работа (исследование мероприятий
    уже обнаруженных учреждений), для которой резервируется часть бюджета."""
    with SessionLocal() as session:
        if backlog.pending_count(session, root, 'event') > 0:
            return True
        owner = _tree_owner(session, session.get(ResearchJob, root))
        result = _result(owner) if owner is not None else {}
        done = set(result.get('events_done', []))
        unfinished = [entry for entry in (result.get('identified') or [])
                      if entry.get('institution_id') not in done]
        if not unfinished:
            return False
        settings = settings_service.effective()
        ev_limit = int(settings.get('max_event_calls_per_job') or 0)
        snap = research_budget.snapshot(session, root)
        if ev_limit > 0 and snap['event_calls'] >= ev_limit:
            return False
        return True


def _candidates_may_run(root: int) -> bool:
    """Чередование этапов: discovery и идентификация не расходуют весь бюджет
    загрузок, пока есть незавершённая содержательная работа; когда её нет —
    ограничений нет (резерв не блокирует прогресс)."""
    left = _documents_left(root)
    if left is None:
        return True
    settings = settings_service.effective()
    limit = int(settings.get('max_documents_per_job') or 0)
    if left > _document_reserve(limit):
        return True
    return not _substantive_work_pending(root)


def _create_continuation(root: int, current_job_id: int, provider_name: str,
                         model: str | None, task: str, locality: str) -> int | None:
    with SessionLocal.begin() as session:
        existing = session.scalar(select(ResearchJob).where(
            ResearchJob.parent_job_id == root,
            ResearchJob.kind == 'backlog',
            ResearchJob.id != current_job_id,
            ResearchJob.status.in_(tuple(job_states.DISPATCHABLE) + (job_states.RUNNING,))
        ).order_by(ResearchJob.id.desc()))
        if existing:
            return existing.id
        child = ResearchJob(
            provider=provider_name or 'codex', model=model, task=task,
            requested_locality=locality, status=job_states.QUEUED,
            kind='backlog', parent_job_id=root, attempt_count=0,
            next_attempt_at=utcnow())
        session.add(child)
        session.flush()
        return child.id


async def execute_job(job_id: int, workdir: Path):
    failures: list[str] = []
    root = job_id
    provider = None
    try:
        with SessionLocal.begin() as session:
            job = session.get(ResearchJob, job_id)
            if not job or job.status not in job_states.DISPATCHABLE:
                return
            job.status = job_states.RUNNING
            # Фактическая попытка выполнения (не технические повторы и не
            # ожидание квоты/провайдера — они считаются отдельно).
            job.attempt_count = (job.attempt_count or 0) + 1
            job.updated_at = utcnow()
            kind = job.kind
            task = job.task
            locality = job.requested_locality
            provider_name = job.provider
            model = job.model
            root = _root_id(job)
            result = _result(job)
        settings = settings_service.effective()
        batch = settings['batch_size']
        provider = ResearchProvider(workdir)
        used = 0

        if kind != 'backlog' and not result.get('discovery_done'):
            used += await _discover(provider, job_id, root, batch, result, failures)
            with SessionLocal() as session:
                result = _result(session.get(ResearchJob, job_id))

        used += await _drain_candidates(provider, job_id, root, max(0, batch - used),
                                        result, failures)

        with SessionLocal() as session:
            # Состояние дерева заданий: дочернее задание continuation
            # видит учреждения и выполненные направления корневого
            # исследования, а не собственный пустой контекст.
            owner = _tree_owner(session, session.get(ResearchJob, job_id))
            done = set(_result(owner).get('events_done', [])) if owner else set()
            entries = list(_result(owner).get('identified', [])) if owner else []
        if entries:
            # Содержательный этап — собственная партия: его ограничивают
            # бюджеты event_call/document_load, а не остаток batch после
            # discovery-шагов (иначе исследования мероприятий не начинались).
            used += await _research_events(provider, job_id, root, entries, done,
                                           batch, result, failures)

        used += await _drain_events(provider, job_id, root, max(0, batch - used), failures)

        candidate_pending, event_pending = _pending_counts(root)
        with SessionLocal() as session:
            current = session.get(ResearchJob, job_id)
            owner = _tree_owner(session, current) or current
            owner_result = _result(owner)
            unfinished = [entry for entry in owner_result.get('identified', [])
                          if entry['institution_id'] not in
                          set(owner_result.get('events_done', []))]
        needs_more = candidate_pending > 0 or event_pending > 0 or bool(unfinished)
        if needs_more:
            child_id = _create_continuation(root, job_id, provider_name or 'codex',
                                            model, task, locality)
            with SessionLocal.begin() as session:
                job = session.get(ResearchJob, job_id)
                job.status = job_states.PARTIALLY_COMPLETED
                if provider:
                    _note_provider(job, provider)
                job.error = ('Остаток перенесён в очередь; продолжение — задание '
                             f'#{child_id}.' + ('\n' + '\n'.join(failures)[-MAX_ERROR_CHARS:]
                                                if failures else ''))
                job.updated_at = utcnow()
        else:
            with SessionLocal.begin() as session:
                job = session.get(ResearchJob, job_id)
                if provider:
                    _note_provider(job, provider)
                job.error = '\n'.join(failures)[-MAX_ERROR_CHARS:] if failures else None
                job.status = (job_states.PARTIALLY_COMPLETED if failures
                              else job_states.COMPLETED)
                job.updated_at = utcnow()
    except asyncio.CancelledError:
        with SessionLocal.begin() as session:
            job = session.get(ResearchJob, job_id)
            if job and job.status in (job_states.QUEUED, job_states.RUNNING, *job_states.WAITING):
                job.status = job_states.CANCELLED
                job.updated_at = utcnow()
        raise
    except AllProvidersUnavailable as exc:
        if provider is not None:
            with SessionLocal.begin() as session:
                _record_failed_calls(session, job_id, provider)
        _park(job_id, exc)
    except ProviderUnavailable as exc:
        if provider is not None:
            with SessionLocal.begin() as session:
                _record_failed_calls(session, job_id, provider)
        _park(job_id, AllProvidersUnavailable(
            str(exc), failure_reason(exc), getattr(exc, 'retry_after', None)))
    except Exception as exc:
        _retry_or_fail(job_id, exc)
    finally:
        _active.pop(job_id, None)


def _park(job_id: int, exc: AllProvidersUnavailable) -> None:
    """Park a job while providers are unavailable, WITHOUT burning the retry budget.

    Exhausted quota and provider unavailability are temporary resource states.
    The job stays in WAITING_QUOTA / WAITING_PROVIDER and resumes automatically
    when the allowed moment passes (including after a restart). It never moves
    to FAILED because of waiting duration or the number of availability checks;
    manual cancel and pause remain available. Quota waits count separately
    (``quota_waits``) and use a capped exponential backoff honouring Retry-After,
    so there is no aggressive infinite polling.
    """
    settings = settings_service.effective()
    with SessionLocal.begin() as session:
        job = session.get(ResearchJob, job_id)
        if not job:
            return
        reason = getattr(exc, 'reason', 'provider')
        retry_after = max(0.0, exc.retry_after or 0)
        if reason == 'quota':
            job.quota_waits = (job.quota_waits or 0) + 1
            exponent = min((job.quota_waits or 1) - 1, 16)
            delay = min(settings['retry_base_seconds'] * 2 ** exponent,
                        settings['retry_max_seconds'])
            delay = max(delay, retry_after)
            job.status = job_states.WAITING_QUOTA
            job.error = (f'Ожидание восстановления лимита '
                         f'(цикл {job.quota_waits}): {exc}')[-MAX_ERROR_CHARS:]
        else:
            # Temporary unavailability, unusable model answers, or no enabled
            # providers at all: wait for the earliest allowed moment, floored
            # by the retry base so the scheduler stays idle between checks.
            delay = max(retry_after,
                        min(settings['retry_base_seconds'],
                            settings['retry_max_seconds']))
            job.status = job_states.WAITING_PROVIDER
            job.error = f'Ожидание доступного провайдера: {exc}'[-MAX_ERROR_CHARS:]
        job.next_attempt_at = utcnow() + timedelta(seconds=delay)
        job.updated_at = utcnow()


# Programming defects do not disappear on retry — fail the job immediately.
PERMANENT_ERRORS = (TypeError, AttributeError, NameError, UnboundLocalError,
                    ImportError, SyntaxError, NotImplementedError)


def _retry_or_fail(job_id: int, exc: Exception) -> None:
    """Technical retries with a bounded budget; permanent defects fail at once.

    Only transient execution errors and data-validation errors consume
    ``technical_retries``. Quota waits and provider unavailability are parked
    elsewhere (_park) and do not touch this budget.
    """
    settings = settings_service.effective()
    with SessionLocal.begin() as session:
        job = session.get(ResearchJob, job_id)
        if not job:
            return
        if isinstance(exc, PERMANENT_ERRORS):
            job.status = job_states.FAILED
            job.error = (f'Неисправимая ошибка задания: {type(exc).__name__}: '
                         f'{exc}')[-MAX_ERROR_CHARS:]
            job.updated_at = utcnow()
            return
        job.technical_retries = (job.technical_retries or 0) + 1
        if job.technical_retries > settings['max_attempts']:
            job.status = job_states.FAILED
            job.error = f'{type(exc).__name__}: {exc}'[-MAX_ERROR_CHARS:]
            job.updated_at = utcnow()
            return
        delay = _backoff(settings, job.technical_retries)
        job.next_attempt_at = utcnow() + timedelta(seconds=delay)
        job.status = job_states.RETRY_SCHEDULED
        job.error = f'{type(exc).__name__}: {exc}'[-MAX_ERROR_CHARS:]
        job.updated_at = utcnow()


def _note_provider(job: ResearchJob, provider) -> None:
    """Record the effective provider/model and count actual provider switches."""
    new_provider = getattr(provider, 'last_provider', None)
    if new_provider and job.provider and new_provider != job.provider:
        job.provider_switches = (job.provider_switches or 0) + 1
    if new_provider:
        job.provider = new_provider
    job.model = getattr(provider, 'last_model', None) or job.model


def dispatch_due(workdir: Path, now: datetime | None = None,
                 max_jobs: int | None = None) -> list[int]:
    """Start due durable jobs while respecting the concurrency setting."""
    now = now or utcnow()
    settings = settings_service.effective()
    limit = max_jobs if max_jobs is not None else settings['max_parallel_jobs']
    free = max(0, limit - len(_active))
    if free == 0:
        return []
    started = []
    with SessionLocal() as session:
        jobs = list(session.scalars(select(ResearchJob).where(
            ResearchJob.status.in_(tuple(job_states.DISPATCHABLE)),
            (ResearchJob.next_attempt_at.is_(None)) |
            (ResearchJob.next_attempt_at <= now)
        ).order_by(ResearchJob.next_attempt_at, ResearchJob.id).limit(free)).all())
        ids = [job.id for job in jobs]
    for job_id in ids:
        if job_id in _active:
            continue
        _active[job_id] = asyncio.create_task(execute_job(job_id, workdir))
        started.append(job_id)
    return started


def start(job_id: int, workdir: Path):
    """Schedule one job now (used by tests and explicit operator actions)."""
    if job_id in _active:
        raise ValueError('Задание уже запущено')
    _active[job_id] = asyncio.create_task(execute_job(job_id, workdir))


def cancel(job_id: int):
    task = _active.get(job_id)
    if task:
        task.cancel()
        return True
    with SessionLocal.begin() as session:
        job = session.get(ResearchJob, job_id)
        if job and job.status in tuple(job_states.DISPATCHABLE) + (job_states.PAUSED,):
            job.status = job_states.CANCELLED
            job.updated_at = utcnow()
            return True
    return False


def pause(job_id: int) -> bool:
    with SessionLocal.begin() as session:
        job = session.get(ResearchJob, job_id)
        if not job or job.status in job_states.TERMINAL:
            return False
        task = _active.get(job_id)
        if task:
            task.cancel()
        job.status = job_states.PAUSED
        job.updated_at = utcnow()
        return True


def resume(job_id: int, workdir: Path) -> bool:
    with SessionLocal.begin() as session:
        job = session.get(ResearchJob, job_id)
        if not job or job.status != job_states.PAUSED:
            return False
        job.status = job_states.QUEUED
        job.next_attempt_at = utcnow()
        job.updated_at = utcnow()
    dispatch_due(workdir)
    return True


async def scheduler_loop(workdir: Path, interval: int | None = None):
    from . import config
    interval = interval or config.SCHEDULER_INTERVAL
    while True:
        try:
            dispatch_due(workdir)
        except Exception:
            pass
        await asyncio.sleep(interval)


def start_scheduler(workdir: Path) -> None:
    global _scheduler_task
    if _scheduler_task is None or _scheduler_task.done():
        _scheduler_task = asyncio.create_task(scheduler_loop(workdir))


def stop_scheduler() -> None:
    global _scheduler_task
    if _scheduler_task and not _scheduler_task.done():
        _scheduler_task.cancel()
    _scheduler_task = None
