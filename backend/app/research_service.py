"""Import validated model output to review queue, never to the institution registry.

Every valid item is persisted. ``batch_size`` only decides what is processed
now; the remainder goes to the durable backlog queue instead of being dropped.
"""
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import backlog, provenance, settings_service
from .codex_provider import ResearchResponse
from .timeutil import utcnow
from .research_models import (CandidateDocument, CandidateJobLink,
                              InstitutionCandidate, ProviderCall, ResearchJob,
                              SourceDocument)


def normalized(value):
    return re.sub(r'[^\w]+', '', (value or '').casefold().replace('ё', 'е'))


def locality_key(value):
    value = re.sub(r'^\s*(?:г(?:ород)?[.\s]+)', '', value or '', flags=re.I)
    return normalized(value)


def _find_match(session: Session, item):
    for candidate in session.scalars(select(InstitutionCandidate)).all():
        if (normalized(candidate.name) == normalized(item.name)
                and locality_key(candidate.locality) == locality_key(item.locality)
                and bool(candidate.address and item.address)
                and normalized(candidate.address) == normalized(item.address)):
            return candidate
    return None


def import_research(session: Session, job: ResearchJob, response: ResearchResponse,
                    call: ProviderCall | None = None, batch_size: int | None = None):
    """Persist all results, process one batch, queue the rest.

    Returns ``(immediate_ids, deferred_ids)``. ``immediate_ids`` are candidate
    rows the caller should process now. ``deferred_ids`` are already stored and
    linked to backlog rows for a continuation job.
    """
    batch_size = max(1, batch_size or settings_service.effective()['batch_size'])
    root_job_id = job.id if job.kind != 'backlog' else (job.parent_job_id or job.id)
    immediate: list[int] = []
    deferred: list[int] = []
    all_items = response.institutions
    for index, item in enumerate(all_items):
        candidate = _find_match(session, item)
        if candidate is None:
            locality_matches = normalized(job.requested_locality) in normalized(item.locality)
            candidate = InstitutionCandidate(
                name=item.name, category=item.category, locality=item.locality,
                address=item.address, confidence=0,
                status='требует ручной проверки' if locality_matches else 'недостаточно данных',
                source_job_id=job.id, processing_status='ожидает обработки')
            session.add(candidate)
            session.flush()
        if candidate.source_job_id is None:
            candidate.source_job_id = job.id
        if not session.get(CandidateJobLink, (candidate.id, job.id)):
            session.add(CandidateJobLink(candidate_id=candidate.id, job_id=job.id))
        new_sources = False
        for source in item.sources:
            url = str(source)
            doc = session.scalar(select(SourceDocument).where(
                SourceDocument.url == url, SourceDocument.load_status == 'не загружен'))
            if not doc:
                doc = SourceDocument(url=url, canonical_url=url, load_status='не загружен',
                                     source_type='URL предложен моделью')
                session.add(doc)
                session.flush()
            if not session.get(CandidateDocument, (candidate.id, doc.id)):
                session.add(CandidateDocument(candidate_id=candidate.id, document_id=doc.id))
                new_sources = True
        provenance.record_result(session, call, 'candidate', candidate.id, job_id=job.id)

        if candidate.processing_status == 'обработано' and new_sources:
            candidate.processing_status = 'ожидает обработки'
        if candidate.processing_status == 'обработано':
            continue
        if index < batch_size:
            immediate.append(candidate.id)
        else:
            candidate.processing_status = 'в очереди'
            backlog.enqueue(
                session, root_job_id=root_job_id, parent_job_id=job.id,
                kind='candidate', dedupe_key=f'candidate:{candidate.id}',
                candidate_id=candidate.id, payload=item.model_dump(mode='json'))
            deferred.append(candidate.id)
    # Слияние, а не замещение: контрольные точки плана/идентификации
    # не должны стираться импортом очередной партии.
    current = dict(job.result or {})
    current['institutions'] = [item.model_dump(mode='json') for item in all_items]
    current['deferred'] = len(deferred)
    job.result = current
    job.total_discovered = (job.total_discovered or 0) + len(all_items)
    job.updated_at = utcnow()
    session.flush()
    return immediate, deferred
