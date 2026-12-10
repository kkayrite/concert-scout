from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.database import Base
from app import models, research_models
from app.research_models import InstitutionCandidate, SourceDocument, ManualReviewTask
from app.source_verification import category_supported, identify_candidate

def test_military_hospital_requires_military_evidence():
    assert category_supported('военный госпиталь', 'Частный госпиталь Здоровье') is False

def test_identity_confirmation_must_not_close_piano_review(tmp_path):
    engine=create_engine('sqlite:///'+(tmp_path/'acceptance.db').as_posix())
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        candidate=InstitutionCandidate(name='Центральная городская библиотека',category='библиотека',locality='Королёв',address='улица Мира 15')
        db.add(candidate); db.flush()
        document=SourceDocument(url='https://example.org/contacts',canonical_url='https://example.org/contacts',title=candidate.name,text='Центральная городская библиотека Королёв улица Мира 15',load_status='загружен')
        other=SourceDocument(url='https://example.org/photo',canonical_url='https://example.org/photo',load_status='не загружен')
        db.add_all([document,other]); db.flush()
        task=ManualReviewTask(document_id=other.id,candidate_id=candidate.id,reason='Фотография недоступна',question='Есть ли акустическое пианино?',potential_value='Инструмент',status='ожидает')
        db.add(task); db.flush()
        assert identify_candidate(db,candidate,document,'Королёв') is not None
        db.refresh(task)
        assert task.status=='ожидает'

def test_identification_extracts_official_contact(tmp_path):
    engine=create_engine('sqlite:///'+(tmp_path/'contacts.db').as_posix()); Base.metadata.create_all(engine)
    with Session(engine) as db:
        candidate=InstitutionCandidate(name='Центральная городская библиотека',category='библиотека',locality='Королёв',address='улица Мира 15')
        db.add(candidate); db.flush()
        doc=SourceDocument(url='https://example.org/contacts',canonical_url='https://example.org/contacts',title=candidate.name,text='Центральная городская библиотека Королёв улица Мира 15 Телефон +7 495 123-45-67',load_status='загружен')
        db.add(doc); db.flush(); institution=identify_candidate(db,candidate,doc,'Королёв'); db.flush()
        assert institution is not None
        assert db.query(models.Contact).filter_by(institution_id=institution.id).count()>0

def test_query_limit_changes_persisted_search_job(monkeypatch):
    import asyncio
    from app.main import search
    from app.schemas import SearchRequest
    from app.database import SessionLocal
    from app.research_models import ResearchJob
    monkeypatch.setattr('app.main.dispatch_due',lambda *_:None)
    with SessionLocal() as db:
        first=asyncio.run(search(SearchRequest(localities=['Королёв'],categories=['библиотека'],query_limit=1),db))
        second=asyncio.run(search(SearchRequest(localities=['Королёв'],categories=['библиотека'],query_limit=99),db))
        one=db.get(ResearchJob,first['job_ids'][0]); many=db.get(ResearchJob,second['job_ids'][0])
        assert one.task!=many.task

def test_batch_size_does_not_limit_discovery_prompt():
    from app.opencode_provider import OpenCodeProvider
    from app.codex_provider import ResearchResponse
    provider=OpenCodeProvider('.')
    provider.limit=10
    prompt=provider._prompt('Найди все библиотеки',ResearchResponse)
    assert 'Верни не более 10 объектов' not in prompt

def test_last_completed_call_is_not_current_executor():
    from datetime import datetime
    from app.database import SessionLocal
    from app.research_models import ProviderCall
    from app.provider_router import provider_status
    with SessionLocal.begin() as db:
        db.add(ProviderCall(kind='research',provider='codex',model='test',status='success',finished_at=datetime.utcnow()))
    assert provider_status()['current_executor'] is None
