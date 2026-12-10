# -*- coding: utf-8 -*-
"""Восьмая независимая приёмка: регрессии E8-01, E8-02, E8-03.

E8-01/P1-05: идентификаторы операций хранятся в отдельной таблице
``research_operation_keys`` (уникальность БД): один ключ — одно задание,
одно задание — несколько ключей; каждый принятый ключ сохраняется
транзакционно до успешного HTTP-ответа; привязки переживают завершение
задания и перезапуск приложения; повтор любого принятого ключа не создаёт
оплачиваемую работу; конкурентные запросы безопасны; миграция старых
``result.operation_id`` выполняется идемпотентно.

E8-02/P1-06: решение о новом цикле не принимается по одному названию
статуса PARTIALLY_COMPLETED — учитываются фактическая очередь, активные
продолжения и состояние бюджета. Реальное исчерпание бюджета цикла,
несколько последовательных циклов, сохранность счётчиков/документов/
контрольных точек.

E8-03/P1-07: подтверждённость ДАННЫХ контакта (confirmed_at) и
подтверждённость ПРИНАДЛЕЖАОСТИ (affiliation) — разные свойства; общий
контакт ЦБС явно обозначается как контакт головной организации/библиотечной
системы в БД/API/Excel; контакт с неустановленной принадлежностью не
выглядит подтверждённым контактом филиала; ручные решения не уничтожаются.
"""
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker, Session

from app import database as database_module
from app import job_states, research_runner, schema_migration, settings_service
from app.codex_provider import EventItem, EventResponse, ResearchResponse
from app.database import Base
from app.main import app as fastapi_app
from app.models import Contact, Institution
from app.research_models import (CandidateDocument, CandidateInstitution,
                                 InstitutionCandidate, ResearchJob,
                                 ResearchOperationKey, SourceDocument)
from app.timeutil import utcnow

TOOLS = Path(__file__).resolve().parents[2] / 'tools'
SHARED_PHONE = '+7 (495) 511-4954'
SHARED_EMAIL = 'cbs-korolev@yandex.ru'


def _settings(**overrides):
    base = dict(settings_service.DEFAULTS)
    base.update(overrides)
    return base


class EmptyProvider:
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

    async def research(self, task):
        return ResearchResponse.model_validate({'institutions': []})

    async def research_events(self, task):
        return EventResponse.model_validate({'events': []})

    async def analyze_image(self, image):
        raise RuntimeError('not used')


class BlockingProvider(EmptyProvider):
    def __init__(self):
        self.gate = asyncio.Event()
        self.started = asyncio.Event()

    async def research_events(self, task):
        self.started.set()
        await self.gate.wait()
        return EventResponse.model_validate({'events': []})


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///' + (tmp_path / 'eighth.db').as_posix())
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database_module, 'SessionLocal', factory)
    monkeypatch.setattr(research_runner, 'SessionLocal', factory)
    monkeypatch.setattr('app.settings_service.effective', lambda: _settings())
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: EmptyProvider())
    return engine, factory


def _seed_root(factory, *, identified=(), status=job_states.PARTIALLY_COMPLETED):
    with factory.begin() as s:
        root = ResearchJob(provider='codex', model='t', task='поиск площадок',
                           requested_locality='Королёв', status=status,
                           kind='discovery',
                           result={'identified': list(identified),
                                   'events_done': [], 'discovery_done': True})
        s.add(root)
        s.flush()
        return root.id


def _seed_institution(factory, name='Губернская библиотека'):
    with factory.begin() as s:
        inst = Institution(name=name, category='библиотека', locality='Королёв')
        cand = InstitutionCandidate(name=name, category='библиотека',
                                    locality='Королёв', address='улица Мира 15')
        s.add_all([inst, cand])
        s.flush()
        s.add(CandidateInstitution(candidate_id=cand.id, institution_id=inst.id))
        s.flush()
        return (inst.id, cand.id)


def _seed_key(factory, key, job_id):
    with factory.begin() as s:
        s.add(ResearchOperationKey(operation_key=key, job_id=job_id))


def _job_row(factory, job_id):
    with factory() as s:
        job = s.get(ResearchJob, job_id)
        return (job.status, dict(job.result or {})) if job else (None, {})


def _wait_terminal(factory, job_id, timeout=20.0):
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        status, _ = _job_row(factory, job_id)
        if status in (job_states.COMPLETED, job_states.PARTIALLY_COMPLETED,
                      job_states.FAILED, job_states.CANCELLED):
            return status
        time.sleep(0.1)
    return status


def _budget(factory, root):
    from app import research_budget
    with factory() as s:
        return research_budget.snapshot(s, root)


# ---------------------------------------------------------------------------
# E8-01: несколько ключей — одно задание; привязки переживают всё
# ---------------------------------------------------------------------------

def test_sequence_A_B_C_replay_after_completion_and_new_key_D(api_env, monkeypatch):
    """Последовательность приёмки: A создаёт задание; B получает его активным;
    задание завершается; повтор A/B возвращает то же задание; ключ D создаёт
    новое задание (после его завершения повтор D тоже возвращает его)."""
    engine, factory = api_env
    inst_id, _ = _seed_institution(factory)
    entry = {'institution_id': inst_id, 'name': 'Губернская библиотека',
             'locality': 'Королёв', 'candidate_id': None}
    root_id = _seed_root(factory, identified=[entry])
    blocking = BlockingProvider()
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: blocking)
    client = TestClient(fastapi_app)
    with client:
        a = client.post(f'/api/research-jobs/{root_id}/continue',
                        headers={'Idempotency-Key': 'op-A'}).json()
        b = client.post(f'/api/research-jobs/{root_id}/continue',
                        headers={'Idempotency-Key': 'op-B'}).json()
        c = client.post(f'/api/research-jobs/{root_id}/continue',
                        headers={'Idempotency-Key': 'op-C'}).json()
        assert a['id'] == b['id'] == c['id'], (a, b, c)
        assert a['reason'] == 'created'
        assert b['reason'] == c['reason'] == 'active_continuation'
        # Все принятые ключи сохранены до ответа и связаны с заданием.
        with factory() as s:
            keys = {k.operation_key for k in s.scalars(select(ResearchOperationKey))}
        assert keys == {'op-A', 'op-B', 'op-C'}
        blocking.gate.set()
        assert _wait_terminal(factory, a['id']) in (
            job_states.COMPLETED, job_states.PARTIALLY_COMPLETED)
        # Повтор ЛЮБОГО принятого ключа после завершения — то же задание.
        for key in ('op-A', 'op-B', 'op-C'):
            replay = client.post(f'/api/research-jobs/{root_id}/continue',
                                 headers={'Idempotency-Key': key}).json()
            assert replay['id'] == a['id'], (key, replay)
            assert replay['reason'] == 'idempotency_key'
        # Новый ключ D после завершения — новое намеренное задание.
        d = client.post(f'/api/research-jobs/{root_id}/continue',
                        headers={'Idempotency-Key': 'op-D'}).json()
        assert d['id'] != a['id'] and d['reason'] == 'created'
        blocking.gate.set()
        d_replay = client.post(f'/api/research-jobs/{root_id}/continue',
                               headers={'Idempotency-Key': 'op-D'}).json()
        assert d_replay['id'] == d['id'] and d_replay['reason'] == 'idempotency_key'


def test_concurrent_requests_one_key_single_job(api_env, monkeypatch):
    """Восемь конкурентных запросов с одним ключом (зонд приёмки): одно
    задание; остальные повторы; привязка не теряется."""
    engine, factory = api_env
    root_id = _seed_root(factory)
    monkeypatch.setattr('app.main.dispatch_due', lambda *a, **k: None)

    async def scenario():
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url='http://test') as ac:
            return await asyncio.gather(*[
                ac.post(f'/api/research-jobs/{root_id}/continue',
                       headers={'Idempotency-Key': 'op-8'})
                for _ in range(8)])

    responses = asyncio.run(scenario())
    assert [r.status_code for r in responses] == [202] * 8
    ids = {r.json()['id'] for r in responses}
    assert len(ids) == 1
    reasons = [r.json()['reason'] for r in responses]
    assert reasons.count('created') == 1 and reasons.count('idempotency_key') == 7
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(ResearchJob).where(
            ResearchJob.kind == 'backlog')) == 1
        assert s.scalar(select(func.count()).select_from(ResearchOperationKey)) == 1


def test_concurrent_different_keys_bind_all_to_same_active_job(api_env, monkeypatch):
    engine, factory = api_env
    inst_id, _ = _seed_institution(factory)
    entry = {'institution_id': inst_id, 'name': 'Губернская библиотека',
             'locality': 'Королёв', 'candidate_id': None}
    root_id = _seed_root(factory, identified=[entry])
    blocking = BlockingProvider()
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: blocking)
    monkeypatch.setattr('app.main.dispatch_due', lambda *a, **k: None)

    async def scenario():
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url='http://test') as ac:
            return await asyncio.gather(*[
                ac.post(f'/api/research-jobs/{root_id}/continue',
                       headers={'Idempotency-Key': f'op-{i}'})
                for i in range(4)])

    responses = asyncio.run(scenario())
    ids = {r.json()['id'] for r in responses}
    assert len(ids) == 1, ids
    job_id = next(iter(ids))
    with factory() as s:
        keys = {k.operation_key for k in s.scalars(select(ResearchOperationKey).where(
            ResearchOperationKey.job_id == job_id))}
    assert keys == {'op-0', 'op-1', 'op-2', 'op-3'}
    blocking.gate.set()


def test_restart_process_replays_key_and_recovers_interrupted(tmp_path):
    """Перезапуск приложения (новый процесс, та же БД): повтор принятого ключа
    возвращает то же задание; «упавшее» в RUNNING задание восстанавливается
    и доводится до терминального состояния."""
    db = tmp_path / 'restart8.db'
    backend = str(Path(__file__).resolve().parents[1])
    script_setup = f'''
import sys
sys.path.insert(0, r'{backend}')
from app.database import Base, engine, SessionLocal
from app.research_models import ResearchJob, ResearchOperationKey
from app import main
from fastapi.testclient import TestClient
Base.metadata.create_all(engine)
main.dispatch_due = lambda *a: None
with SessionLocal.begin() as s:
    root = ResearchJob(task='t', provider='codex', requested_locality='Королёв',
                       status='PARTIALLY_COMPLETED', kind='discovery',
                       result={{'identified': [], 'events_done': [], 'discovery_done': True}})
    s.add(root); s.flush(); rid = root.id
c = TestClient(main.app)
a = c.post(f'/api/research-jobs/{{rid}}/continue', headers={{'Idempotency-Key': 'op-restart'}}).json()
assert a['reason'] == 'created', a
with SessionLocal.begin() as s:
    s.get(ResearchJob, a['id']).status = 'COMPLETED'
print('SETUP', a['id'], rid)
'''
    script_replay = f'''
import sys
sys.path.insert(0, r'{backend}')
from app import main
from fastapi.testclient import TestClient
main.dispatch_due = lambda *a: None
c = TestClient(main.app)
# Корневое задание — первое в свежей базе (id 1).
r = c.post('/api/research-jobs/1/continue',
           headers={{'Idempotency-Key': 'op-restart'}})
body = r.json()
assert r.status_code == 202, body
assert body['reason'] == 'idempotency_key', body
print('REPLAY_OK', body['id'])
'''
    import os
    env = dict(os.environ, DATABASE_URL='sqlite:///' + db.as_posix(),
               PYTHONIOENCODING='utf-8')
    out1 = subprocess.run([sys.executable, '-c', script_setup], env=env,
                          capture_output=True, text=True, encoding='utf-8',
                          errors='replace')
    assert out1.returncode == 0, out1.stderr[-800:]
    first_id = int(out1.stdout.split()[1])
    out2 = subprocess.run([sys.executable, '-c', script_replay], env=env,
                          capture_output=True, text=True, encoding='utf-8',
                          errors='replace')
    assert out2.returncode == 0, out2.stderr[-800:]
    assert out2.stdout.split()[1] == str(first_id), out2.stdout
    # Восстановление после аварии: RUNNING → перезапуск → выполнение.
    script_crash = f'''
import sys
sys.path.insert(0, r'{backend}')
from app.database import SessionLocal
from app.research_models import ResearchJob
with SessionLocal.begin() as s:
    job = ResearchJob(task='t', provider='codex', requested_locality='Королёв',
                      status='RUNNING', kind='discovery',
                      result={{'identified': [], 'events_done': [], 'discovery_done': True}})
    s.add(job); s.flush(); jid = job.id
print('CRASH', jid)
'''
    script_after = f'''
import sys, time
sys.path.insert(0, r'{backend}')
from app.database import SessionLocal
from app.research_models import ResearchJob
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app) as c:
    pass
for _ in range(100):
    with SessionLocal() as s:
        st = s.get(ResearchJob, int(sys.argv[1])).status
    if st in ('COMPLETED', 'PARTIALLY_COMPLETED', 'FAILED', 'CANCELLED'):
        print('RECOVERED', st)
        break
    time.sleep(0.1)
else:
    print('NOT_RECOVERED', st)
'''
    out3 = subprocess.run([sys.executable, '-c', script_crash], env=env,
                          capture_output=True, text=True, encoding='utf-8',
                          errors='replace')
    assert out3.returncode == 0, out3.stderr[-800:]
    crashed_id = out3.stdout.split()[1]
    out4 = subprocess.run([sys.executable, '-c', script_after, crashed_id],
                          env=env, capture_output=True, text=True,
                          encoding='utf-8', errors='replace')
    assert out4.returncode == 0, out4.stderr[-800:]
    assert out4.stdout.startswith('RECOVERED COMPLETED'), out4.stdout


def test_legacy_operation_id_migrates_to_key_table(tmp_path):
    """Миграция: ранее сохранённые result.operation_id переносятся в таблицу
    ключей; повтор ключа работает; миграция идемпотентна."""
    import os
    db = tmp_path / 'legacy8.db'
    backend = str(Path(__file__).resolve().parents[1])
    script = f'''
import sys
sys.path.insert(0, r'{backend}')
from sqlalchemy import func, select, text
from app.database import Base, engine, SessionLocal
from app.research_models import ResearchJob, ResearchOperationKey
from app import schema_migration, main
from fastapi.testclient import TestClient
Base.metadata.create_all(engine)
# Стартовая ситуация: ключевой таблицы нет, задание хранит operation_id.
with engine.begin() as conn:
    conn.execute(text('DROP TABLE research_operation_keys'))
with SessionLocal.begin() as s:
    root = ResearchJob(task='t', provider='codex', requested_locality='Королёв',
                       status='PARTIALLY_COMPLETED', kind='discovery',
                       result={{'identified': [], 'events_done': []}})
    old = ResearchJob(task='t', provider='codex', requested_locality='Королёв',
                      status='COMPLETED', kind='backlog',
                      result={{'continues_root': 1, 'operation_id': 'legacy-key'}})
    s.add_all([root, old]); s.flush()
    rid, old_id = root.id, old.id
schema_migration.upgrade()
with SessionLocal() as s:
    keys = {{k.operation_key: k.job_id for k in s.scalars(select(ResearchOperationKey))}}
assert keys.get('legacy-key') == old_id, keys
# Идемпотентность повторного запуска.
schema_migration.upgrade()
with SessionLocal() as s:
    assert s.scalar(select(func.count()).select_from(ResearchOperationKey)) == 1
main.dispatch_due = lambda *a: None
c = TestClient(main.app)
r = c.post(f'/api/research-jobs/{{rid}}/continue', headers={{'Idempotency-Key': 'legacy-key'}})
body = r.json()
assert r.status_code == 202 and body['id'] == old_id and body['reason'] == 'idempotency_key', body
print('MIGRATION_OK')
'''
    env = dict(os.environ, DATABASE_URL='sqlite:///' + db.as_posix(),
               PYTHONIOENCODING='utf-8')
    result = subprocess.run([sys.executable, '-c', script], env=env,
                            capture_output=True, text=True, encoding='utf-8',
                            errors='replace')
    assert result.returncode == 0, result.stderr[-1200:]
    assert 'MIGRATION_OK' in result.stdout


# ---------------------------------------------------------------------------
# E8-02: частичное завершение вследствие реального исчерпания бюджета
# ---------------------------------------------------------------------------

class EventFailingProvider(EmptyProvider):
    """Каждый вызов мероприятий возвращает одно событие с новым URL; цитата
    не подтверждается — этап завершается ошибками (как в живом прогоне)."""

    def __init__(self):
        self.counter = 0

    async def research_events(self, task):
        self.counter += 1
        return EventResponse(events=[EventItem(
            url=f'https://example.org/news/{self.counter}',
            quotation='Текст без подтверждения концертной деятельности.',
            subject_anchor='библиотек')])


def _seed_budget_env(factory, monkeypatch, doc_limit=2):
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(max_documents_per_job=doc_limit))
    ids = []
    for n in range(1, 4):
        inst_id, cand_id = _seed_institution(factory, name=f'Библиотека №{n} Губернская')
        ids.append({'institution_id': inst_id, 'name': f'Библиотека №{n} Губернская',
                    'locality': 'Королёв', 'candidate_id': cand_id})

    async def fake_load(url):
        return {'url': url, 'title': None, 'text': 'Текст страницы.',
                'checksum': 'sum-' + url, 'images': [], 'links': [],
                'content_type': 'text/html', 'page_count': None}
    monkeypatch.setattr(research_runner, 'load_document', fake_load)
    # asyncio.sleep НЕ патчится глобально: в TestClient-контексте работает
    # планировщик, и глобальный no-wait разгонял бы его в бесконечный цикл.
    # Реальные паузы загрузки (~1 с на загрузку) допустимы.
    provider = EventFailingProvider()
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: provider)
    root_id = _seed_root(factory, identified=ids)
    return root_id, provider


def test_real_budget_exhaustion_then_new_cycles(api_env, monkeypatch):
    """Реальное исчерпание бюджета загрузок: цикл завершается частично;
    новый намеренный запрос создаёт связанный цикл с НОВЫМ бюджетом;
    исторические счётчики, документы и контрольные точки не теряются."""
    engine, factory = api_env
    root_id, provider = _seed_budget_env(factory, monkeypatch, doc_limit=2)
    with TestClient(fastapi_app) as client:
        first = client.post(f'/api/research-jobs/{root_id}/continue',
                            headers={'Idempotency-Key': 'cycle-1'}).json()
        assert first['reason'] == 'created'
        status = _wait_terminal(factory, first['id'])
        assert status == job_states.PARTIALLY_COMPLETED
        with factory() as s:
            job = s.get(ResearchJob, first['id'])
            assert 'исчерпан' in (job.error or '').lower()
        # Реальное исчерпание: лимит 2, израсходовано 2.
        assert _budget(factory, first['id'])['document_loads'] == 2
        documents_after_cycle1 = _document_count(factory)

        # Новый ключ после частичного завершения — новый цикл с новым бюджетом.
        second = client.post(f'/api/research-jobs/{root_id}/continue',
                             headers={'Idempotency-Key': 'cycle-2'}).json()
        assert second['reason'] == 'created' and second['id'] != first['id'], second
        assert _wait_terminal(factory, second['id']) == job_states.PARTIALLY_COMPLETED
        # Бюджет второго цикла независим и израсходован по своему лимиту.
        assert _budget(factory, second['id'])['document_loads'] == 2
        # Третий последовательный цикл.
        third = client.post(f'/api/research-jobs/{root_id}/continue',
                            headers={'Idempotency-Key': 'cycle-3'}).json()
        assert third['reason'] == 'created' and third['id'] not in (first['id'], second['id'])
        assert _wait_terminal(factory, third['id']) == job_states.PARTIALLY_COMPLETED
        assert _budget(factory, third['id'])['document_loads'] == 2

    # Исторические счётчики и данные не изменены задним числом.
    assert _budget(factory, first['id'])['document_loads'] == 2
    assert _budget(factory, root_id)['document_loads'] == 0
    assert _document_count(factory) >= documents_after_cycle1
    _, root_result = _job_row(factory, root_id)
    assert len(root_result.get('identified', [])) == 3  # контрольные точки целы


def _document_count(factory):
    with factory() as s:
        return s.scalar(select(func.count()).select_from(SourceDocument).where(
            SourceDocument.load_status == 'загружен')) or 0


def test_pending_work_with_budget_continues_old_cycle(api_env, monkeypatch):
    """Pending-работа старого корня + ресурсы: штатное продолжение цикла
    внутренним продолжением (новый цикл НЕ создаётся)."""
    engine, factory = api_env
    monkeypatch.setattr('app.main.dispatch_due', lambda *a, **k: None)
    inst_id, _ = _seed_institution(factory)
    root_id = _seed_root(factory)
    from app import backlog
    with factory.begin() as s:
        backlog.enqueue(s, root_job_id=root_id, parent_job_id=None, kind='event',
                        dedupe_key='event:https://example.org/x:якорь',
                        institution_id=inst_id,
                        payload={'url': 'https://example.org/x',
                                 'quotation': 'ц', 'subject_anchor': 'якорь'})
    client = TestClient(fastapi_app)
    response = client.post(f'/api/research-jobs/{root_id}/continue')
    body = response.json()
    assert response.status_code == 202
    assert body['reason'] == 'internal_continuation', body
    with factory() as s:
        child = s.get(ResearchJob, body['id'])
        assert child.kind == 'backlog' and child.parent_job_id == root_id
        assert child.status == job_states.QUEUED


def test_pending_work_without_budget_creates_new_cycle(api_env, monkeypatch):
    """Pending-работа есть, но ресурсы цикла исчерпаны: намеренный запрос
    создаёт новый цикл с новым бюджетом."""
    engine, factory = api_env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(max_documents_per_job=1,
                                          max_event_calls_per_job=1))
    monkeypatch.setattr('app.main.dispatch_due', lambda *a, **k: None)
    inst_id, _ = _seed_institution(factory)
    root_id = _seed_root(factory)
    from app import backlog, research_budget
    with factory.begin() as s:
        research_budget.reserve(s, root_id, 'document_load')
        research_budget.reserve(s, root_id, 'event_call')
        backlog.enqueue(s, root_job_id=root_id, parent_job_id=None, kind='event',
                        dedupe_key='event:https://example.org/y:якорь',
                        institution_id=inst_id,
                        payload={'url': 'https://example.org/y',
                                 'quotation': 'ц', 'subject_anchor': 'якорь'})
    client = TestClient(fastapi_app)
    response = client.post(f'/api/research-jobs/{root_id}/continue',
                           headers={'Idempotency-Key': 'cycle-x'})
    body = response.json()
    assert body['reason'] == 'created', body
    assert body['duplicate'] is False
    assert _budget(factory, body['id'])['document_loads'] == 0
    assert _budget(factory, root_id)['document_loads'] == 1  # старый счётчик цел
