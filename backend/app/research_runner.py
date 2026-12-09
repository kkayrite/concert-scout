"""A durable job record surrounds the external process; output only enters candidate review."""
import asyncio
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from sqlalchemy import select
from .database import SessionLocal
from .research_models import ResearchJob, InstitutionCandidate, CandidateDocument, SourceDocument
from .codex_provider import CodexAgentProvider
from .research_service import import_research, normalized
from .source_verification import load_document, save_document, identify_candidate
from .claims_service import add_concert_evidence, find_subject_anchor
from .models import Institution
from .source_issues import record_failure, record_success

_active: dict[int, asyncio.Task] = {}
_lock = asyncio.Semaphore(1)

def matching_catalog_links(content, candidate_name):
    return [link for label,link in content['links'] if normalized(label)==normalized(candidate_name) and urlsplit(link).hostname==urlsplit(content['url']).hostname and link!=content['url']][:3]

def recover_interrupted():
    with SessionLocal.begin() as session:
        for job in session.scalars(select(ResearchJob).where(ResearchJob.status == 'выполняется')):
            job.status = 'ожидает'; job.error = 'Возобновлено после перезапуска'; job.updated_at = datetime.utcnow()

async def execute_job(job_id: int, workdir: Path):
    try:
        async with _lock:
            with SessionLocal.begin() as session:
                job = session.get(ResearchJob, job_id)
                if not job or job.status != 'ожидает': return
                job.status = 'выполняется'; job.updated_at = datetime.utcnow(); task = job.task
            result = await CodexAgentProvider(workdir).research(task)
            with SessionLocal.begin() as session:
                job = session.get(ResearchJob, job_id)
                candidate_ids = import_research(session, job, result)
                locality = job.requested_locality
            failures = []
            identified = {}
            for candidate_id in candidate_ids:
                with SessionLocal() as session:
                    urls = list(session.scalars(select(SourceDocument.url).join(CandidateDocument, CandidateDocument.document_id == SourceDocument.id).where(CandidateDocument.candidate_id == candidate_id)).all())
                for url in dict.fromkeys(urls):
                    try:
                        await asyncio.sleep(1)
                        content = await load_document(url)
                        with SessionLocal.begin() as session:
                            candidate = session.get(InstitutionCandidate, candidate_id)
                            doc = save_document(session, candidate, content)
                            record_success(session, doc, candidate_id, job_id)
                            institution = identify_candidate(session, candidate, doc, locality)
                            if institution: identified[institution.id] = (institution.name, institution.locality, candidate.id)
                            candidate_name = candidate.name
                        if not institution and candidate_name:
                            matches=matching_catalog_links(content,candidate_name)
                            for link in matches:
                                try:
                                    await asyncio.sleep(1)
                                    linked=await load_document(link)
                                    with SessionLocal.begin() as session:
                                        candidate=session.get(InstitutionCandidate,candidate_id)
                                        doc=save_document(session,candidate,linked); record_success(session,doc,candidate_id,job_id)
                                        institution=identify_candidate(session,candidate,doc,locality)
                                        if institution: identified[institution.id]=(institution.name,institution.locality,candidate.id)
                                except Exception as exc:
                                    failures.append(f'{link}: {type(exc).__name__}: {exc}')
                                    with SessionLocal.begin() as session: record_failure(session,candidate_id,job_id,link,exc)
                    except Exception as exc:
                        failures.append(f'{url}: {type(exc).__name__}: {exc}')
                        with SessionLocal.begin() as session:
                            record_failure(session, candidate_id, job_id, url, exc)
            for institution_id, (name, locality, candidate_id) in identified.items():
                try:
                    prompt = ('Найди публикации о состоявшихся концертах конкретно в учреждении ' + name + ', ' + locality +
                              '. Верни URL источника и точную непрерывную цитату из страницы, где вместе указаны учреждение, город и проведённый концерт. '
                              'Ищи также отчёты об итогах мероприятий, библиотечных акций и концертах учащихся музыкальной школы. '
                              'subject_anchor: отличительная часть названия учреждения из цитаты, не менее шести букв. Анонсы будущих событий не включай.')
                    events = await CodexAgentProvider(workdir).research_events(prompt)
                    for event in events.events:
                        loaded = False
                        try:
                            await asyncio.sleep(1)
                            content = await load_document(str(event.url))
                            loaded = True
                            matched = False
                            with SessionLocal.begin() as session:
                                candidate = session.get(InstitutionCandidate, candidate_id)
                                doc = save_document(session, candidate, content)
                                record_success(session, doc, candidate_id, job_id)
                                institution = session.get(Institution, institution_id)
                                passages = [event.quotation] + re.split(r'(?<=[.!?])\s+', doc.text or '')
                                for passage in passages:
                                    try:
                                        anchor=find_subject_anchor(institution.name, passage)
                                        if not anchor: continue
                                        add_concert_evidence(session, institution, doc, passage.strip(), anchor)
                                        matched = True
                                        break
                                    except ValueError:
                                        continue
                            if not matched:
                                raise ValueError('Не найдено точное подтверждение концерта в публикации')
                        except Exception as exc:
                            failures.append(f'{event.url}: {type(exc).__name__}: {exc}')
                            with SessionLocal.begin() as session:
                                record_failure(session, candidate_id, job_id, str(event.url), exc, 'анализ' if loaded else 'загрузка')
                except Exception as exc:
                    failures.append(f'Исследование концертов: {type(exc).__name__}: {exc}')
            with SessionLocal.begin() as session:
                job = session.get(ResearchJob, job_id)
                job.error = '\n'.join(failures)[:2000] if failures else None
                job.status = 'исследование завершено' if not failures else 'частично выполнено'
                job.updated_at = datetime.utcnow()
    except asyncio.CancelledError:
        with SessionLocal.begin() as session:
            job = session.get(ResearchJob, job_id)
            if job: job.status = 'отменено'; job.updated_at = datetime.utcnow()
        raise
    except Exception as exc:
        with SessionLocal.begin() as session:
            job = session.get(ResearchJob, job_id)
            if job:
                job.status = 'ошибка'; job.error = str(exc)[-2000:]; job.updated_at = datetime.utcnow()
    finally:
        _active.pop(job_id, None)

def start(job_id: int, workdir: Path):
    if job_id in _active: raise ValueError('Задание уже запущено')
    _active[job_id] = asyncio.create_task(execute_job(job_id, workdir))

def cancel(job_id: int):
    task = _active.get(job_id)
    if task: task.cancel(); return True
    return False
