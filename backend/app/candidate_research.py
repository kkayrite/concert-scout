import asyncio
from . import research_budget
from sqlalchemy import select
from .database import SessionLocal
from .research_models import InstitutionCandidate, CandidateDocument, SourceDocument
from .source_verification import load_document, save_document, identify_candidate
from .source_issues import record_failure, record_success
from .research_service import normalized
from urllib.parse import urlsplit

async def research_candidate(candidate_id, locality):
    with SessionLocal() as session:
        candidate=session.get(InstitutionCandidate,candidate_id)
        if not candidate: raise ValueError('Кандидат не найден')
        name=candidate.name
        urls=list(dict.fromkeys(session.scalars(select(SourceDocument.url).join(CandidateDocument,CandidateDocument.document_id==SourceDocument.id).where(CandidateDocument.candidate_id==candidate_id)).all()))
    found=[]; errors=[]
    with SessionLocal.begin() as session:
        job_id = research_budget.manual_context(session, f'Ручное исследование кандидата {candidate_id}', locality)
    async def process(url,follow):
        try:
            with SessionLocal.begin() as session:
                research_budget.reserve(session, job_id, 'document_load')
            await asyncio.sleep(1)
            content=await load_document(url)
            with SessionLocal.begin() as session:
                candidate=session.get(InstitutionCandidate,candidate_id)
                doc=save_document(session,candidate,content); record_success(session,doc,candidate_id,job_id)
                institution=identify_candidate(session,candidate,doc,locality)
                if institution: found.append(institution.id)
            if follow and not institution:
                links=[link for label,link in content['links'] if normalized(label)==normalized(name) and urlsplit(link).hostname==urlsplit(content['url']).hostname and link!=content['url']][:3]
                for link in links: await process(link,False)
        except research_budget.BudgetExhausted as exc:
            errors.append(f'{url}: {exc}')
        except Exception as exc:
            errors.append(f'{url}: {type(exc).__name__}: {exc}')
            with SessionLocal.begin() as session: record_failure(session,candidate_id,job_id,url,exc)
    for url in urls: await process(url,True)
    return {'institutions':list(dict.fromkeys(found)),'errors':errors,'job_id':job_id}
