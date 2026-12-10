import asyncio
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from app.database import Base
from app.research_models import InstitutionCandidate, SourceDocument, CandidateDocument, ResearchJob, ManualReviewTask
from app.source_issues import auto_close_tasks
from app.research_runner import _process_candidate, _discover
from app.codex_provider import ResearchResponse
import pytest

def test_composite_availability_task_stays_open(tmp_path):
    e=create_engine('sqlite:///'+(tmp_path/'review.db').as_posix()); Base.metadata.create_all(e)
    with Session(e) as s:
        c=InstitutionCandidate(name='Библиотека',category='библиотека',locality='Королёв'); d=SourceDocument(url='https://example.org/a',canonical_url='https://example.org/a',load_status='загружен'); s.add_all([c,d]); s.flush()
        t=ManualReviewTask(candidate_id=c.id,document_id=d.id,reason='robots.txt',question='Откройте источник и проверьте, содержит ли он подтверждённые сведения об инструменте',potential_value='инструмент',claim_subject='доступность источника',status='ожидает'); s.add(t); s.flush()
        auto_close_tasks(s,canonical_url=d.canonical_url,comment='загружено')
        assert t.status=='ожидает'

def test_ambiguous_identity_and_instrument_question_stays_open(tmp_path):
    e=create_engine('sqlite:///'+(tmp_path/'compound.db').as_posix()); Base.metadata.create_all(e)
    with Session(e) as s:
        c=InstitutionCandidate(name='Библиотека',category='библиотека',locality='Королёв'); d=SourceDocument(url='https://example.org/a',canonical_url='https://example.org/a',load_status='загружен'); s.add_all([c,d]); s.flush()
        t=ManualReviewTask(candidate_id=c.id,document_id=d.id,reason='Вопрос',question='Это то же учреждение и есть ли там пианино?',potential_value='инструмент',status='ожидает'); s.add(t); s.flush()
        auto_close_tasks(s,candidate_id=c.id,confirming_document_id=d.id,comment='идентификация'); assert t.status=='ожидает'

def test_document_limit_is_enforced_for_each_url(tmp_path,monkeypatch):
    e=create_engine('sqlite:///'+(tmp_path/'budget.db').as_posix()); Base.metadata.create_all(e); factory=sessionmaker(bind=e)
    monkeypatch.setattr('app.research_runner.SessionLocal',factory)
    monkeypatch.setattr('app.settings_service.effective',lambda:{'max_documents_per_job':1})
    urls=['https://example.org/a','https://example.org/b']; seen=[]
    async def load(url):
        seen.append(url); raise ValueError('недоступно')
    async def no_wait(_): return None
    monkeypatch.setattr('app.research_runner.load_document',load); monkeypatch.setattr('app.research_runner.asyncio.sleep',no_wait)
    with factory.begin() as s:
        j=ResearchJob(task='поиск',provider='codex',requested_locality='Королёв',status='RUNNING',kind='discovery'); c=InstitutionCandidate(name='Библиотека',category='библиотека',locality='Королёв'); s.add_all([j,c]); s.flush(); jid=j.id; cid=c.id
        for u in urls:
            d=SourceDocument(url=u,canonical_url=u,load_status='не загружен'); s.add(d); s.flush(); s.add(CandidateDocument(candidate_id=cid,document_id=d.id))
    asyncio.run(_process_candidate(jid,cid))
    assert len(seen)<=1

def test_interrupted_discovery_is_not_marked_done(tmp_path,monkeypatch):
    e=create_engine('sqlite:///'+(tmp_path/'resume.db').as_posix()); Base.metadata.create_all(e); factory=sessionmaker(bind=e)
    monkeypatch.setattr('app.research_runner.SessionLocal',factory)
    monkeypatch.setattr('app.settings_service.effective',lambda:{'max_provider_calls_per_job':10})
    class Provider:
        last_kind='research'; last_provider='codex'; last_model='test'; last_prompt_version='test'; last_schema_version='test'; last_raw='{}'; last_validated=True; last_validation_result='validated'; last_validation_error=None
        def __init__(self): self.calls=0
        async def research(self,task):
            self.calls+=1
            if self.calls==2: raise RuntimeError('interrupted')
            return ResearchResponse(institutions=[])
    plan=[{'id':0,'status':'pending'},{'id':1,'status':'pending'}]
    with factory.begin() as s:
        j=ResearchJob(task='поиск',provider='codex',requested_locality='Королёв',status='RUNNING',kind='discovery',result={'search_plan':plan}); s.add(j); s.flush(); jid=j.id
    with pytest.raises(RuntimeError): asyncio.run(_discover(Provider(),jid,jid,10,{'search_plan':plan},[]))
    with factory() as s:
        state=s.get(ResearchJob,jid).result
        assert state['search_plan'][1]['status']=='pending'
        assert not state.get('discovery_done',False)
