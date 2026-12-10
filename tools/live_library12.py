"""Run against an explicitly supplied isolated copy, never the user DB."""
import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

root=Path(__file__).resolve().parents[1]
original=Path(sys.argv[1]).resolve()
target=Path(sys.argv[2]).resolve()
if target.exists(): raise SystemExit('Target must not already exist')
with sqlite3.connect(original.as_uri()+'?mode=ro',uri=True) as src, sqlite3.connect(target) as dst:
    src.backup(dst)
os.environ['DATABASE_URL']='sqlite:///'+target.as_posix()
sys.path.insert(0,str(root/'backend'))
from app.database import Base,engine,SessionLocal
from app import models,research_models
from app.research_models import InstitutionCandidate,SourceDocument,CandidateDocument,Claim,Evidence,ClaimEvidence
from app.models import Institution, SearchRun
from app.research_models import RawSearchResult,DocumentSearchLink
from app.research_runner import _process_candidate,_process_event
from app.source_verification import load_document
from sqlalchemy import select
from openpyxl import load_workbook
from fastapi.testclient import TestClient

Base.metadata.create_all(engine)
from app.schema_migration import upgrade
upgrade()
catalog='https://korolev-culture.ru/index/muk_quot_cbs_quot/0-21'
event='https://dshikorolev.ru/page144347196.html'
with SessionLocal.begin() as s:
    matches=s.scalars(select(InstitutionCandidate).where(
        InstitutionCandidate.name == 'Библиотека №12',
        InstitutionCandidate.locality.contains('Королёв'),
        InstitutionCandidate.address.contains('Кирова'))).all()
    if len(matches) != 1: raise RuntimeError(f'Expected one Library 12 candidate, found {len(matches)}')
    candidate_id=matches[0].id
    run=SearchRun(parameters={'query':'Королёв библиотека №12 Кирова 5 централизованная библиотечная система'},status='completed')
    s.add(run);s.flush()
    result=RawSearchResult(run_id=run.id,provider='web search',query=run.parameters['query'],position=0,
        title='Культура города Королёва - МБУК ЦБС',url=catalog,
        snippet='Библиотека–филиал № 12 МБУК ЦБС',provider_response={'source':'web search','url':catalog,'position':'не установлена','raw_response':'сохранены только доступные поля'})
    doc=SourceDocument(url=catalog,canonical_url=catalog,load_status='не загружен',source_type='поисковый индекс')
    s.add_all([result,doc]);s.flush()
    s.add_all([CandidateDocument(candidate_id=candidate_id,document_id=doc.id),DocumentSearchLink(document_id=doc.id,result_id=result.id)])

async def run_live():
    identified,errors=await _process_candidate(1,candidate_id)
    if not identified: raise RuntimeError('No verified institution: '+repr(errors))
    institution_id=identified[0][0]
    await _process_candidate(1,candidate_id)
    with SessionLocal.begin() as s:
        user_link=SourceDocument(url=event,canonical_url=event,load_status='не загружен',
                                 source_type='ссылка пользователя')
        s.add(user_link);s.flush()
        s.add(CandidateDocument(candidate_id=candidate_id,document_id=user_link.id))
    source=await load_document(event)
    text=source['text']
    start=text.rfind('📚 25')
    end=text.find('🤵',start)
    if start<0 or end<0: raise RuntimeError('Event passage not found')
    quotation=text[start:end].strip()
    await _process_event(1,{'url':event,'quotation':quotation,'subject_anchor':'библиотека'},institution_id,candidate_id,None)
    await _process_event(1,{'url':event,'quotation':quotation,'subject_anchor':'библиотека'},institution_id,candidate_id,None)
    with SessionLocal() as s:
        inst=s.get(Institution,institution_id)
        claims=s.scalars(select(Claim).where(Claim.institution_id==inst.id)).all()
        ev=s.scalars(select(Evidence).join(ClaimEvidence,ClaimEvidence.evidence_id==Evidence.id).join(Claim,Claim.id==ClaimEvidence.claim_id).where(Claim.institution_id==inst.id,Claim.kind=='music_event')).all()
        assert len(ev)==1 and len([c for c in claims if c.kind=='music_event'])==1
        assert s.query(Institution).filter_by(name=inst.name,address=inst.address).count()==1
        assert ev[0].event_at is None and ev[0].quotation==quotation
        loaded=s.scalar(select(SourceDocument).where(SourceDocument.url==catalog,SourceDocument.load_status=='загружен'))
        assert loaded and s.scalar(select(DocumentSearchLink).where(DocumentSearchLink.document_id==loaded.id))
        assert not any(c.kind in ('acoustic_instrument','free','instrument_available') for c in claims)
        print('institution',inst.id,inst.name,inst.address,'claim_count',len(claims),'evidence',len(ev))
    from app import main
    main.start_scheduler=lambda *_: None
    main.dispatch_due=lambda *_: None
    main.stop_scheduler=lambda: None
    with TestClient(main.app) as client:
        card=client.get('/api/institutions/'+str(institution_id))
        assert card.status_code==200 and any(c['kind']=='music_event' for c in card.json()['claims'])
        assert card.json()['contacts']==[]
        response=client.get('/api/export.xlsx')
        assert response.status_code==200
        output=target.with_suffix('.xlsx');output.write_bytes(response.content)
        rows=list(load_workbook(output,data_only=True).active.values)
        found=[row for row in rows[1:] if row[0]==inst.name]
        assert len(found)==1 and found[0][3]==inst.address and quotation in found[0][-1]
        assert found[0][5] in (None,'')
        assert event in found[0][6] and catalog in found[0][6]
        print('api',card.status_code,'export_rows',len(rows)-1,'file',output)
    return {'institution_id':institution_id,'name':inst.name,'address':inst.address,'catalog':catalog,
            'event_source':event,'quotation':quotation,'event_date':None,'xlsx':str(output)}

out=asyncio.run(run_live())
target.with_suffix('.json').write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8')
