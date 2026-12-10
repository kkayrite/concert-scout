import asyncio
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from app.database import Base
from app.research_models import InstitutionCandidate, SourceDocument, CandidateDocument, ManualReviewTask, ResearchJob
from app.source_issues import auto_close_tasks
from app.image_research import analyze_source_image
import pytest

def test_composite_task_records_partial_identity_evidence(tmp_path):
    e=create_engine('sqlite:///'+(tmp_path/'review.db').as_posix()); Base.metadata.create_all(e)
    with Session(e) as s:
        c=InstitutionCandidate(name='Библиотека',category='библиотека',locality='Королёв'); d=SourceDocument(url='https://example.org/a',canonical_url='https://example.org/a',load_status='загружен'); s.add_all([c,d]); s.flush()
        t=ManualReviewTask(candidate_id=c.id,document_id=d.id,reason='Проверить',question='Это учреждение и есть ли пианино?',potential_value='инструмент',status='ожидает',questions=[{'subject':'идентификация','text':'Это то же учреждение?', 'resolved':False},{'subject':'инструмент','text':'Есть ли пианино?', 'resolved':False}]); s.add(t); s.flush()
        auto_close_tasks(s,candidate_id=c.id,confirming_document_id=d.id,comment='проверено'); s.commit(); tid=t.id
    with Session(e) as s:
        t=s.get(ManualReviewTask,tid); assert t.status=='ожидает'; assert t.questions[0]['resolved'] is True; assert t.questions[1]['resolved'] is False

def test_image_loading_uses_configured_network_profile(tmp_path,monkeypatch):
    e=create_engine('sqlite:///'+(tmp_path/'image.db').as_posix()); Base.metadata.create_all(e); factory=sessionmaker(bind=e)
    url='https://example.org/img.png'
    with factory.begin() as s:
        c=InstitutionCandidate(name='Библиотека',category='библиотека',locality='Королёв'); d=SourceDocument(url='https://example.org/a',canonical_url='https://example.org/a',load_status='загружен',image_urls=[url]); s.add_all([c,d]); s.flush(); did=d.id; s.add(CandidateDocument(candidate_id=c.id,document_id=d.id))
    monkeypatch.setattr('app.image_research.SessionLocal',factory); monkeypatch.setattr('app.image_research.public_url',lambda u:u)
    captured={}
    class Stop(Exception): pass
    def client(**kw): captured.update(kw); raise Stop()
    monkeypatch.setattr('app.image_research.httpx.AsyncClient',client)
    with pytest.raises(Stop): asyncio.run(analyze_source_image(did,url,Path('.')))
    from app.config import HTTP_TRUST_ENV
    assert captured.get('trust_env') == HTTP_TRUST_ENV

def test_resume_respects_persisted_iteration_count(tmp_path,monkeypatch):
    from app import research_runner, settings_service
    from app.codex_provider import ResearchResponse
    e=create_engine('sqlite:///'+(tmp_path/'resume.db').as_posix()); Base.metadata.create_all(e); factory=sessionmaker(bind=e)
    monkeypatch.setattr(research_runner,'SessionLocal',factory)
    settings=dict(settings_service.DEFAULTS); settings.update(direction_max_iterations=3,direction_stale_iterations=2,max_provider_calls_per_job=20)
    monkeypatch.setattr(settings_service,'effective',lambda:settings)
    class Provider:
        last_kind='research'; last_provider='codex'; last_model='test'; last_prompt_version='test'; last_schema_version='test'; last_raw='{}'; last_validated=True; last_validation_result='validated'; last_validation_error=None
        def __init__(self): self.calls=0
        async def research(self,task): self.calls+=1; return ResearchResponse(institutions=[])
    plan=[{'id':0,'status':'pending','locality':'Королёв','category':'библиотека','iterations':2}]
    with factory.begin() as s:
        j=ResearchJob(task='поиск',provider='codex',requested_locality='Королёв',status='RUNNING',kind='discovery',result={'search_plan':plan}); s.add(j); s.flush(); jid=j.id
    provider=Provider(); asyncio.run(research_runner._discover(provider,jid,jid,10,{'search_plan':plan},[]))
    assert provider.calls<=1

def test_legacy_job_marks_discovery_done(tmp_path,monkeypatch):
    from app import research_runner, settings_service
    from app.codex_provider import ResearchResponse
    e=create_engine('sqlite:///'+(tmp_path/'legacy.db').as_posix()); Base.metadata.create_all(e); factory=sessionmaker(bind=e)
    monkeypatch.setattr(research_runner,'SessionLocal',factory); monkeypatch.setattr(settings_service,'effective',lambda:dict(settings_service.DEFAULTS))
    class Provider:
        last_kind='research'; last_provider='codex'; last_model='test'; last_prompt_version='test'; last_schema_version='test'; last_raw='{}'; last_validated=True; last_validation_result='validated'; last_validation_error=None
        async def research(self,task): return ResearchResponse(institutions=[])
    with factory.begin() as s:
        j=ResearchJob(task='поиск',provider='codex',requested_locality='Королёв',status='RUNNING',kind='discovery'); s.add(j); s.flush(); jid=j.id
    asyncio.run(research_runner._discover(Provider(),jid,jid,10,{},[]))
    with factory() as s: assert s.get(ResearchJob,jid).result.get('discovery_done') is True
