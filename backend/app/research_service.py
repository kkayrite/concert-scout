"""Import validated model output to review queue, never to the institution registry."""
import re
from datetime import datetime
from sqlalchemy import select
from sqlalchemy.orm import Session
from .codex_provider import ResearchResponse
from .research_models import InstitutionCandidate, ResearchJob, CandidateJobLink, SourceDocument, CandidateDocument

def normalized(value):
    return re.sub(r'[^\w]+', '', (value or '').casefold().replace('ё', 'е'))

def locality_key(value):
    value = re.sub(r'^\s*(?:г(?:ород)?[.\s]+)', '', value or '', flags=re.I)
    return normalized(value)

def import_research(session: Session, job: ResearchJob, response: ResearchResponse):
    imported = []
    for item in response.institutions:
        # A locality proposed by a model is not independent proof of geography.
        locality_matches = normalized(job.requested_locality) in normalized(item.locality)
        matches = [candidate for candidate in session.scalars(select(InstitutionCandidate)).all()
                   if normalized(candidate.name) == normalized(item.name)
                   and locality_key(candidate.locality) == locality_key(item.locality)
                   and bool(candidate.address and item.address)
                   and normalized(candidate.address) == normalized(item.address)]
        candidate = matches[0] if matches else InstitutionCandidate(
            name=item.name, category=item.category, locality=item.locality, address=item.address,
            confidence=0, status='требует ручной проверки' if locality_matches else 'недостаточно данных')
        if not matches:
            session.add(candidate); session.flush()
        if not session.get(CandidateJobLink, (candidate.id, job.id)):
            session.add(CandidateJobLink(candidate_id=candidate.id, job_id=job.id))
        for source in item.sources:
            url = str(source)
            doc = session.scalar(select(SourceDocument).where(SourceDocument.url == url, SourceDocument.load_status == 'не загружен'))
            if not doc:
                doc = SourceDocument(url=url, canonical_url=url, load_status='не загружен')
                session.add(doc); session.flush()
            if not session.get(CandidateDocument, (candidate.id, doc.id)):
                session.add(CandidateDocument(candidate_id=candidate.id, document_id=doc.id))
        imported.append(candidate.id)
    job.result = response.model_dump(mode='json')
    job.status = 'ожидает проверки источников'
    job.updated_at = datetime.utcnow()
    session.flush()
    return imported
