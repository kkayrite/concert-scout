import asyncio
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.database import Base
from app import provider_router
from app.provider_errors import QuotaExceeded
from app.research_budget import BudgetExhausted
from app.research_models import InstitutionCandidate, SourceDocument, ManualReviewTask, Evidence
from app.source_issues import auto_close_tasks

def test_fallback_requires_new_reservation(monkeypatch):
    class Failed:
        calls=0
        async def research(self, task):
            self.calls+=1
            raise QuotaExceeded('quota')
    class Next:
        calls=0
        async def research(self,task):
            self.calls+=1
            raise AssertionError('budget must stop this call')
    provider_router.reset_state()
    first=Failed(); second=Next()
    router=provider_router.ResearchProvider('.',codex=first,opencode=second)
    def exhausted(): raise BudgetExhausted('provider_call',1)
    router.fallback_reserve=exhausted
    with pytest.raises(BudgetExhausted):
        asyncio.run(router.research('test'))
    assert first.calls==1 and second.calls==0
    provider_router.reset_state()

def test_partial_question_links_evidence(tmp_path):
    e=create_engine('sqlite:///'+(tmp_path/'evidence.db').as_posix()); Base.metadata.create_all(e)
    with Session(e) as s:
        c=InstitutionCandidate(name='Библиотека',category='библиотека',locality='Королёв')
        d=SourceDocument(url='https://example.org/a',canonical_url='https://example.org/a',load_status='загружен',text='Библиотека Королёв')
        s.add_all([c,d]); s.flush(); did=d.id
        t=ManualReviewTask(candidate_id=c.id,document_id=d.id,reason='проверка',question='Вопрос',potential_value='контроль',status='ожидает',questions=[{'subject':'идентификация','resolved':False},{'subject':'инструмент','resolved':False}])
        s.add(t); s.flush()
        auto_close_tasks(s,candidate_id=c.id,confirming_document_id=d.id,comment='Идентификация')
        s.commit(); tid=t.id
    with Session(e) as s:
        t=s.get(ManualReviewTask,tid)
        assert t.status=='ожидает' and t.questions[0]['resolved']
        ev=s.get(Evidence,t.questions[0]['evidence_id'])
        assert ev.document_id==did
        assert not t.questions[1]['resolved']

def test_new_source_requeues_previously_processed_candidate(tmp_path):
    from app.research_models import ResearchJob, CandidateDocument
    from app.research_service import import_research
    from app.codex_provider import ResearchResponse
    e=create_engine('sqlite:///'+(tmp_path/'new-source.db').as_posix()); Base.metadata.create_all(e)
    with Session(e) as s:
        j=ResearchJob(provider='codex',task='test',requested_locality='Королёв',status='RUNNING',kind='discovery')
        c=InstitutionCandidate(name='Библиотека № 5',category='библиотека',locality='Королёв',address='улица Мира 15',processing_status='обработано')
        d=SourceDocument(url='https://example.org/old',canonical_url='https://example.org/old',load_status='не загружен')
        s.add_all([j,c,d]);s.flush();s.add(CandidateDocument(candidate_id=c.id,document_id=d.id));s.flush()
        response=ResearchResponse.model_validate({'institutions':[{'name':c.name,'category':c.category,'locality':c.locality,'address':c.address,'sources':['https://example.org/new'],'uncertainty':''}]})
        immediate,_=import_research(s,j,response,batch_size=10)
        assert immediate==[c.id]
        assert s.query(CandidateDocument).filter_by(candidate_id=c.id).count()==2

def test_corrupt_and_excessive_pdf_are_rejected():
    from io import BytesIO
    from pypdf import PdfWriter
    from app.source_verification import _extract_pdf_text
    with pytest.raises(ValueError):
        _extract_pdf_text(b'%PDF-broken')
    writer=PdfWriter()
    for _ in range(201): writer.add_blank_page(width=100,height=100)
    buffer=BytesIO(); writer.write(buffer)
    with pytest.raises(ValueError,match='200'):
        _extract_pdf_text(buffer.getvalue())

def test_pdf_timeout_is_a_clean_error(monkeypatch):
    import subprocess
    from app.source_verification import _extract_pdf_text
    def timeout(*args,**kwargs): raise subprocess.TimeoutExpired('pdf',15)
    monkeypatch.setattr(subprocess,'run',timeout)
    with pytest.raises(ValueError,match='время'):
        _extract_pdf_text(b'%PDF-1.0')

def test_manual_question_resolution_creates_evidence():
    from fastapi.testclient import TestClient
    from app.main import app
    from app.database import SessionLocal
    with SessionLocal.begin() as s:
        c=InstitutionCandidate(name='Библиотека',category='библиотека',locality='Королёв')
        d=SourceDocument(url='https://example.org/manual',canonical_url='https://example.org/manual',load_status='загружен')
        s.add_all([c,d]); s.flush()
        t=ManualReviewTask(candidate_id=c.id,document_id=d.id,reason='проверка',question='Вопрос',potential_value='контроль',status='ожидает',
            questions=[{'subject':'инструмент','resolved':False},{'subject':'контакт','resolved':False}])
        s.add(t); s.flush(); tid=t.id
    client=TestClient(app)
    response=client.patch(f'/api/manual-review/{tid}/questions/0',json={'decision':'resolved','comment':'Подтверждено при посещении'})
    assert response.status_code==200
    with SessionLocal() as s:
        task=s.get(ManualReviewTask,tid)
        assert task.status=='ожидает'
        ev=s.get(Evidence,task.questions[0]['evidence_id'])
        assert ev.quotation=='Подтверждено при посещении'
        assert not task.questions[1]['resolved']

def test_pdf_evidence_records_unique_page(tmp_path):
    from app.models import Institution
    from app.claims_service import add_concert_evidence
    from sqlalchemy import select
    e=create_engine('sqlite:///'+(tmp_path/'page.db').as_posix()); Base.metadata.create_all(e)
    quote='Лермонтовская библиотека Королёв состоялся концерт'
    with Session(e) as s:
        inst=Institution(name='Лермонтовская библиотека',category='библиотека',locality='Королёв')
        doc=SourceDocument(url='https://example.org/a.pdf',canonical_url='https://example.org/a.pdf',
            load_status='загружен',content_type='application/pdf',text='[стр. 1] другие данные\n[стр. 2] '+quote)
        s.add_all([inst,doc]); s.flush()
        add_concert_evidence(s,inst,doc,quote,'лермонт')
        assert s.scalar(select(Evidence)).page_number==2
