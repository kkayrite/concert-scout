# -*- coding: utf-8 -*-
"""Шестая приёмка P1-01: POST /api/research-jobs/{id}/continue.

Синхронный обработчик вызывал ``dispatch_due`` (asyncio.create_task) из
threadpool → RuntimeError(no running event loop) → HTTP 500, хотя задание уже
коммитилось и запускалось планировщиком; повторная отправка создавала дубликат
оплачиваемой работы. Проверяется реальный HTTP-путь (TestClient/ASGI):
202-ответ, фактическое выполнение задания, идемпотентность повтора,
конкурентные запросы и перезапуск приложения.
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


def _seed_root(factory):
    with factory.begin() as s:
        root = ResearchJob(provider='codex', model='t', task='поиск площадок',
                           requested_locality='Королёв',
                           status=job_states.PARTIALLY_COMPLETED,
                           kind='discovery',
                           result={'identified': [], 'events_done': [],
                                   'discovery_done': True})
        s.add(root)
        s.flush()
        return root.id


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


def _child_count(factory):
    with factory() as s:
        return s.scalar(select(func.count()).select_from(ResearchJob).where(
            ResearchJob.kind == 'backlog')) or 0


def test_continue_http_202_job_executes_and_repeat_is_idempotent(api_env):
    engine, factory = api_env
    root_id = _seed_root(factory)
    with TestClient(fastapi_app) as client:
        response = client.post(f'/api/research-jobs/{root_id}/continue')
        assert response.status_code == 202, response.text
        body = response.json()
        child_id = body['id']
        assert body['continues_root'] == root_id
        assert body.get('duplicate') is False
        # Задание реально выполнено диспетчером (без сети, пустой результат).
        status = _wait_status(factory, child_id)
        assert status == job_states.COMPLETED
        # Повторная отправка того же запроса не создаёт дубликат.
        repeat = client.post(f'/api/research-jobs/{root_id}/continue')
        assert repeat.status_code == 202, repeat.text
        repeat_body = repeat.json()
        assert repeat_body['id'] == child_id
        assert repeat_body.get('duplicate') is True
        assert _child_count(factory) == 1


def test_continue_concurrent_requests_create_single_job(api_env):
    engine, factory = api_env
    root_id = _seed_root(factory)

    async def scenario():
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url='http://test') as ac:
            responses = await asyncio.gather(
                ac.post(f'/api/research-jobs/{root_id}/continue'),
                ac.post(f'/api/research-jobs/{root_id}/continue'))
        return responses

    responses = asyncio.run(scenario())
    codes = [r.status_code for r in responses]
    assert codes == [202, 202], codes
    ids = {r.json()['id'] for r in responses}
    assert len(ids) == 1, ids
    _wait_status(factory, next(iter(ids)))
    assert _child_count(factory) == 1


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
