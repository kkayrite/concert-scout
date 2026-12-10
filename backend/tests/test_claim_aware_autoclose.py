"""Claim-aware auto-close of manual review tasks and defect regressions.

Дополняют тесты независимой приёмки (test_independent_acceptance.py):
проверяют правила закрытия задач по утверждению (claim_subject), сохранение
задач о других утверждениях при загрузке источника, извлечение контактов с
раздельной проверкой филиала/головной организации, сохранение query_limit
и семантику current_executor.
"""
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Contact
from app.research_models import (InstitutionCandidate, ManualReviewAction,
                                 ManualReviewTask, ProviderCall, ResearchJob,
                                 SourceDocument)
from app.source_issues import auto_close_tasks, record_failure
from app.source_verification import identify_candidate, save_document


def _engine(tmp_path, name):
    engine = create_engine('sqlite:///' + (tmp_path / name).as_posix())
    Base.metadata.create_all(engine)
    return engine


def _candidate_and_docs(engine):
    with Session(engine) as s:
        cand = InstitutionCandidate(
            name='Московская губернская универсальная библиотека',
            category='библиотека', locality='Королёв',
            address='проспект Королёва, 24', status='ожидает обработки')
        s.add(cand); s.flush()
        doc = SourceDocument(
            url='https://example.org/contacts',
            canonical_url='https://example.org/contacts',
            title=cand.name,
            text=(f'{cand.name}. Королёв. проспект Королёва, 24. Библиотека. '
                  'Телефон +7 495 123-45-67'),
            load_status='загружен', checksum='ccc')
        dead = SourceDocument(url='https://example.org/dead',
                              canonical_url='https://example.org/dead',
                              load_status='не загружен')
        s.add_all([doc, dead]); s.flush()
        s.commit()
        return cand.id, doc.id, dead.id


def test_identification_task_closed_by_identity_confirmation(tmp_path):
    engine = _engine(tmp_path, 'ca1.db')
    cand_id, doc_id, _ = _candidate_and_docs(engine)
    with Session(engine) as s:
        cand = s.get(InstitutionCandidate, cand_id)
        doc = s.get(SourceDocument, doc_id)
        task = ManualReviewTask(document_id=doc.id, candidate_id=cand_id,
                                reason='адрес отличается',
                                question='Это то же учреждение?',
                                potential_value='Идентификация',
                                claim_subject='идентификация')
        s.add(task); s.commit(); task_id = task.id
        assert identify_candidate(s, cand, doc, 'Королёв') is not None
        s.commit(); s.refresh(task)
        assert task.status == 'выполнено'
        actions = s.scalars(select(ManualReviewAction).where(
            ManualReviewAction.task_id == task_id)).all()
        assert len(actions) == 1


def test_concert_task_survives_source_load(tmp_path):
    engine = _engine(tmp_path, 'ca2.db')
    _, doc_id, dead_id = _candidate_and_docs(engine)
    with Session(engine) as s:
        task = ManualReviewTask(document_id=dead_id, candidate_id=1,
                                reason='ошибка анализа',
                                question='Откройте публикацию и проверьте, '
                                         'состоялся ли концерт',
                                potential_value='Подтверждение концертной '
                                                'деятельности',
                                claim_subject='состояние концерта')
        s.add(task); s.commit(); task_id = task.id
        content = {'url': 'https://example.org/dead', 'title': 'x',
                   'text': 'y', 'checksum': 'ddd', 'images': [], 'links': []}
        cand = InstitutionCandidate(
            name='x', category='y', locality='z', status='ожидает обработки')
        s.add(cand); s.flush()
        save_document(s, cand, content)
        s.commit(); s.refresh(task)
        assert task.status == 'ожидает'


def test_manual_content_task_survives_source_load(tmp_path):
    engine = _engine(tmp_path, 'ca3.db')
    _, doc_id, dead_id = _candidate_and_docs(engine)
    with Session(engine) as s:
        task = ManualReviewTask(document_id=dead_id, candidate_id=1,
                                reason='ручная заметка',
                                question='Проверьте фотографию и видимые '
                                         'признаки инструмента',
                                potential_value='Сведения об инструменте')
        s.add(task); s.commit(); task_id = task.id
        cand = InstitutionCandidate(
            name='x', category='y', locality='z', status='ожидает обработки')
        s.add(cand); s.flush()
        content = {'url': 'https://example.org/dead', 'title': 'x',
                   'text': 'y', 'checksum': 'eee', 'images': [], 'links': []}
        save_document(s, cand, content)
        s.commit(); s.refresh(task)
        assert task.status == 'ожидает'


def test_availability_task_closed_by_source_load(tmp_path):
    engine = _engine(tmp_path, 'ca4.db')
    _, _, dead_id = _candidate_and_docs(engine)
    with Session(engine) as s:
        task = ManualReviewTask(document_id=dead_id, candidate_id=1,
                                reason='robots.txt запрещает загрузку',
                                question='Откройте источник и проверьте',
                                potential_value='Подтверждение',
                                claim_subject='доступность источника')
        s.add(task); s.commit(); task_id = task.id
        cand = InstitutionCandidate(
            name='x', category='y', locality='z', status='ожидает обработки')
        s.add(cand); s.flush()
        content = {'url': 'https://example.org/dead', 'title': 'x',
                   'text': 'y', 'checksum': 'fff', 'images': [], 'links': []}
        save_document(s, cand, content)
        s.commit(); s.refresh(task)
        assert task.status == 'выполнено'


def test_contacts_extracted_with_branch_review(tmp_path):
    engine = _engine(tmp_path, 'ca5.db')
    with Session(engine) as s:
        cand = InstitutionCandidate(
            name='Центральная городская библиотека Королёва',
            category='библиотека', locality='Королёв',
            address='улица Терешковой, 1', status='ожидает обработки')
        s.add(cand); s.flush()
        doc = SourceDocument(
            url='https://example.org/branch',
            canonical_url='https://example.org/branch',
            title='Центральная городская библиотека Королёва — филиал',
            text='Центральная городская библиотека Королёва. Королёв. '
                 'улица Терешковой, 1. Библиотека. Телефон +7 495 123-45-67 '
                 'почта library@example.org',
            load_status='загружен', checksum='ggg')
        s.add(doc); s.flush()
        institution = identify_candidate(s, cand, doc, 'Королёв')
        s.commit()
        assert institution is not None
        # Страница-филиал: контакты остаются кандидатами ручной проверки
        # (обнаружение ≠ подтверждение принадлежности).
        contacts = s.scalars(select(Contact).where(
            Contact.institution_id == institution.id)).all()
        assert contacts == []
        from app.research_models import ContactCandidate
        candidates = s.scalars(select(ContactCandidate).where(
            ContactCandidate.institution_id == institution.id,
            ContactCandidate.status == 'не подтверждён')).all()
        assert {c.phone for c in candidates if c.phone} == {'+7 495 123-45-67'}
        assert {c.email for c in candidates if c.email} == {'library@example.org'}
        assert all(c.source_url == doc.url for c in candidates)
        task = s.scalar(select(ManualReviewTask).where(
            ManualReviewTask.claim_subject == 'контакты'))
        assert task is not None  # раздельная проверка филиала


def test_query_limit_persisted(tmp_path, monkeypatch):
    import asyncio
    from app.main import search
    from app.schemas import SearchRequest
    monkeypatch.setattr('app.main.dispatch_due', lambda *_: None)
    from app.database import SessionLocal
    with SessionLocal() as db:
        result = asyncio.run(search(
            SearchRequest(localities=['Королёв'], categories=['библиотека'],
                          query_limit=7), db))
        job = db.get(ResearchJob, result['job_ids'][0])
        assert job.query_limit == 7
        assert 'не более 7 поисковых направлений' in job.task
        plan = (job.result or {}).get('search_plan') or []
        assert len(plan) == 1  # 1 locality × 1 category, план сохраняется


def test_current_executor_only_for_active_call():
    from datetime import datetime, timedelta
    from app.database import SessionLocal
    from app.research_models import ProviderCall
    from app.provider_router import provider_status
    with SessionLocal.begin() as db:
        db.add(ProviderCall(kind='research', provider='codex', model='test',
                            status='success',
                            finished_at=datetime.utcnow() - timedelta(minutes=1)))
        db.add(ProviderCall(kind='research', provider='opencode', model='test2',
                            status='error', finished_at=None))
    status = provider_status()
    assert status['current_executor'] is not None
    assert status['current_executor']['provider'] == 'opencode'
    assert status['last_completed_call'] is not None
    assert status['last_completed_call']['provider'] == 'codex'
    with SessionLocal.begin() as db:
        for call in db.scalars(select(ProviderCall)).all():
            call.finished_at = datetime.utcnow()
    assert provider_status()['current_executor'] is None


def test_record_failure_sets_claim_subject(tmp_path):
    engine = _engine(tmp_path, 'ca6.db')
    with Session(engine) as s:
        cand = InstitutionCandidate(name='x', category='y', locality='z',
                                    status='ожидает обработки')
        s.add(cand); s.flush()
        record_failure(s, cand.id, 1, 'https://example.org/p',
                       ValueError('robots.txt запрещает'), phase='загрузка')
        loading_task = s.scalar(select(ManualReviewTask).where(
            ManualReviewTask.claim_subject == 'доступность источника'))
        assert loading_task is not None
        record_failure(s, cand.id, 1, 'https://example.org/p',
                       ValueError('анализ упал'), phase='анализ')
        concert_task = s.scalar(select(ManualReviewTask).where(
            ManualReviewTask.claim_subject == 'состояние концерта'))
        assert concert_task is not None
