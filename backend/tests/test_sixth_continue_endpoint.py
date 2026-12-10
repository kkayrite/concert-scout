# -*- coding: utf-8 -*-
"""Контракт маршрута POST /api/research-jobs/{id}/continue (5-7 циклы приёмки).

P1-01 (цикл 6): синхронный обработчик → RuntimeError(no running event loop) →
HTTP 500 при уже закоммиченном задании; дубликаты оплачиваемой работы.
Дефект цикла 7: идемпотентность «любого дочернего задания» блокировала
НАМЕРЕННОЕ новое продолжение после завершения предыдущего цикла.

Контракт (идентификатор операции — заголовок ``Idempotency-Key``):
- активное состояние предыдущего продолжения (QUEUED, RUNNING,
  WAITING_PROVIDER, WAITING_QUOTA, RETRY_SCHEDULED, PAUSED,
  PARTIALLY_COMPLETED) — возврат существующего задания (duplicate=True),
  новое задание не создаётся;
- завершённые состояния (COMPLETED, FAILED, CANCELLED) — запрос без ключа
  или с новым ключом создаёт новое намеренное продолжение;
- тот же идентификатор операции возвращает ранее созданное задание при
  ЛЮБОМ состоянии (включая завершённые) — повтор после потери HTTP-ответа;
- конкурентные запросы и перезапуск приложения не плодят заданий;
- активное внутреннее продолжение дерева блокирует создание нового цикла.

Проверяется реальный HTTP-путь (TestClient/ASGI), фактическое выполнение
заданий диспетчером; прямые вызовы функций не используются.
"""
import asyncio
import time

import pytest
import httpx
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from fastapi.testclient import TestClient

from app import database as database_module
from app import job_states, research_runner, settings_service
from app.codex_provider import EventResponse, ResearchResponse
from app.database import Base
from app.main import app as fastapi_app
from app.models import Institution
from app.research_models import ResearchJob


def _settings(**overrides):
    base = dict(settings_service.DEFAULTS)
    base.update(overrides)
    return base


class EmptyProvider:
    """Провайдер без сетевых обращений: пустые валидные ответы."""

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
    """Этап мероприятий блокируется до открытия гейта заданием теста."""

    def __init__(self):
        self.gate = asyncio.Event()
        self.started = asyncio.Event()

    async def research_events(self, task):
        self.started.set()
        await self.gate.wait()
        return EventResponse.model_validate({'events': []})


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///' + (tmp_path / 'sixth.db').as_posix())
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database_module, 'SessionLocal', factory)
    monkeypatch.setattr(research_runner, 'SessionLocal', factory)
    monkeypatch.setattr('app.settings_service.effective', lambda: _settings())
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: EmptyProvider())
    return engine, factory


def _seed_root(factory, *, identified=()):
    with factory.begin() as s:
        root = ResearchJob(provider='codex', model='t', task='поиск площадок',
                           requested_locality='Королёв',
                           status=job_states.PARTIALLY_COMPLETED,
                           kind='discovery',
                           result={'identified': list(identified),
                                   'events_done': [], 'discovery_done': True})
        s.add(root)
        s.flush()
        return root.id


def _seed_institution(factory):
    with factory.begin() as s:
        inst = Institution(name='Губернская библиотека', category='библиотека',
                           locality='Королёв')
        s.add(inst)
        s.flush()
        return {'institution_id': inst.id, 'name': inst.name,
                'locality': 'Королёв', 'candidate_id': None}


def _seed_continuation(factory, root_id, status, *, operation_id=None,
                       parent_job_id=None, with_continues=True):
    result = {'identified': [], 'events_done': []}
    if with_continues:
        result['continues_root'] = root_id
    with factory.begin() as s:
        child = ResearchJob(provider='codex', model='t', task='продолжение',
                            requested_locality='Королёв', status=status,
                            kind='backlog', parent_job_id=parent_job_id,
                            attempt_count=0, next_attempt_at=None,
                            result=result)
        s.add(child)
        s.flush()
        if operation_id:
            # Ключ операции хранится в таблице ключей (E8-01/P1-05).
            from app.research_models import ResearchOperationKey
            s.add(ResearchOperationKey(operation_key=operation_id,
                                       job_id=child.id))
        return child.id


def _wait_status(factory, job_id, timeout=20.0):
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        with factory() as s:
            job = s.get(ResearchJob, job_id)
            status = job.status if job else None
            if status in (job_states.COMPLETED, job_states.PARTIALLY_COMPLETED,
                          job_states.FAILED, job_states.CANCELLED):
                return status
        time.sleep(0.2)
    return status


def _backlog_count(factory):
    with factory() as s:
        return s.scalar(select(func.count()).select_from(ResearchJob).where(
            ResearchJob.kind == 'backlog')) or 0


def _job_status(factory, job_id):
    with factory() as s:
        job = s.get(ResearchJob, job_id)
        return job.status if job else None


# PARTIALLY_COMPLETED исключено из «активных» состояний (E8-02/P1-06):
# решение о новом цикле принимается по очереди и бюджету, а не по названию
# статуса — см. test_partial_completion_* в test_eighth_acceptance.py.
ACTIVE_STATES = (job_states.QUEUED, job_states.RUNNING,
                 job_states.WAITING_PROVIDER, job_states.WAITING_QUOTA,
                 job_states.RETRY_SCHEDULED, job_states.PAUSED)
TERMINAL_STATES = (job_states.COMPLETED, job_states.FAILED,
                   job_states.CANCELLED)


# ---------------------------------------------------------------------------
# Базовый контракт: создание, выполнение, намеренный новый цикл
# ---------------------------------------------------------------------------

def test_continue_http_202_job_executes(api_env):
    engine, factory = api_env
    root_id = _seed_root(factory)
    with TestClient(fastapi_app) as client:
        response = client.post(f'/api/research-jobs/{root_id}/continue')
        assert response.status_code == 202, response.text
        body = response.json()
        assert body['duplicate'] is False and body['reason'] == 'created'
        assert body['continues_root'] == root_id
        assert _wait_status(factory, body['id']) == job_states.COMPLETED


def test_repeat_after_completion_creates_intentional_new_cycle(api_env):
    """Сценарий зонда седьмой приёмки: после COMPLETED намеренный повторный
    запрос создаёт НОВОЕ продолжение (защита от дублей не блокирует цикл)."""
    engine, factory = api_env
    root_id = _seed_root(factory)
    with TestClient(fastapi_app) as client:
        first = client.post(f'/api/research-jobs/{root_id}/continue').json()
        assert _wait_status(factory, first['id']) == job_states.COMPLETED
        second = client.post(f'/api/research-jobs/{root_id}/continue')
        assert second.status_code == 202
        body = second.json()
        assert body['id'] != first['id']
        assert body['duplicate'] is False and body['reason'] == 'created'
        assert _wait_status(factory, body['id']) == job_states.COMPLETED
        assert _backlog_count(factory) == 2


@pytest.mark.parametrize('state', TERMINAL_STATES)
def test_terminal_state_allows_new_cycle(api_env, state):
    engine, factory = api_env
    root_id = _seed_root(factory)
    _seed_continuation(factory, root_id, state)
    # Без lifespan планировщик не вмешивается: состояние стабильно.
    client = TestClient(fastapi_app)
    response = client.post(f'/api/research-jobs/{root_id}/continue')
    assert response.status_code == 202
    body = response.json()
    assert body['duplicate'] is False and body['reason'] == 'created'
    assert _backlog_count(factory) == 2  # прежнее завершённое + новое


@pytest.mark.parametrize('state', TERMINAL_STATES)
def test_bound_key_returns_same_job_even_after_completion(api_env, state):
    """Один и тот же идентификатор операции возвращает ранее созданное
    задание при любом состоянии, включая завершённые."""
    engine, factory = api_env
    root_id = _seed_root(factory)
    child_id = _seed_continuation(factory, root_id, state, operation_id='op-7')
    client = TestClient(fastapi_app)
    response = client.post(f'/api/research-jobs/{root_id}/continue',
                           headers={'Idempotency-Key': 'op-7'})
    assert response.status_code == 202
    body = response.json()
    assert body['id'] == child_id
    assert body['duplicate'] is True and body['reason'] == 'idempotency_key'
    assert _backlog_count(factory) == 1


@pytest.mark.parametrize('state', ACTIVE_STATES)
def test_active_state_returns_existing_continuation(api_env, state):
    """Активные состояния (включая PAUSED и PARTIALLY_COMPLETED): возврат
    существующего задания; новое продолжение не создаётся; возобновление —
    дело отдельного маршрута /resume, /continue не смешивает сценарии."""
    engine, factory = api_env
    root_id = _seed_root(factory)
    child_id = _seed_continuation(factory, root_id, state)
    client = TestClient(fastapi_app)
    response = client.post(f'/api/research-jobs/{root_id}/continue')
    assert response.status_code == 202
    body = response.json()
    assert body['id'] == child_id
    assert body['duplicate'] is True
    assert body['reason'] == 'active_continuation'
    assert _job_status(factory, child_id) == state
    assert _backlog_count(factory) == 1
    # Повтор с новым ключом при активном задании тоже возвращает его.
    other = client.post(f'/api/research-jobs/{root_id}/continue',
                        headers={'Idempotency-Key': 'op-new'})
    assert other.json()['id'] == child_id
    assert other.json()['duplicate'] is True


def test_partially_completed_without_pending_creates_new_cycle(api_env):
    """E8-02/P1-06: PARTIALLY_COMPLETED сам по себе не «активное» состояние —
    при отсутствии pending-работы и активных продолжений намеренный запрос
    создаёт новое продолжение."""
    engine, factory = api_env
    root_id = _seed_root(factory)
    _seed_continuation(factory, root_id, job_states.PARTIALLY_COMPLETED)
    client = TestClient(fastapi_app)
    response = client.post(f'/api/research-jobs/{root_id}/continue')
    assert response.status_code == 202
    body = response.json()
    assert body['duplicate'] is False and body['reason'] == 'created'
    assert _backlog_count(factory) == 2


def test_active_internal_continuation_blocks_new_cycle(api_env):
    """Активное внутреннее продолжение дерева (остаток в очереди) не
    замещается новым намеренным циклом."""
    engine, factory = api_env
    root_id = _seed_root(factory)
    _seed_continuation(factory, root_id, job_states.COMPLETED)
    internal_id = _seed_continuation(factory, root_id, job_states.QUEUED,
                                     parent_job_id=root_id,
                                     with_continues=False)
    client = TestClient(fastapi_app)
    response = client.post(f'/api/research-jobs/{root_id}/continue')
    body = response.json()
    assert body['id'] == internal_id
    assert body['duplicate'] is True
    assert body['reason'] == 'internal_continuation'
    assert _backlog_count(factory) == 2


# ---------------------------------------------------------------------------
# Конкурентные запросы, потеря ответа, перезапуск
# ---------------------------------------------------------------------------

def _run_concurrent_continue(factory, root_id, blocking, headers=None):
    """Два конкурентных POST в одном event loop; задание успевает запуститься,
    этап мероприятий блокируется, затем гейт открывается и задание ждёт
    завершения (loop не закрывается раньше времени)."""
    async def scenario():
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url='http://test') as ac:
            responses = await asyncio.gather(
                ac.post(f'/api/research-jobs/{root_id}/continue',
                       headers=headers),
                ac.post(f'/api/research-jobs/{root_id}/continue',
                       headers=headers))
        await asyncio.wait_for(blocking.started.wait(), timeout=10)
        blocking.gate.set()
        job_id = responses[0].json()['id']
        final = None
        for _ in range(200):
            await asyncio.sleep(0.05)
            with factory() as s:
                final = s.get(ResearchJob, job_id).status
            if final in (job_states.COMPLETED, job_states.PARTIALLY_COMPLETED,
                         job_states.FAILED, job_states.CANCELLED):
                break
        return responses, final
    return asyncio.run(scenario())


def test_concurrent_requests_create_single_job(api_env, monkeypatch):
    engine, factory = api_env
    inst_entry = _seed_institution(factory)
    root_id = _seed_root(factory, identified=[inst_entry])
    blocking = BlockingProvider()
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: blocking)
    responses, final = _run_concurrent_continue(factory, root_id, blocking)
    assert [r.status_code for r in responses] == [202, 202]
    ids = {r.json()['id'] for r in responses}
    assert len(ids) == 1, ids
    assert _backlog_count(factory) == 1
    assert final == job_states.COMPLETED


def test_concurrent_requests_with_same_key_return_same_job(api_env, monkeypatch):
    engine, factory = api_env
    inst_entry = _seed_institution(factory)
    root_id = _seed_root(factory, identified=[inst_entry])
    blocking = BlockingProvider()
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: blocking)
    responses, final = _run_concurrent_continue(
        factory, root_id, blocking, headers={'Idempotency-Key': 'op-concurrent'})
    assert [r.status_code for r in responses] == [202, 202]
    ids = {r.json()['id'] for r in responses}
    assert len(ids) == 1
    assert _backlog_count(factory) == 1
    assert final == job_states.COMPLETED


def test_restart_dispatches_interrupted_job(api_env):
    """Перезапуск приложения: задание, «упавшее» в RUNNING, восстанавливается
    и доводится планировщиком до терминального состояния."""
    engine, factory = api_env
    with factory.begin() as s:
        job = ResearchJob(provider='codex', model='t', task='поиск площадок',
                          requested_locality='Королёв',
                          status=job_states.RUNNING, kind='discovery',
                          result={'identified': [], 'events_done': [],
                                  'discovery_done': True})
        s.add(job)
        s.flush()
        job_id = job.id
    with TestClient(fastapi_app) as client:  # lifespan: recovery + dispatch
        status = _wait_status(factory, job_id)
    assert status is not None and status != job_states.RUNNING
    assert status == job_states.COMPLETED


def test_restart_recovers_created_continuation(api_env):
    """Восстановление ранее созданного задания: продолжение QUEUED, созданное
    до перезапуска, возвращается повторным запросом и выполняется планировщиком
    после перезапуска (новая задача не создаётся)."""
    engine, factory = api_env
    root_id = _seed_root(factory)
    child_id = _seed_continuation(factory, root_id, job_states.QUEUED)
    client = TestClient(fastapi_app)  # без lifespan: «до перезапуска»
    response = client.post(f'/api/research-jobs/{root_id}/continue')
    body = response.json()
    assert body['id'] == child_id and body['duplicate'] is True
    assert _backlog_count(factory) == 1
    with TestClient(fastapi_app) as client2:  # «после перезапуска»
        assert _wait_status(factory, child_id) == job_states.COMPLETED
    assert _backlog_count(factory) == 1
