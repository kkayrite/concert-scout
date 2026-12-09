"""Reversible duplicate reconciliation: originals are retained and hidden, not deleted."""
from sqlalchemy import select
from .models import Institution, Source
from .research_models import InstitutionDuplicate, CandidateInstitution, Claim, ClaimEvidence
from .source_verification import addresses_equivalent
from .research_service import normalized

def merge_exact_duplicate(session, canonical_id, duplicate_id):
    a=session.get(Institution,canonical_id); b=session.get(Institution,duplicate_id)
    if not a or not b or a.id==b.id or normalized(a.name)!=normalized(b.name) or normalized(a.locality)!=normalized(b.locality) or not addresses_equivalent(a.address,b.address):
        raise ValueError('Недостаточно данных для безопасного объединения')
    if session.get(InstitutionDuplicate,duplicate_id): return
    for source in session.scalars(select(Source).where(Source.institution_id==duplicate_id)).all():
        if not session.scalar(select(Source).where(Source.institution_id==canonical_id,Source.url==source.url)):
            session.add(Source(institution_id=canonical_id,url=source.url,source_type=source.source_type,title=source.title,extracted_text=source.extracted_text,availability=source.availability))
    for claim in session.scalars(select(Claim).where(Claim.institution_id==duplicate_id)).all():
        copy=Claim(institution_id=canonical_id,kind=claim.kind,value=claim.value,status=claim.status,confidence=claim.confidence,valid_at=claim.valid_at,checked_at=claim.checked_at,method=claim.method,comment=claim.comment,manually_confirmed=claim.manually_confirmed)
        session.add(copy); session.flush()
        for link in session.scalars(select(ClaimEvidence).where(ClaimEvidence.claim_id==claim.id)):
            session.add(ClaimEvidence(claim_id=copy.id,evidence_id=link.evidence_id,relation=link.relation))
    for link in session.scalars(select(CandidateInstitution).where(CandidateInstitution.institution_id==duplicate_id)):
        link.institution_id=canonical_id
    session.add(InstitutionDuplicate(duplicate_id=duplicate_id,canonical_id=canonical_id,reason='Совпадают название, город и адрес с опциональными регионом и индексом'))
    session.flush()
