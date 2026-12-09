"""Semantics of quota waiting, provider unavailability and retry budgets.

Controlled test time and test adapters only (no live CLI calls):

- repeated quota exhaustion never consumes ``max_attempts`` and never FAILS;
- prolonged waiting of all providers stays WAITING_PROVIDER, never FAILED;
- the application can be "restarted" during waiting — the queue resumes
  automatically once a provider is available again;
- research continues from the saved checkpoint without re-discovery and
  without duplicating stored results;
- a real technical error exhausts the retry budget and FAILS;
- a permanent defect FAILS immediately;
- a waiting job can be manually cancelled, paused and resumed.
"""
import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import backlog, job_states, provider_state, provider_router, \
    research_runner, settings_service
from app.codex_provider import ResearchResponse
from app.database import Base
from app.provider_errors import AllProvidersUnavailable
from app.research_models import (InstitutionCandidate, ProviderCall,
                                 ResearchBacklog, ResearchJob)
from app.timeutil import utcnow

OK_RESPONSE = ResearchResponse.model_validate({'institutions': [{
    'name': 'Библиотека Возврат', 'category': 'библиотека', 'locality': 'Королёв',
    'address': 'ул. Тестовая, 1', 'sources': ['https://example.org/lib'],
    'uncertainty': 'тест'}]})


def quota_exc():
    return AllProvidersUnavailable('исчерпан лимит', 'quota', 0)


def unavailable_exc():
    return AllProvidersUnavailable('все провайдеры недоступны', 'provider', 0)


class ScriptedProvider:
    """Test adapter with the ResearchProvider contract used by execute_job.

    ``state['script']`` is a shared queue of per-call behaviours (exceptions or
    responses); when exhausted the call succeeds with OK_RESPONSE — this
    simulates a provider recovering.
    """

    last_provider = 'codex'
    last_model = 'test-codex'
    last_kind = 'research'
    last_raw = '{}'
    last_prompt_version = 'research-v2'
    last_schema_version = 'schema-test'
    last_validated = True
    last_validation_result = 'validated'
    last_validation_error = None

    def __init__(self, state):
        self.state = state
        self.last_attempt_failures = []

    async def research(self, task):
        self.state['research_calls'] += 1
        self.last_attempt_failures = []
        script = self.state['script']
        item = script.pop(0) if script else OK_RESPONSE
        if isinstance(item, BaseException):
            # Mimic what the real router exposes after a failed endpoint attempt.
            if isinstance(item, AllProvidersUnavailable):
                self.last_attempt_failures.append({
                    'provider': 'codex', 'model': 'test-codex',
                    'reason': getattr(item, 'reason', 'provider'),
                    'error': str(item), 'retry_after': item.retry_after,
                    'kind': 'research'})
            raise item
        return item

    async def research_events(self, task):
        self.state['events_calls'] = self.state.get('events_calls', 0) + 1
        return ResearchResponse.model_validate({'institutions': []})

    async def analyze_image(self, image):
        raise AssertionError('image analysis must not be called here')


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated job DB, controlled settings, scripted provider, no network."""
    engine = create_engine('sqlite:///' + (tmp_path / 'jobs.db').as_posix())
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(research_runner, 'SessionLocal', factory)

    async def fake_process_candidate(job_id, candidate_id):
        return [], []
    monkeypatch.setattr(research_runner, '_process_candidate', fake_process_candidate)

    def fake_effective():
        return {'provider_mode': 'auto', 'batch_size': 10, 'max_parallel_jobs': 1,
                'max_attempts': 3, 'retry_base_seconds': 1,
                'retry_max_seconds': 5, 'retry_jitter': 0.0,
                'cooldown_seconds': 1, 'model_order': [], 'vision_model': ''}
    monkeypatch.setattr(settings_service, 'effective', fake_effective)

    state = {'script': [], 'research_calls': 0}
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: ScriptedProvider(state))
    return engine, factory, state


def create_job(factory, **kwargs):
    kwargs.setdefault('provider', 'auto')
    kwargs.setdefault('task', 'Найди площадки Королёва')
    kwargs.setdefault('requested_locality', 'Королёв')
    kwargs.setdefault('status', job_states.QUEUED)
    with factory() as s:
        job = ResearchJob(**kwargs)
        s.add(job); s.commit()
        return job.id


def run_job(jid, times=1):
    for _ in range(times):
        asyncio.run(research_runner.execute_job(jid, Path('.')))


def job_of(factory, jid):
    with factory() as s:
        return s.get(ResearchJob, jid)


# --- quota waiting ----------------------------------------------------------

def test_repeated_quota_exhaustion_never_fails_and_not_budget(env):
    engine, factory, state = env
    state['script'] = [quota_exc()] * 12
    jid = create_job(factory)
    run_job(jid, times=12)
    job = job_of(factory, jid)
    assert job.status == job_states.WAITING_QUOTA
    assert job.status != job_states.FAILED, \
        'ожидание квоты не должно завершаться ошибкой из-за числа циклов'
    assert job.quota_waits == 12
    assert job.technical_retries == 0, 'ожидание квоты не тратит бюджет повторов'
    assert job.attempt_count == 12, 'каждый запуск — фактическая попытка'
    assert job.next_attempt_at is not None


def test_quota_recovers_and_completes_without_duplicate_results(env):
    engine, factory, state = env
    state['script'] = [quota_exc(), quota_exc(), OK_RESPONSE]
    jid = create_job(factory)
    run_job(jid, times=3)
    job = job_of(factory, jid)
    assert job.status == job_states.COMPLETED
    assert job.quota_waits == 2
    assert state['research_calls'] == 3
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(
            InstitutionCandidate)) == 1, 'результат сохранён один раз'


def test_prolonged_unavailability_of_all_providers_never_fails(env):
    engine, factory, state = env
    state['script'] = [unavailable_exc()] * 12
    jid = create_job(factory)
    run_job(jid, times=12)
    job = job_of(factory, jid)
    assert job.status == job_states.WAITING_PROVIDER
    assert job.status != job_states.FAILED
    assert job.quota_waits == 0
    assert job.technical_retries == 0
    assert job.attempt_count == 12


# --- restart during waiting, automatic resume -------------------------------

def test_waiting_job_resumes_after_restart_when_provider_available(env):
    engine, factory, state = env
    jid = create_job(factory, status=job_states.WAITING_QUOTA,
                     next_attempt_at=utcnow() - timedelta(hours=1))
    # "Application restart": a fresh dispatch cycle reads the durable queue and
    # resumes the job because its allowed moment has passed and the provider
    # (test adapter) is available again.
    async def main():
        started = research_runner.dispatch_due(Path('.'))
        tasks = [research_runner._active[j] for j in started]
        await asyncio.gather(*tasks, return_exceptions=True)
    asyncio.run(main())
    job = job_of(factory, jid)
    assert job.status == job_states.COMPLETED
    assert job.attempt_count == 1
    assert state['research_calls'] == 1
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(
            InstitutionCandidate)) == 1


def test_checkpoint_continuation_skips_discovery_and_no_duplicates(env):
    engine, factory, state = env
    jid = create_job(factory, result={'discovery_done': True, 'deferred': 2})
    with factory() as s:
        cand = InstitutionCandidate(
            name='Библиотека Контент', category='библиотека', locality='Королёв',
            status='требует ручной проверки', processing_status='в очереди')
        s.add(cand); s.flush()
        for i in range(2):
            s.add(ResearchBacklog(root_job_id=jid, parent_job_id=jid,
                                  kind='candidate', candidate_id=cand.id,
                                  dedupe_key=f'candidate:{cand.id}:{i}',
                                  status='pending'))
        s.commit()
    run_job(jid)
    job = job_of(factory, jid)
    assert state['research_calls'] == 0, 'контрольная точка: поиск не повторяется'
    assert job.processed_count == 2
    assert job.status == job_states.COMPLETED
    with factory() as s:
        assert backlog.pending_count(s, jid, 'candidate') == 0
        assert s.scalar(select(func.count()).select_from(
            InstitutionCandidate)) == 1, 'результаты не задублированы'
    # A completed job is not reprocessed on another dispatch.
    run_job(jid)
    job = job_of(factory, jid)
    assert state['research_calls'] == 0
    assert job.processed_count == 2


# --- technical errors, permanent defects ------------------------------------

def test_technical_error_exhausts_retry_budget(env):
    engine, factory, state = env
    state['script'] = [RuntimeError('сбой CLI')] * 10
    jid = create_job(factory)
    run_job(jid, times=6)
    job = job_of(factory, jid)
    assert job.status == job_states.FAILED
    # max_attempts=3: three scheduled retries, the fourth exhausts the budget.
    assert job.technical_retries == 4
    assert job.attempt_count == 4, 'завершившееся задание не запускается заново'
    assert job.quota_waits == 0
    assert 'RuntimeError' in (job.error or '')


def test_permanent_error_fails_immediately(env):
    engine, factory, state = env
    state['script'] = [TypeError('programming defect')]
    jid = create_job(factory)
    run_job(jid)
    job = job_of(factory, jid)
    assert job.status == job_states.FAILED
    assert job.technical_retries == 0, 'неисправимая ошибка не тратит бюджет'
    assert 'Неисправимая ошибка задания' in (job.error or '')
    assert 'TypeError' in (job.error or '')


# --- manual control of waiting jobs -----------------------------------------

def test_manual_cancel_of_waiting_job(env):
    engine, factory, state = env
    jid = create_job(factory, status=job_states.WAITING_QUOTA,
                     next_attempt_at=utcnow() + timedelta(hours=1))
    assert research_runner.cancel(jid) is True
    job = job_of(factory, jid)
    assert job.status == job_states.CANCELLED
    # A cancelled job is not resumed by the scheduler.
    started = research_runner.dispatch_due(Path('.'))
    assert started == []
    assert job_of(factory, jid).status == job_states.CANCELLED


def test_manual_pause_and_resume_of_waiting_job(env):
    engine, factory, state = env
    jid = create_job(factory, status=job_states.WAITING_QUOTA,
                     next_attempt_at=utcnow() + timedelta(hours=1))
    assert research_runner.pause(jid) is True
    assert job_of(factory, jid).status == job_states.PAUSED

    async def main():
        assert research_runner.resume(jid, Path('.')) is True
        tasks = list(research_runner._active.values())
        await asyncio.gather(*tasks, return_exceptions=True)
    asyncio.run(main())
    job = job_of(factory, jid)
    assert job.status == job_states.COMPLETED
    assert state['research_calls'] == 1


# --- router-level classification --------------------------------------------

class _SilentCodex:
    last_provider = 'codex'
    last_model = 'default'
    last_kind = 'research'
    last_raw = None
    last_prompt_version = None
    last_schema_version = None
    last_validated = False
    last_validation_result = None
    last_validation_error = None

    async def research(self, task):
        raise AssertionError('codex must not be called when blocked')


class _OkOpenCode:
    last_provider = 'opencode'
    last_model = 'test/opencode'
    last_kind = 'research'
    last_raw = '{}'
    last_prompt_version = 'research-v2'
    last_schema_version = 'schema-test'
    last_validated = True
    last_validation_result = 'validated'
    last_validation_error = None

    async def research(self, task):
        return OK_RESPONSE


class _BadOutputCodex:
    last_provider = 'codex'
    last_model = 'default'
    last_kind = 'research'
    last_raw = None
    last_prompt_version = None
    last_schema_version = None
    last_validated = False
    last_validation_result = None
    last_validation_error = None

    async def research(self, task):
        raise ValueError('Codex не создал итоговый JSON')


def test_router_preserves_blocked_quota_classification():
    provider_state.reset()
    try:
        endpoints = provider_router.selected_endpoints()
        assert endpoints
        for ep in endpoints:
            provider_state.record_failure(ep.provider, ep.model, 'quota', 3600,
                                          group=False, error='лимит')
        router = provider_router.ResearchProvider('.', codex=_SilentCodex(),
                                                  opencode=_SilentCodex())
        with pytest.raises(AllProvidersUnavailable) as ei:
            asyncio.run(router.research('задание'))
        assert ei.value.reason == 'quota', \
            'заблокированная квота должна сохранять классификацию quota'
        assert ei.value.retry_after is not None
    finally:
        provider_state.reset()


def test_failed_calls_recorded_for_statistics(env):
    """Неудачные попытки эндпоинтов попадают в ProviderCall для честной статистики."""
    engine, factory, state = env
    state['script'] = [quota_exc(), quota_exc(), OK_RESPONSE]
    jid = create_job(factory)
    run_job(jid, times=3)
    with factory() as s:
        rows = s.scalars(select(ProviderCall)).all()
        errors = [r for r in rows if r.status == 'error']
        successes = [r for r in rows if r.status == 'success']
    assert len(errors) == 2, 'каждое неудачное ожидание квоты записано'
    assert len(successes) == 1
    assert all(r.error_reason == 'quota' for r in errors)
    assert job_of(factory, jid).status == job_states.COMPLETED


def test_router_transient_error_falls_back_and_records_attempt():
    provider_state.reset()
    try:
        class CrashingCodex:
            last_provider = 'codex'
            last_model = 'default'
            last_kind = 'research'
            last_raw = None
            last_prompt_version = None
            last_schema_version = None
            last_validated = False
            last_validation_result = None
            last_validation_error = None

            async def research(self, task):
                raise RuntimeError('Codex не завершил задачу: сбой CLI')

        router = provider_router.ResearchProvider('.', codex=CrashingCodex(),
                                                  opencode=_OkOpenCode())
        result = asyncio.run(router.research('задание'))
        # Временная ошибка одного провайдера не сжигает задание: fallback сработал.
        assert router.last_provider == 'opencode'
        assert result.institutions[0].name == 'Библиотека Возврат'
        assert len(router.last_attempt_failures) == 1
        assert router.last_attempt_failures[0]['reason'] == 'error'
        assert provider_state.endpoint_reason('codex', 'default') == 'error'
    finally:
        provider_state.reset()


def test_router_validation_error_switches_endpoint():
    provider_state.reset()
    try:
        router = provider_router.ResearchProvider('.', codex=_BadOutputCodex(),
                                                  opencode=_OkOpenCode())
        result = asyncio.run(router.research('задание'))
        assert router.last_provider == 'opencode'
        assert result.institutions[0].name == 'Библиотека Возврат'
        assert provider_state.endpoint_reason('codex', 'default') == 'invalid_output'
    finally:
        provider_state.reset()
