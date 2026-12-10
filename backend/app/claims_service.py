"""Claims can only be supported by an exact passage from a fetched document."""
import re
from sqlalchemy import select
from . import provenance
from .research_models import Claim, Evidence, ClaimEvidence, ProviderCall, SourceDocument
from .research_service import normalized
from .timeutil import utcnow

def find_subject_anchor(name, quotation):
    words=re.findall(r'[а-яёa-z]+', name.lower())
    passage=normalized(quotation)
    for word in words:
        root=normalized(word)[:7]
        if len(root)>=6 and not root.startswith('библиот') and root in passage:
            return root
    return None


def add_music_event_evidence(session, institution, doc, quotation):
    """Record an explicitly described past musical event, without inferring equipment."""
    if doc.load_status != 'загружен' or not doc.text or quotation not in doc.text:
        raise ValueError('Цитата отсутствует в источнике')
    number = re.search(r'№\s*(\d+)', institution.name)
    if not number: raise ValueError('Номер филиала не установлен')
    branch_pattern=r'библиотек[а-яё]*\s*№\s*' + re.escape(number.group(1)) + r'\b'
    if (len(quotation)>2000 or not re.search(branch_pattern, quotation, re.I)
        or not re.search(branch_pattern, doc.title or '', re.I)):
        raise ValueError('Филиал не установлен цитатой')
    passage = normalized(quotation)
    if normalized(institution.locality) not in passage:
        raise ValueError('География не подтверждена')
    if (not all(word in passage for word in ('музыкальн', 'номер', 'выступил'))
        or not any(word in passage for word in ('отметил', 'состоял', 'прошл'))
        or re.search(r'\bне\s+(?:выступил|состоял|прошл)', quotation, re.I)
        or 'отмен' in passage):
        raise ValueError('Музыкальное выступление не подтверждено цитатой')
    claim = session.scalar(select(Claim).where(Claim.institution_id==institution.id,
                                                Claim.kind=='music_event'))
    if claim and claim.status != 'подтверждено':
        raise ValueError('Существующее решение требует ручной проверки')
    if not claim:
        claim=Claim(institution_id=institution.id, kind='music_event', value={'exists':True},
                    status='подтверждено', confidence=1.0, checked_at=utcnow(),
                    method='проверка цитаты')
        session.add(claim); session.flush()
    evidence=session.scalar(select(Evidence).where(Evidence.document_id==doc.id,
                                                   Evidence.quotation==quotation))
    if not evidence:
        evidence=Evidence(document_id=doc.id,kind='текст',quotation=quotation,
                          extraction_method='проверка цитаты',confidence=1.0)
        session.add(evidence); session.flush()
    if not session.get(ClaimEvidence,(claim.id,evidence.id)):
        session.add(ClaimEvidence(claim_id=claim.id,evidence_id=evidence.id,relation='подтверждает'))
    session.flush()
    return claim

def add_concert_evidence(session, institution, doc, quotation, subject_anchor,
                         job_id: int | None = None, call: ProviderCall | None = None):
    if doc.load_status != 'загружен' or not doc.text or quotation not in doc.text:
        raise ValueError('Цитата отсутствует в загруженном источнике')
    passage = normalized(quotation)
    if len(subject_anchor) < 6 or normalized(subject_anchor) not in passage or normalized(subject_anchor) not in normalized(institution.name):
        raise ValueError('Фрагмент не привязан к учреждению')
    if normalized(institution.locality) not in passage:
        raise ValueError('География не подтверждена фрагментом')
    if 'концерт' not in passage or not any(stem in passage for stem in ('состоял', 'прош', 'провел', 'представили')):
        raise ValueError('Фрагмент не подтверждает проведённый концерт')
    provider = call.provider if call else 'deterministic'
    model = call.model if call else 'quote-verification'
    prompt_version = call.prompt_version if call else None
    schema_version = call.schema_version if call else None
    validation_result = 'validated'
    claim = session.scalar(select(Claim).where(Claim.institution_id==institution.id, Claim.kind=='concert_history'))
    if not claim:
        claim=Claim(institution_id=institution.id, kind='concert_history', value={'exists':True}, status='подтверждено', confidence=1.0, checked_at=utcnow(), method='проверка цитаты',
                    job_id=job_id, call_id=call.id if call else None, provider=provider, model=model,
                    prompt_version=prompt_version, schema_version=schema_version,
                    validation_result=validation_result)
        session.add(claim); session.flush()
        provenance.record_result(session, call, 'claim', claim.id, job_id=job_id)
    # Preserve manual decisions; contradictory automatic evidence requires review.
    elif claim.manually_confirmed and claim.status != 'подтверждено':
        conflict=session.scalar(select(Claim).where(Claim.institution_id==institution.id, Claim.kind=='concert_history', Claim.status=='противоречивые сведения', Claim.manually_confirmed==False))
        if not conflict:
            conflict=Claim(institution_id=institution.id, kind='concert_history', value={'exists':True}, status='противоречивые сведения', confidence=1.0, checked_at=utcnow(), method='проверка цитаты', comment='Противоречит ручному решению; требуется проверка')
            session.add(conflict); session.flush()
        claim=conflict
    # Identical republished excerpts are one proof, even when URLs differ.
    evidence = session.scalar(select(Evidence).join(ClaimEvidence,ClaimEvidence.evidence_id==Evidence.id).join(Claim,Claim.id==ClaimEvidence.claim_id).where(Claim.institution_id==institution.id, Evidence.quotation==quotation))
    if not evidence: evidence = session.scalar(select(Evidence).where(Evidence.document_id==doc.id, Evidence.quotation==quotation))
    if not evidence:
        page_number = None
        if doc.content_type == 'application/pdf':
            pages = re.split(r'(?m)^\[стр\. (\d+)\] ', doc.text or '')
            matches = [int(pages[i]) for i in range(1, len(pages), 2)
                       if quotation in pages[i + 1]]
            if len(matches) == 1:
                page_number = matches[0]
        evidence=Evidence(document_id=doc.id, kind='текст', quotation=quotation,
                          page_number=page_number,
                          extraction_method='проверка цитаты', confidence=1.0,
                          job_id=job_id, call_id=call.id if call else None,
                          provider=provider, model=model,
                          prompt_version=prompt_version, schema_version=schema_version,
                          validation_result=validation_result)
        session.add(evidence); session.flush()
    provenance.record_result(session, call, 'evidence', evidence.id, job_id=job_id)
    if not session.get(ClaimEvidence,(claim.id,evidence.id)):
        session.add(ClaimEvidence(claim_id=claim.id,evidence_id=evidence.id,relation='подтверждает'))
    session.flush()
    return claim

WEIGHTS={'acoustic_instrument':30,'classical_events':20,'external_artists':15,'audience':15,'free':10,'contact':5,'transport':5}
def score_claims(session, institution_id):
    claims=list(session.scalars(select(Claim).where(Claim.institution_id==institution_id)))
    earned=0; known=0; details=[]
    for kind,weight in WEIGHTS.items():
        eligible=[x for x in claims if x.kind==kind]
        manual=[x for x in eligible if x.manually_confirmed]
        claim=max(manual or eligible,key=lambda x:x.id) if eligible else None
        links=list(session.scalars(select(ClaimEvidence).where(ClaimEvidence.claim_id==claim.id))) if claim else []
        confirmed=bool(claim and claim.status=='подтверждено' and any(x.relation=='подтверждает' for x in links) and claim.value.get('exists') is True)
        refuted=bool(claim and claim.status=='опровергнуто' and any(x.relation=='опровергает' for x in links))
        if confirmed or refuted: known+=weight
        points=weight if confirmed else 0; earned+=points
        details.append({'criterion':kind,'status':claim.status if claim else 'не установлено','points':points,'evidence_ids':[x.evidence_id for x in links]})
    return {'confirmed':earned,'potential':min(100,earned+100-known),'completeness':known,'details':details}
