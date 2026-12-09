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

from . import backlog, job_states, provenance, research_context, settings_service
from .claims_service import add_concert_evidence, find_subject_anchor
from .database import SessionLocal
from .models import Institution
from .provider_errors import AllProvidersUnavailable, ProviderUnavailable
from .provider_router import ResearchProvider
from .research_models import (CandidateDocument, InstitutionCandidate,
                              ProviderCall, ResearchJob, SourceDocument)
from .research_service import import_research, normalized
from .source_issues import record_failure, record_success
from .source_verification import identify_candidate, load_document, save_document
from .timeutil import utcnow

_active: dict[int, asyncio.Task] = {}
_scheduler_task: asyncio.Task | None = None
MAX_ERROR_CHARS = 4000


def matching_catalog_links(content, candidate_name):
    return [link for label, link in content['links']
            if normalized(label) == normalized(candidate_name)
            and urlsplit(link).hostname == urlsplit(content['url']).hostname
            and link != content['url']][:3]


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


def _remember(job: ResearchJob, **values) -> None:
    result = _result(job)
    result.update(values)
    job.result = result


def _add_identified(result: dict, institution_id: int, name: str, locality: str,
                    candidate_id: int) -> dict:
    entries = list(result.get('identified', []))
    if all(item['institution_id'] != institution_id for item in entries):
        entries.append({'institution_id': institution_id, 'name': name,
                        'locality': locality, 'candidate_id': candidate_id})
    result['identified'] = entries
    return result


async def _process_candidate(job_id: int, candidate_id: int) -> tuple[list[tuple], list[str]]:
    """Load sources of one candidate. Network work is idempotent and bounded."""
    with SessionLocal() as session:
        candidate = session.get(InstitutionCandidate, candidate_id)
        if not candidate:
            return [], [f'кандидат {candidate_id} не найден']
        locality = session.get(ResearchJob, job_id).requested_locality
        name = candidate.name
        urls = list(dict.fromkeys(session.scalars(
            select(SourceDocument.url).join(
                CandidateDocument, CandidateDocument.document_id == SourceDocument.id
            ).where(CandidateDocument.candidate_id == candidate_id)).all()))
    identified: list[tuple] = []
    failures: list[str] = []
    for url in urls:
        try:
            await asyncio.sleep(1)
            content = await load_document(url)
            with SessionLocal.begin() as session:
                candidate = session.get(InstitutionCandidate, candidate_id)
                doc = save_document(session, candidate, content)
                record_success(session, doc, candidate_id, job_id)
                institution = identify_candidate(session, candidate, doc, locality)
                if institution:
                    identified.append((institution.id, institution.name,
                                       institution.locality, candidate_id))
                candidate_name = candidate.name
            if not institution and candidate_name:
                for link in matching_catalog_links(content, candidate_name):
                    try:
                        await asyncio.sleep(1)
                        linked = await load_document(link)
                        with SessionLocal.begin() as session:
                            candidate = session.get(InstitutionCandidate, candidate_id)
                            doc = save_document(session, candidate, linked)
                            record_success(session, doc, candidate_id, job_id)
                            institution = identify_candidate(session, candidate, doc, locality)
                            if institution:
                                identified.append((institution.id, institution.name,
                                                   institution.locality, candidate_id))
                    except Exception as exc:
                        failures.append(f'{link}: {type(exc).__name__}: {exc}')
                        with SessionLocal.begin() as session:
                            record_failure(session, candidate_id, job_id, link, exc)
        except Exception as exc:
            failures.append(f'{url}: {type(exc).__name__}: {exc}')
            with SessionLocal.begin() as session:
                record_failure(session, candidate_id, job_id, url, exc)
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
    await asyncio.sleep(1)
    content = await load_document(url)
    with SessionLocal.begin() as session:
        candidate = session.get(InstitutionCandidate, candidate_id) if candidate_id else None
        institution = session.get(Institution, institution_id)
        if not institution:
            raise ValueError('Учреждение не найдено')
        doc = save_document(session, candidate, content) if candidate else None
        if doc is None:
            doc = session.scalar(select(SourceDocument).where(
                SourceDocument.canonical_url == content['url'],
                SourceDocument.checksum == content['checksum']))
        if doc is None:
            raise ValueError('Источник не сохранён')
        record_success(session, doc, candidate_id, job_id)
        passages = [quotation] + re.split(r'(?<=[.!?])\s+', doc.text or '')
        for passage in passages:
            try:
                found = find_subject_anchor(institution.name, passage) or anchor
                add_concert_evidence(session, institution, doc, passage.strip(), found,
                                     job_id=job_id, call=call)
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
            result = _result(job)
            for institution_id, name, locality, cid in identified:
                result = _add_identified(result, institution_id, name, locality, cid)
            job.processed_count = (job.processed_count or 0) + 1
            _remember(job, identified=result['identified'])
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


async def _discover(provider: ResearchProvider, job_id: int, root: int, batch: int,
                    result: dict, failures: list[str]) -> int:
    with SessionLocal() as session:
        job = session.get(ResearchJob, job_id)
        task = job.task
        # Shared research memory: give the agent the relevant prior results
        # (bounded, scoped to the locality) so it neither repeats nor loses them.
        context = research_context.build_research_context(session, job)
    prompt = research_context.compose_prompt(task, context)
    response = await provider.research(prompt)
    with SessionLocal.begin() as session:
        job = session.get(ResearchJob, job_id)
        call = _capture(session, job_id, provider)
        immediate, deferred = import_research(session, job, response, call=call,
                                              batch_size=batch)
        _remember(job, discovery_done=True, deferred=len(deferred),
                  discovery_call_id=call.id)
        job.provider = provider.last_provider or job.provider
        job.model = provider.last_model
        job.total_discovered = len(response.institutions)
    used = 0
    for candidate_id in immediate:
        identified, problems = await _process_candidate(job_id, candidate_id)
        failures.extend(problems)
        with SessionLocal.begin() as session:
            job = session.get(ResearchJob, job_id)
            current = _result(job)
            for institution_id, name, locality, cid in identified:
                current = _add_identified(current, institution_id, name, locality, cid)
            _remember(job, identified=current.get('identified', []))
            job.processed_count = (job.processed_count or 0) + 1
        used += 1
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
        response = await provider.research_events(_event_prompt(entry['name'], entry['locality']))
        with SessionLocal.begin() as session:
            job = session.get(ResearchJob, job_id)
            call = _capture(session, job_id, provider)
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
            job.provider = provider.last_provider or job.provider
            job.model = provider.last_model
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
            done = set(_result(session.get(ResearchJob, job_id)).get('events_done', []))
            entries = list(_result(session.get(ResearchJob, job_id)).get('identified', []))
        if entries and batch - used > 0:
            used += await _research_events(provider, job_id, root, entries, done,
                                           max(0, batch - used), result, failures)

        used += await _drain_events(provider, job_id, root, max(0, batch - used), failures)

        candidate_pending, event_pending = _pending_counts(root)
        with SessionLocal() as session:
            current = session.get(ResearchJob, job_id)
            unfinished = [entry for entry in _result(current).get('identified', [])
                          if entry['institution_id'] not in
                          set(_result(current).get('events_done', []))]
        needs_more = candidate_pending > 0 or event_pending > 0 or bool(unfinished)
        if needs_more:
            child_id = _create_continuation(root, job_id, provider_name or 'codex',
                                            model, task, locality)
            with SessionLocal.begin() as session:
                job = session.get(ResearchJob, job_id)
                job.status = job_states.PARTIALLY_COMPLETED
                job.provider = (provider.last_provider if provider else None) or job.provider
                job.model = (provider.last_model if provider else None) or job.model
                job.error = ('Остаток перенесён в очередь; продолжение — задание '
                             f'#{child_id}.' + ('\n' + '\n'.join(failures)[-MAX_ERROR_CHARS:]
                                                if failures else ''))
                job.updated_at = utcnow()
        else:
            with SessionLocal.begin() as session:
                job = session.get(ResearchJob, job_id)
                job.provider = (provider.last_provider if provider else None) or job.provider
                job.model = (provider.last_model if provider else None) or job.model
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
        _park(job_id, exc)
    except ProviderUnavailable as exc:
        _park(job_id, AllProvidersUnavailable(str(exc), 'provider'))
    except Exception as exc:
        _retry_or_fail(job_id, exc)
    finally:
        _active.pop(job_id, None)


def _park(job_id: int, exc: AllProvidersUnavailable) -> None:
    settings = settings_service.effective()
    with SessionLocal.begin() as session:
        job = session.get(ResearchJob, job_id)
        if not job:
            return
        attempt = (job.attempt_count or 0) + 1
        if attempt > settings['max_attempts']:
            job.status = job_states.FAILED
            job.error = f'Провайдер недоступен после {attempt - 1} попыток: {exc}'
            job.updated_at = utcnow()
            return
        delay = _backoff(settings, attempt, exc.retry_after)
        job.attempt_count = attempt
        job.next_attempt_at = utcnow() + timedelta(seconds=delay)
        job.status = (job_states.WAITING_QUOTA if exc.reason == 'quota'
                      else job_states.WAITING_PROVIDER)
        job.error = str(exc)[-MAX_ERROR_CHARS:]
        job.updated_at = utcnow()


def _retry_or_fail(job_id: int, exc: Exception) -> None:
    settings = settings_service.effective()
    with SessionLocal.begin() as session:
        job = session.get(ResearchJob, job_id)
        if not job:
            return
        attempt = (job.attempt_count or 0) + 1
        if attempt > settings['max_attempts']:
            job.status = job_states.FAILED
            job.error = f'{type(exc).__name__}: {exc}'[-MAX_ERROR_CHARS:]
            job.updated_at = utcnow()
            return
        delay = _backoff(settings, attempt)
        job.attempt_count = attempt
        job.next_attempt_at = utcnow() + timedelta(seconds=delay)
        job.status = job_states.RETRY_SCHEDULED
        job.error = f'{type(exc).__name__}: {exc}'[-MAX_ERROR_CHARS:]
        job.updated_at = utcnow()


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
