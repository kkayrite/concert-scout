"""Model provider router: Codex first, free OpenCode models as fallback.

Routing is driven by durable per-provider/model state. A usage limit or a
missing CLI is not an application error: the router marks the endpoint, tries
the next one, and if every endpoint is blocked it raises
``AllProvidersUnavailable`` so the job is parked in SQLite and resumed later.
Switching a model is never assumed to create new quota; a provider-wide row
(``model='*'``) can block every model of that provider.
"""
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select

from . import job_states, provider_state, settings_service
from .timeutil import as_utc, utcnow
from .codex_provider import CodexAgentProvider, LLMProvider
from .database import SessionLocal
from .isolation import isolation_manifest
from .opencode_provider import OpenCodeProvider
from .provider_errors import (AllProvidersUnavailable, ProviderNotInstalled,
                              ProviderUnavailable, QuotaExceeded, failure_reason)
from .research_models import ProviderCall, ResearchJob


@dataclass(frozen=True)
class Endpoint:
    provider: str
    model: str


def selected_endpoints(settings: dict | None = None) -> list[Endpoint]:
    settings = settings or settings_service.effective()
    mode = settings['provider_mode']
    result: list[Endpoint] = []
    for item in settings['model_order']:
        if not item.get('enabled', True):
            continue
        provider = item['provider']
        if provider == 'codex' and mode in ('auto', 'codex'):
            result.append(Endpoint('codex', item.get('model') or 'default'))
        elif provider == 'opencode' and mode in ('auto', 'opencode'):
            result.append(Endpoint('opencode', item['model']))
    return result


def _seconds_until(moment: datetime | None) -> float | None:
    if moment is None:
        return None
    now = utcnow()
    return max(0.0, (as_utc(moment) - now).total_seconds())


def reset_state() -> None:
    """Forget previous endpoint failures (tests, or after a manual fix)."""
    provider_state.reset()


def provider_status() -> dict:
    settings = settings_service.effective()
    endpoints = selected_endpoints(settings)
    states = provider_state.snapshot()
    state_map = {(row['provider'], row['model']): row for row in states}
    endpoint_rows = []
    for endpoint in endpoints:
        row = state_map.get((endpoint.provider, endpoint.model), {})
        group = state_map.get((endpoint.provider, '*'), {})
        endpoint_rows.append({
            'provider': endpoint.provider,
            'model': endpoint.model,
            'enabled': True,
            'available': bool(row.get('available', True)) and bool(group.get('available', True)),
            'group_available': bool(group.get('available', True)),
            'last_success_at': row.get('last_success_at'),
            'last_error': row.get('last_error') or group.get('last_error'),
            'reason': row.get('reason') or group.get('reason'),
            'next_allowed_at': row.get('next_allowed_at'),
            'resumes_in_seconds': max(row.get('resumes_in_seconds', 0),
                                      group.get('resumes_in_seconds', 0)),
            'consecutive_errors': row.get('consecutive_errors', 0),
            'cooldown_seconds': row.get('cooldown_seconds', 0),
        })
    with SessionLocal() as session:
        pending = list(session.scalars(select(ResearchJob).where(
            ResearchJob.status.in_(tuple(job_states.DISPATCHABLE))
        ).order_by(ResearchJob.next_attempt_at, ResearchJob.id)).all())
        # Текущий исполнитель — только активный (незавершённый) вызов;
        # завершённый вызов не является активной работой (дефект приёмки).
        active_call = session.scalar(select(ProviderCall).where(
            ProviderCall.finished_at.is_(None)).order_by(ProviderCall.id.desc()))
        last_call = session.scalar(select(ProviderCall).where(
            ProviderCall.status == 'success').order_by(ProviderCall.id.desc()))
        counts = {}
        for job in session.scalars(select(ResearchJob)).all():
            counts[job.status] = counts.get(job.status, 0) + 1
    def _call_view(call):
        return {
            'provider': call.provider,
            'model': call.model,
            'job_id': call.job_id,
            'finished_at': call.finished_at.isoformat() if call.finished_at else None,
            'kind': call.kind,
        }
    current = _call_view(active_call) if active_call else None
    last_completed = _call_view(last_call) if last_call else None
    reasons = [
        {'provider': row['provider'], 'model': row['model'],
         'reason': row['reason'], 'message': row['last_error'],
         'next_allowed_at': row['next_allowed_at']}
        for row in states if row['reason']
    ]
    return {
        'mode': settings['provider_mode'],
        'batch_size': settings['batch_size'],
        'max_parallel_jobs': settings['max_parallel_jobs'],
        'retry': {
            'max_attempts': settings['max_attempts'],
            'base_seconds': settings['retry_base_seconds'],
            'max_seconds': settings['retry_max_seconds'],
            'jitter': settings['retry_jitter'],
        },
        'cooldown_seconds': settings['cooldown_seconds'],
        'current_executor': current,
        'last_completed_call': last_completed,
        # Жёсткие серверные лимиты; query_limit — жёсткий лимит числа
        # поисковых направлений задания. Внутренние вызовы веб-поиска
        # внешних CLI сервером не контролируются (см. ADR-018).
        'limits': {
            'max_provider_calls_per_job': settings['max_provider_calls_per_job'],
            'max_documents_per_job': settings['max_documents_per_job'],
            'query_limit': 'направления поиска задания (жёсткий лимит)',
        },
        'endpoints': endpoint_rows,
        'groups': [row for row in states if row['group']],
        'switch_reasons': reasons,
        'pending_jobs': [{
            'id': job.id, 'status': job.status,
            'status_label': job_states.label(job.status),
            'attempt_count': job.attempt_count,
            'next_attempt_at': job.next_attempt_at.isoformat() if job.next_attempt_at else None,
            'provider': job.provider, 'model': job.model,
        } for job in pending],
        'job_counts': counts,
        # We never invent a remaining-quota number. Availability and reported
        # cooldowns are the only limit information the UI may show.
        'reported_limits': None,
        'isolation': isolation_manifest(),
    }


class ResearchProvider(LLMProvider):
    def __init__(self, workdir, codex: LLMProvider | None = None,
                 opencode: LLMProvider | None = None):
        self.workdir = workdir
        self.codex = codex
        self.opencode = opencode
        self.last_provider: str | None = None
        self.last_model: str | None = None
        self.last_raw: str | None = None
        self.last_prompt_version: str | None = None
        self.last_schema_version: str | None = None
        self.last_validated = False
        self.last_validation_result: str | None = None
        self.last_validation_error: str | None = None
        self.last_kind: str | None = None
        # Failed endpoint attempts of the last call (provider, model, reason,
        # error, retry_after, kind). Recorded for honest provider statistics;
        # a call may both fail on some endpoints and succeed on another.
        self.last_attempt_failures: list[dict] = []
        self.fallback_reserve = None
        self.last_attempt_started = False

    def _note_attempt_failure(self, endpoint: Endpoint, method: str, reason: str,
                              exc: BaseException, retry_after: float | None, provider=None) -> None:
        self.last_attempt_failures.append({
            'provider': endpoint.provider, 'model': endpoint.model,
            'reason': reason, 'error': str(exc)[-2000:],
            'retry_after': retry_after,
            'raw_response': getattr(provider, 'last_raw', None),
            'schema_version': getattr(provider, 'last_schema_version', None),
            'prompt_version': getattr(provider, 'last_prompt_version', None),
            'validation_error': getattr(provider, 'last_validation_error', None),
            'kind': {'research': 'research', 'research_events': 'events',
                     'analyze_image': 'image'}.get(method, 'research'),
        })

    async def research(self, task: str):
        return await self._call('research', task)

    async def research_events(self, task: str):
        return await self._call('research_events', task)

    async def analyze_image(self, image):
        return await self._call('analyze_image', image)

    def _provider(self, endpoint: Endpoint, limit: int):
        if endpoint.provider == 'codex':
            provider = self.codex or CodexAgentProvider(
                self.workdir, model=None if endpoint.model == 'default' else endpoint.model)
        else:
            provider = self.opencode or OpenCodeProvider(self.workdir, models=[endpoint.model])
        if hasattr(provider, 'limit'):
            provider.limit = limit
        return provider

    def _cooldown(self, endpoint: Endpoint, reason: str, settings: dict,
                  retry_after: float | None) -> int:
        if retry_after:
            return max(1, int(retry_after))
        if reason in ('quota', 'not_installed'):
            return max(1, int(settings['cooldown_seconds']))
        return max(1, int(settings['retry_base_seconds']))

    async def _call(self, method: str, *args):
        settings = settings_service.effective()
        endpoints = selected_endpoints(settings)
        self.last_attempt_failures = []
        self.last_attempt_started = False
        if not endpoints:
            raise AllProvidersUnavailable('Нет включённых моделей для выбранного режима',
                                          'provider', settings['cooldown_seconds'])
        failures: list[str] = []
        earliest: datetime | None = None
        saw_quota = False
        saw_validation = False
        for endpoint in endpoints:
            if not provider_state.is_available(endpoint.provider, endpoint.model):
                allowed = provider_state.next_allowed_at(endpoint.provider, endpoint.model)
                if allowed and (earliest is None or allowed < earliest):
                    earliest = allowed
                # Keep the classification of a still-blocked endpoint: a quota
                # cooldown must keep the job in WAITING_QUOTA, not degrade to
                # a generic provider wait.
                blocked_reason = provider_state.endpoint_reason(endpoint.provider,
                                                                endpoint.model)
                if blocked_reason == 'quota':
                    saw_quota = True
                elif blocked_reason == 'invalid_output':
                    saw_validation = True
                failures.append(f'{endpoint.provider}/{endpoint.model}: временно недоступен')
                continue
            provider = self._provider(endpoint, settings['batch_size'])
            if self.last_attempt_started and self.fallback_reserve:
                self.fallback_reserve()
            self.last_attempt_started = True
            try:
                result = await getattr(provider, method)(*args)
            except QuotaExceeded as exc:
                saw_quota = True
                reason = 'quota'
                retry_after = getattr(exc, 'retry_after', None)
                shared = bool(getattr(exc, 'shared', False))
                cooldown = self._cooldown(endpoint, reason, settings, retry_after)
                allowed = provider_state.record_failure(
                    endpoint.provider, endpoint.model, reason, cooldown,
                    group=shared, error=str(exc))
                earliest = allowed if earliest is None else min(earliest, allowed)
                failures.append(f'{endpoint.provider}/{endpoint.model}: лимит')
                self._note_attempt_failure(endpoint, method, reason, exc, retry_after)
                continue
            except ProviderNotInstalled as exc:
                cooldown = self._cooldown(endpoint, 'not_installed', settings, None)
                allowed = provider_state.record_failure(
                    endpoint.provider, endpoint.model, 'not_installed', cooldown,
                    group=False, error=str(exc))
                earliest = allowed if earliest is None else min(earliest, allowed)
                failures.append(f'{endpoint.provider}/{endpoint.model}: CLI не найден')
                self._note_attempt_failure(endpoint, method, 'not_installed', exc, None)
                continue
            except ProviderUnavailable as exc:
                reason = failure_reason(exc)
                cooldown = self._cooldown(endpoint, reason, settings, None)
                allowed = provider_state.record_failure(
                    endpoint.provider, endpoint.model, reason, cooldown,
                    group=False, error=str(exc))
                earliest = allowed if earliest is None else min(earliest, allowed)
                failures.append(f'{endpoint.provider}/{endpoint.model}: {reason}')
                self._note_attempt_failure(endpoint, method, reason, exc, None, provider)
                continue
            except ValueError as exc:
                # The model answered, but the answer is unusable (schema/JSON).
                # That is a model-level defect: cool this endpoint down briefly
                # and try the next one, instead of burning job retry budget.
                cooldown = max(1, int(settings['retry_base_seconds']))
                allowed = provider_state.record_failure(
                    endpoint.provider, endpoint.model, 'invalid_output', cooldown,
                    group=False, error=str(exc))
                earliest = allowed if earliest is None else min(earliest, allowed)
                saw_validation = True
                failures.append(f'{endpoint.provider}/{endpoint.model}: '
                                'невалидный ответ модели')
                self._note_attempt_failure(endpoint, method, 'invalid_output', exc, None, provider)
                continue
            except Exception as exc:
                # Transient execution error of this endpoint (CLI crash, network,
                # timeout): cool it down and try the next provider instead of
                # burning the job-level retry budget. asyncio.CancelledError is
                # a BaseException and is not caught here.
                reason = failure_reason(exc)
                cooldown = self._cooldown(endpoint, reason, settings, None)
                allowed = provider_state.record_failure(
                    endpoint.provider, endpoint.model, reason, cooldown,
                    group=False, error=str(exc))
                earliest = allowed if earliest is None else min(earliest, allowed)
                failures.append(f'{endpoint.provider}/{endpoint.model}: {reason}')
                self._note_attempt_failure(endpoint, method, reason, exc, None, provider)
                continue
            else:
                provider_state.record_success(endpoint.provider, endpoint.model)
                # Связь отклонённых/неудачных попыток с последующим fallback:
                # каждая запись неудачи этого вызова отмечает провайдера,
                # который в итоге ответил успешно.
                for attempt in self.last_attempt_failures:
                    attempt.setdefault('followup_provider', endpoint.provider)
                self.last_provider = endpoint.provider
                self.last_model = getattr(provider, 'last_model', None) or endpoint.model
                self.last_raw = getattr(provider, 'last_raw', None)
                self.last_prompt_version = getattr(provider, 'last_prompt_version', None)
                self.last_schema_version = getattr(provider, 'last_schema_version', None)
                self.last_validated = bool(getattr(provider, 'last_validated', False))
                self.last_validation_result = getattr(provider, 'last_validation_result', None)
                self.last_validation_error = getattr(provider, 'last_validation_error', None)
                self.last_kind = getattr(provider, 'last_kind', None)
                return result
        retry_after = None
        if earliest is not None:
            retry_after = _seconds_until(earliest)
        # Situational taxonomy: exhausted quota vs. unusable model answers vs.
        # temporary unavailability / no enabled providers.
        reason = ('quota' if saw_quota else
                  'validation' if saw_validation else 'provider')
        raise AllProvidersUnavailable(
            'Все доступные модели исчерпали лимит или недоступны: ' + ' | '.join(failures)[-1500:],
            reason, retry_after if retry_after is not None else settings['cooldown_seconds'])


# Backwards-compatible alias used by earlier code and tests.
def provider_snapshot() -> dict:
    return provider_status()
