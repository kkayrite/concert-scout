# -*- coding: utf-8 -*-
"""Преемственность исследовательских заданий и чередование этапов (P0).

Живая приёмка показала: дочернее задание брало ``identified``/``events_done``
из собственного пустого контекста вместо результатов корневого исследования,
а discovery израсходовал весь бюджет загрузок до начала содержательного
этапа (event_calls=0 при 40/40 загрузках). Проверки ниже выполняются без сети.
"""
import asyncio
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import job_states, research_runner, settings_service
from app.codex_provider import EventItem, EventResponse, ResearchResponse
from app.database import Base
from app.models import Institution
from app.research_models import (InstitutionCandidate, ProviderCall,
                                 ResearchBacklog, ResearchJob, SourceDocument)
from app.timeutil import utcnow

QUOTE = ('В Губернской библиотеке в Королёве представили концерт '
         'учащихся музыкальной школы.')
EVENT_URL = 'https://example.org/news/concert'


def _settings(**overrides):
    base = dict(settings_service.DEFAULTS)
    base.update(overrides)
    return base


class ScriptedProvider:
    last_kind = 'research'
    last_provider = 'codex'
    last_model = 'test'
    last_prompt_version = 'test'
    last_schema_version = 'test'
    last_validation_result = 'validated'
    last_validation_error = None
    last_validated = True
    last_raw = '{}'
    last_attempt_failures = []
    last_attempt_started = True
    fallback_reserve = None

    def __init__(self, responses=(), events=()):
        self.responses = list(responses)
        self.events = list(events)
        self.calls = 0
        self.event_calls = 0

    async def research(self, task):
        self.calls += 1
        if self.responses:
            return self.responses.pop(0)
        return ResearchResponse.model_validate({'institutions': []})

    async def research_events(self, task):
        self.event_calls += 1
        if self.events:
            return self.events.pop(0)
        return EventResponse.model_validate({'events': []})

    async def analyze_image(self, image):
        raise RuntimeError('not used')


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///' + (tmp_path / 'continuity.db').as_posix())
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(research_runner, 'SessionLocal', factory)
    monkeypatch.setattr('app.settings_service.effective', lambda: _settings())
    return engine, factory


def _forbid_network(monkeypatch):
    async def forbidden(url):
        raise AssertionError('сеть не должна вызываться: ' + str(url))
    monkeypatch.setattr(research_runner, 'load_document', forbidden)


def _root_with_institution(factory):
    with factory.begin() as s:
        inst = Institution(name='Губернская библиотека', category='библиотека',
                           locality='Королёв')
        s.add(inst)
        s.flush()
        root = ResearchJob(provider='codex', model='t', task='поиск площадок',
                           requested_locality='Королёв',
                           status=job_states.PARTIALLY_COMPLETED,
                           kind='discovery',
                           result={'identified': [{'institution_id': inst.id,
                                                   'name': inst.name,
                                                   'locality': 'Королёв',
                                                   'candidate_id': None}],
                                   'events_done': [],
                                   'discovery_done': True})
        s.add(root)
        s.flush()
        # result собирается только с фактическим ID: JSON-колонки мутируются
        # in-place не детектируется SQLAlchemy (см. комментарий в _discover).
        return root.id, inst.id


def _saved_event_document(factory):
    with factory.begin() as s:
        doc = SourceDocument(url=EVENT_URL, canonical_url=EVENT_URL,
                             load_status='загружен', checksum='ev',
                             text=QUOTE + ' В программе рояль.',
                             fetched_at=utcnow())
        s.add(doc)
        s.flush()
        return doc.id


def _child(factory, root_id, *, result=None, status=job_states.QUEUED):
    with factory.begin() as s:
        child = ResearchJob(provider='codex', model='t', task='продолжение',
                            requested_locality='Королёв', status=status,
                            kind='backlog', parent_job_id=root_id,
                            attempt_count=0, next_attempt_at=utcnow(),
                            result=result if result is not None else {})
        s.add(child)
        s.flush()
        return child.id


def test_child_job_inherits_root_research_results(env, monkeypatch, tmp_path):
    """§16.5/§16.6: дочернее задание получает учреждения корневого
    исследования; перезапуск (RUNNING → recover_interrupted → QUEUED) не
    нарушает преемственность и не повторяет выполненные этапы."""
    engine, factory = env
    _forbid_network(monkeypatch)
    _saved_event_document(factory)
    root_id, inst_id = _root_with_institution(factory)
    # Симуляция прерванного выполнения: задание «упало» в RUNNING.
    child_id = _child(factory, root_id, status=job_states.RUNNING)
    assert research_runner.recover_interrupted() >= 1
    provider = ScriptedProvider(events=[EventResponse(events=[
        EventItem(url=EVENT_URL, quotation=QUOTE, subject_anchor='Губернск')])])
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: provider)
    asyncio.run(research_runner.execute_job(child_id, tmp_path))
    with factory() as s:
        from app.research_models import Evidence
        child = s.get(ResearchJob, child_id)
        diag = f"child={child.status} error={(child.error or '')[:400]!r}"
        assert s.scalar(select(func.count()).select_from(Evidence)) == 1, diag
        child = s.get(ResearchJob, child_id)
        root = s.get(ResearchJob, root_id)
        assert child.status == job_states.COMPLETED
        # Отметка о выполненном направлении видна КОРНЕВУ заданию.
        assert inst_id in (root.result or {}).get('events_done', [])
        assert provider.event_calls == 1


def test_second_child_does_not_repeat_completed_events(env, monkeypatch, tmp_path):
    """§16.9: продолжение не создаёт дубликаты утверждений/доказательств
    и не начинает выполненные этапы заново."""
    engine, factory = env
    _forbid_network(monkeypatch)
    _saved_event_document(factory)
    root_id, inst_id = _root_with_institution(factory)
    provider = ScriptedProvider(events=[EventResponse(events=[
        EventItem(url=EVENT_URL, quotation=QUOTE, subject_anchor='Губернск')])])
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: provider)
    first = _child(factory, root_id)
    asyncio.run(research_runner.execute_job(first, tmp_path))
    second = _child(factory, root_id)
    asyncio.run(research_runner.execute_job(second, tmp_path))
    with factory() as s:
        from app.research_models import Evidence, Claim
        assert s.scalar(select(func.count()).select_from(Evidence)) == 1
        assert s.scalar(select(func.count()).select_from(Claim)) <= 1
        assert provider.event_calls == 1  # второй continuation ничего не повторил
        assert s.get(ResearchJob, second).status == job_states.COMPLETED


def _library_response(count, first_url=1):
    institutions = []
    for n in range(first_url, first_url + count):
        name = f'Городская библиотека номер {n} Королёв'
        institutions.append({
            'name': name, 'category': 'библиотека', 'locality': 'Королёв',
            'address': f'улица Мира {n}',
            'sources': [f'https://example.org/lib/{n}'], 'uncertainty': ''})
    return ResearchResponse.model_validate({'institutions': institutions})


def _page_for(index):
    name = f'Городская библиотека номер {index} Королёв'
    return {'url': f'https://example.org/lib/{index}', 'title': name,
            'text': (f'{name}. Адрес учреждения: улица Мира {index}, Королёв, '
                     'Московская область.'),
            'checksum': f'lib-{index}', 'images': [], 'links': [],
            'content_type': 'text/html', 'page_count': None}


def test_discovery_preserves_budget_for_substantive_research(env, monkeypatch, tmp_path):
    """§16.7/§16.8: discovery не исчерпывает весь ресурс загрузок до начала
    содержательного исследования; этап мероприятий стартует в рамках того же
    запуска, отложенные кандидаты не теряются."""
    engine, factory = env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(max_documents_per_job=4,
                                          document_research_reserve=2))
    seen = []

    async def fake_load(url):
        seen.append(url)
        index = int(url.rsplit('/', 1)[-1])
        return _page_for(index)
    monkeypatch.setattr(research_runner, 'load_document', fake_load)

    async def no_wait(_):
        return None
    monkeypatch.setattr('app.research_runner.asyncio.sleep', no_wait)

    provider = ScriptedProvider(responses=[_library_response(4)])
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: provider)
    with factory.begin() as s:
        job = ResearchJob(provider='codex', model='t', task='поиск библиотек',
                          requested_locality='Королёв',
                          status=job_states.QUEUED, kind='discovery')
        s.add(job)
        s.flush()
        jid = job.id
    asyncio.run(research_runner.execute_job(jid, tmp_path))
    with factory() as s:
        snap = research_budget_snapshot(s, jid)
        assert snap['document_loads'] <= 4  # общий лимит соблюдён
        assert snap['event_calls'] >= 1     # содержательный этап начался
        pending_candidates = s.scalar(
            select(func.count()).select_from(ResearchBacklog).where(
                ResearchBacklog.kind == 'candidate',
                ResearchBacklog.status == 'pending'))
        assert pending_candidates >= 1      # остаток выборки не потерян
        identified = (s.get(ResearchJob, jid).result or {}).get('identified', [])
        assert len(identified) >= 1
        # Discovery остановился на резерве: загружены ровно первые две
        # страницы, остаток выборки передан в очередь, а бюджет сохранён
        # для содержательного этапа (event_calls уже израсходованы выше).
        assert seen == ['https://example.org/lib/1', 'https://example.org/lib/2']


def research_budget_snapshot(session, root):
    from app import research_budget
    return research_budget.snapshot(session, root)


def test_continue_endpoint_resumes_without_rediscovery_and_network(tmp_path):
    """§15: штатное новое задание, связанное с накопленными результатами
    корневого исследования: без повторного discovery, без сетевых загрузок
    сохранённых документов, с новым бюджетом и без сброса исходного."""
    import os
    import subprocess
    import sys
    env = dict(os.environ,
               DATABASE_URL='sqlite:///' + (tmp_path / 'continue.db').as_posix())
    script = r'''
import asyncio
from pathlib import Path
from sqlalchemy import func, select
from app import main, job_states, research_runner
from app.database import SessionLocal
from app.models import Institution
from app.research_models import ResearchJob, SourceDocument, Evidence
from app.codex_provider import EventItem, EventResponse, ResearchResponse
from app.timeutil import utcnow
from fastapi.testclient import TestClient

QUOTE = ('В Губернской библиотеке в Королёве представили концерт '
         'учащихся музыкальной школы.')
EVENT_URL = 'https://example.org/news/concert'

with SessionLocal.begin() as s:
    inst = Institution(name='Губернская библиотека', category='библиотека',
                       locality='Королёв')
    doc = SourceDocument(url=EVENT_URL, canonical_url=EVENT_URL,
                         load_status='загружен', checksum='ev',
                         text=QUOTE + ' В программе рояль.',
                         fetched_at=utcnow())
    s.add_all([inst, doc])
    s.flush()
    root = ResearchJob(provider='codex', model='t', task='поиск площадок',
                       requested_locality='Королёв',
                       status=job_states.PARTIALLY_COMPLETED, kind='discovery',
                       result={'identified': [{'institution_id': inst.id,
                                               'name': inst.name,
                                               'locality': 'Королёв',
                                               'candidate_id': None}],
                               'events_done': [], 'discovery_done': True})
    s.add(root)
    s.flush()
    root_id, inst_id = root.id, inst.id

main.dispatch_due = lambda *a, **k: None
client = TestClient(main.app)
response = client.post(f'/api/research-jobs/{root_id}/continue')
assert response.status_code == 202, response.text
data = response.json()
assert data['continues_root'] == root_id
child_id = data['id']


class ScriptedProvider:
    last_kind = 'research'; last_provider = 'codex'; last_model = 'test'
    last_prompt_version = 'test'; last_schema_version = 'test'
    last_validation_result = 'validated'; last_validation_error = None
    last_validated = True; last_raw = '{}'; last_attempt_failures = []
    last_attempt_started = True; fallback_reserve = None
    self_events = 0

    async def research(self, task):
        raise AssertionError('повторный discovery не допускается')

    async def research_events(self, task):
        self.provider.event_calls += 1
        return EventResponse(events=[EventItem(url=EVENT_URL, quotation=QUOTE,
                                               subject_anchor='Губернск')])

    async def analyze_image(self, image):
        raise AssertionError('изображения не исследуются')


provider = ScriptedProvider()
provider.event_calls = 0
ScriptedProvider.provider = provider
research_runner.ResearchProvider = lambda workdir: provider


async def forbidden(url):
    raise AssertionError('сеть не должна вызываться: ' + str(url))
research_runner.load_document = forbidden

asyncio.run(research_runner.execute_job(child_id, Path('.')))

with SessionLocal() as s:
    child = s.get(ResearchJob, child_id)
    assert child.status == job_states.COMPLETED, (child.status, child.error)
    assert s.scalar(select(func.count()).select_from(Evidence)) == 1
    assert provider.event_calls == 1
    root_after = s.get(ResearchJob, root_id)
    # Корневое задание и его бюджет не тронуты задним числом.
    assert (root_after.result or {}).get('events_done', []) == []
    assert root_after.status == job_states.PARTIALLY_COMPLETED
'''
    subprocess.run([sys.executable, '-c', script], env=env, check=True)
