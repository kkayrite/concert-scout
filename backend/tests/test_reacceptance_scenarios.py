# -*- coding: utf-8 -*-
"""Сценарии повторной независимой приёмки (REACCEPTANCE.md, разделы 1-6).

Фактическое поведение системы, а не наличие полей/функций/инструкций:
продолжение discovery после неполного ответа, известные учреждения,
жёсткие серверные лимиты, рекомендация vs жёсткий лимит, восстановление
многоэтапного исследования, недоступность источника при альтернативных,
NULL-задачи без предмета, контакты нескольких подразделений.
"""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models import Contact, Institution
from app.research_models import (CandidateDocument, ContactCandidate,
                                 InstitutionCandidate, ManualReviewTask,
                                 ResearchJob, SourceDocument)
from app.research_runner import _discover, recover_interrupted
from app.source_verification import identify_candidate, save_document


class ScriptedProvider:
    """Адаптер с контрактом ResearchProvider: записывает промпты и
    возвращает заданные ответы (неполные ответы модели)."""

    last_kind = 'research'
    last_provider = 'codex'
    last_model = 'test'
    last_prompt_version = 'test'
    last_schema_version = 'test'
    last_validation_result = 'validated'
    last_validation_error = None
    last_validated = True
    last_raw = None

    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts = []

    async def research(self, task):
        self.prompts.append(task)
        return self.responses.pop(0)

    async def research_events(self, task):
        return SimpleNamespace(events=[])

    async def analyze_image(self, image):
        raise RuntimeError('not used')


from app.codex_provider import ResearchResponse


def _institutions(*names):
    return ResearchResponse.model_validate({'institutions': [
        {'name': n, 'category': 'библиотека', 'locality': 'Королёв',
         'address': 'улица Мира 15',
         'sources': [f'https://example.org/{i}'],
         'uncertainty': ''} for i, n in enumerate(names)]})


def _job(db, plan, status='QUEUED'):
    job = ResearchJob(provider='codex', model='test',
                      task='Найди учреждения: библиотека. Населённый пункт: Королёв.',
                      requested_locality='Королёв', status=status,
                      kind='discovery',
                      result={'search_plan': plan,
                              'sample_completeness': 'не доказана',
                              'discovery_volume_done': False})
    db.add(job); db.commit(); db.refresh(job)
    return job


@pytest.fixture
def runner_env(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///' + (tmp_path / 'sc.db').as_posix())
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr('app.research_runner.SessionLocal', factory)
    monkeypatch.setattr('app.research_runner._process_candidate',
                        lambda job_id, candidate_id: asyncio.sleep(0, result=([], [])))
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: {'max_provider_calls_per_job': 30,
                                 'max_documents_per_job': 40,
                                 'batch_size': 10, 'provider_mode': 'codex',
                                 'retry_base_seconds': 5,
                                 'retry_max_seconds': 60,
                                 'retry_jitter': 0.2,
                                 'cooldown_seconds': 60,
                                 'max_parallel_jobs': 1})
    return engine, factory


def test_discovery_continues_after_incomplete_response(runner_env):
    engine, factory = runner_env
    with factory() as db:
        job = _job(db, [{'id': 0, 'locality': 'Королёв', 'category': 'библиотека',
                         'status': 'pending'},
                        {'id': 1, 'locality': 'Королёв', 'category': 'музей',
                         'status': 'pending'}])
        job_id = job.id
    empty = _institutions()
    provider = ScriptedProvider([_institutions('Библиотека № 1'), empty, empty,
                                 _institutions('Музей № 2'), empty, empty])
    used = asyncio.run(_discover(provider, job_id, job_id, 10,
                                 {'search_plan': [
                                     {'id': 0, 'status': 'pending'},
                                     {'id': 1, 'status': 'pending'}]}, []))
    with factory() as db:
        job = db.get(ResearchJob, job_id)
        plan = job.result['search_plan']
        assert len(provider.prompts) == 6  # итерации внутри направлений
        assert all(d['status'] == 'done' for d in plan)
        assert job.result['discovery_volume_done'] is True
        assert job.result['sample_completeness'] == 'не доказана'
        names = set(db.scalars(select(InstitutionCandidate.name)).all())
        assert names == {'Библиотека № 1', 'Музей № 2'}


def test_known_institutions_used_and_not_reprocessed(runner_env):
    engine, factory = runner_env
    with factory() as db:
        job = _job(db, [{'id': 0, 'locality': 'Королёв', 'category': 'библиотека',
                         'status': 'pending'},
                        {'id': 1, 'locality': 'Королёв', 'category': 'музей',
                         'status': 'pending'}])
        job_id = job.id
    empty = _institutions()
    provider = ScriptedProvider([_institutions('Библиотека № 1'), empty, empty,
                                 _institutions('Библиотека № 1'), empty, empty])
    asyncio.run(_discover(provider, job_id, job_id, 10,
                          {'search_plan': [
                              {'id': 0, 'status': 'pending'},
                              {'id': 1, 'status': 'pending'}]}, []))
    assert 'Библиотека № 1' in provider.prompts[3]  # известные в промпте
    with factory() as db:
        names = db.scalars(select(InstitutionCandidate.name)).all()
        assert names.count('Библиотека № 1') == 1  # повтор не дублируется


def test_hard_provider_call_limit_enforced(runner_env, monkeypatch):
    engine, factory = runner_env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: {'max_provider_calls_per_job': 2,
                                 'max_documents_per_job': 40,
                                 'batch_size': 10})
    with factory() as db:
        job = _job(db, [{'id': i, 'locality': 'Королёв', 'category': 'кат',
                         'status': 'pending'} for i in range(3)])
        job_id = job.id
    provider = ScriptedProvider([_institutions(f'Учр {i}') for i in range(3)])
    asyncio.run(_discover(provider, job_id, job_id, 10,
                          {'search_plan': [{'id': i, 'status': 'pending'}
                                           for i in range(3)]}, []))
    assert len(provider.prompts) == 2  # жёсткий серверный лимит достигнут
    with factory() as db:
        job = db.get(ResearchJob, job_id)
        assert job.result.get('research_limit_reached') is True
        assert job.result['discovery_volume_done'] is False


def test_model_ignores_recommendation_server_keeps_all(runner_env):
    engine, factory = runner_env
    with factory() as db:
        job = _job(db, [{'id': 0, 'locality': 'Королёв', 'category': 'библиотека',
                         'status': 'pending'}])
        job_id = job.id
    names = [f'Учр {i}' for i in range(6)]
    empty = _institutions()
    provider = ScriptedProvider([_institutions(*names), empty, empty])
    asyncio.run(_discover(provider, job_id, job_id, 10,
                          {'search_plan': [{'id': 0, 'status': 'pending'}]}, []))
    with factory() as db:
        saved = set(db.scalars(select(InstitutionCandidate.name)).all())
        assert saved == set(names)  # рекомендация проигнорирована — всё сохранено


def test_recovery_multi_step_discovery(runner_env):
    engine, factory = runner_env
    with factory() as db:
        job = _job(db, [{'id': 0, 'locality': 'Королёв', 'category': 'а',
                         'status': 'done'},
                        {'id': 1, 'locality': 'Королёв', 'category': 'б',
                         'status': 'pending'}], status='RUNNING')
        job_id = job.id
    recover_interrupted()
    with factory() as db:
        assert db.get(ResearchJob, job_id).status != 'RUNNING'
    empty = _institutions()
    provider = ScriptedProvider([_institutions('Музей № 2'), empty, empty])
    asyncio.run(_discover(provider, job_id, job_id, 10,
                          {'search_plan': [
                              {'id': 0, 'status': 'done'},
                              {'id': 1, 'status': 'pending'}]}, []))
    assert len(provider.prompts) == 3  # выполненное направление не повторено
    with factory() as db:
        plan = db.get(ResearchJob, job_id).result['search_plan']
        assert plan[0]['status'] == 'done' and plan[1]['status'] == 'done'


def test_null_unclear_subject_tasks_stay_open(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path / 'null.db').as_posix())
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        cand = InstitutionCandidate(name='Центральная городская библиотека',
                                    category='библиотека', locality='Королёв',
                                    address='улица Мира 15')
        db.add(cand); db.flush()
        doc = SourceDocument(url='https://example.org/a',
                             canonical_url='https://example.org/a',
                             title=cand.name,
                             text='Центральная городская библиотека Королёв '
                                  'улица Мира 15', load_status='загружен')
        db.add(doc); db.flush()
        task = ManualReviewTask(document_id=doc.id, candidate_id=cand.id,
                                reason='Заметка оператора',
                                question='Уточнить предмет проверки позже',
                                potential_value='Не определён', status='ожидает')
        db.add(task); db.flush(); task_id = task.id
        assert identify_candidate(db, cand, doc, 'Королёв') is not None
        db.refresh(task)
        assert task.status == 'ожидает'  # идентификация не закрывает
        content = {'url': 'https://example.org/a', 'title': cand.name,
                   'text': 'x', 'checksum': 'zzz', 'images': [], 'links': []}
        save_document(db, cand, content)
        db.refresh(task)
        assert task.status == 'ожидает'  # загрузка не закрывает


def test_multi_branch_contacts_are_candidates(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path / 'mb.db').as_posix())
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        cand = InstitutionCandidate(name='Библиотека городская № 1',
                                    category='библиотека', locality='Королёв',
                                    address='улица Мира 15')
        db.add(cand); db.flush()
        doc = SourceDocument(
            url='https://example.org/mb', canonical_url='https://example.org/mb',
            title=cand.name,
            text='Библиотека городская № 1. Королёв. улица Мира 15. '
                 'Телефон филиала Северный +7 495 111-22-33. '
                 'Телефон филиала Южный +7 495 444-55-66. '
                 'Телефон головной организации +7 495 777-88-99.',
            load_status='загружен')
        db.add(doc); db.flush()
        institution = identify_candidate(db, cand, doc, 'Королёв')
        db.flush()
        assert institution is not None
        contacts = db.query(Contact).filter_by(
            institution_id=institution.id).all()
        assert contacts == []  # ничего не считается подтверждённым контактом
        cands = db.query(ContactCandidate).filter_by(
            institution_id=institution.id).all()
        phones = {c.phone for c in cands if c.phone}
        assert phones == {'+7 495 111-22-33', '+7 495 444-55-66',
                          '+7 495 777-88-99'}
        hints = {c.phone: c.affiliation_hint for c in cands if c.phone}
        assert hints['+7 495 777-88-99'] == 'головная организация'
        task = db.query(ManualReviewTask).filter_by(
            claim_subject='контакты').first()
        assert task is not None


def test_unavailable_source_alternatives_continue(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///' + (tmp_path / 'alt.db').as_posix())
    Base.metadata.create_all(engine)
    from app import research_runner
    real_load = research_runner.load_document

    async def flaky_load(url):
        if 'bad' in url:
            raise httpx.ConnectError('network unreachable')
        # Контролируемый источник без сети: достаточное содержимое для
        # идентификации (имя/населённый пункт/адрес/категория в тексте).
        return {'url': url,
                'title': 'Центральная городская библиотека',
                'text': ('Центральная городская библиотека Королёв '
                         'улица Мира 15 библиотека'),
                'checksum': 'ggg', 'images': [], 'links': []}

    monkeypatch.setattr(research_runner, 'load_document', flaky_load)
    monkeypatch.setattr(research_runner, 'SessionLocal', sessionmaker(bind=engine))
    with Session(engine) as db:
        cand_bad = InstitutionCandidate(name='Библиотека плохая',
                                        category='библиотека', locality='Королёв',
                                        address='улица Мира 15')
        cand_good = InstitutionCandidate(name='Центральная городская библиотека',
                                         category='библиотека', locality='Королёв',
                                         address='улица Мира 15')
        db.add_all([cand_bad, cand_good]); db.flush()
        doc_bad = SourceDocument(url='https://bad.example.org/a',
                                 canonical_url='https://bad.example.org/a',
                                 title=cand_bad.name, text='x',
                                 load_status='не загружен')
        doc_good = SourceDocument(
            url='https://good.example.org/b',
            canonical_url='https://good.example.org/b',
            title='Центральная городская библиотека',
            text='Центральная городская библиотека Королёв улица Мира 15 '
                 'библиотека', load_status='загружен')
        db.add_all([doc_bad, doc_good]); db.flush()
        db.add_all([CandidateDocument(candidate_id=cand_bad.id,
                                      document_id=doc_bad.id),
                    CandidateDocument(candidate_id=cand_good.id,
                                      document_id=doc_good.id)])
        job = ResearchJob(provider='codex', model='t', task='t',
                          requested_locality='Королёв', status='RUNNING',
                          kind='discovery')
        db.add(job); db.commit(); db.refresh(job)
        job_id, bad_id, good_id = job.id, cand_bad.id, cand_good.id
    from app.research_runner import _process_candidate
    identified_bad, problems_bad = asyncio.run(_process_candidate(job_id, bad_id))
    assert problems_bad  # материалы сохранены для ручной проверки
    with Session(engine) as db:
        task = db.query(ManualReviewTask).filter_by(candidate_id=bad_id).first()
        assert task is not None  # задача ручной проверки при недоступности
    identified_good, problems_good = asyncio.run(
        _process_candidate(job_id, good_id))
    assert identified_good  # исследование продолжается по альтернативам
