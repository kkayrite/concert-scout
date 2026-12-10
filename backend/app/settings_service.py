"""Runtime provider and queue settings stored in SQLite.

Environment variables provide the defaults. The operator can change the mode,
model order, batch size, concurrency, retry policy and cooldown from the UI;
those overrides survive a restart because they live in ``app_settings``.
"""
from sqlalchemy import select

from . import config
from .database import Base, SessionLocal, engine
from .research_models import AppSetting
from .timeutil import utcnow

PROVIDER_MODES = ('auto', 'codex', 'opencode')

DEFAULTS = {
    # Жёсткие серверные лимиты (не рекомендации для модели): вызовы провайдера,
    # загружаемые источники, вызовы мероприятий и изображений на дерево заданий.
    'max_provider_calls_per_job': 30,
    'max_documents_per_job': 40,
    'max_event_calls_per_job': 50,
    'max_image_calls_per_job': 20,
    # Срок актуальности сохранённого документа для повторного использования
    # без сетевой загрузки (часы; 0 — всегда перезагружать) и резерв общего
    # бюджета загрузок для содержательного исследования уже обнаруженных
    # учреждений (этап мероприятий не ждёт бесконечного discovery).
    'document_max_age_hours': 168,
    'document_research_reserve': 8,
    # Итерации внутри направления исследования и порог «нет новых результатов».
    'direction_max_iterations': 3,
    'direction_stale_iterations': 2,
    'provider_mode': 'auto',
    'batch_size': 10,
    'max_parallel_jobs': 1,
    'max_attempts': 6,
    'retry_base_seconds': 60,
    'retry_max_seconds': 3600,
    'retry_jitter': 0.2,
    'cooldown_seconds': 3600,
    'model_order': [],
    'vision_model': '',
}


def default_model_order() -> list[dict]:
    rows = [{'provider': 'codex', 'model': 'default', 'enabled': True}]
    for model in config.OPENCODE_MODELS:
        rows.append({'provider': 'opencode', 'model': model, 'enabled': True})
    return rows


def _defaults() -> dict:
    values = dict(DEFAULTS)
    values.update({
        'provider_mode': config.RESEARCH_PROVIDER,
        'batch_size': config.MAX_RESEARCH_ITEMS,
        'max_parallel_jobs': config.MAX_PARALLEL_JOBS,
        'max_attempts': config.MAX_JOB_ATTEMPTS,
        'retry_base_seconds': config.RETRY_BASE_SECONDS,
        'retry_max_seconds': config.RETRY_MAX_SECONDS,
        'retry_jitter': config.RETRY_JITTER,
        'cooldown_seconds': config.CODEX_QUOTA_COOLDOWN,
        'model_order': default_model_order(),
        'vision_model': config.OPENCODE_VISION_MODEL,
    })
    return values


def ensure_table() -> None:
    Base.metadata.create_all(bind=engine, tables=[AppSetting.__table__])


def _rows(session) -> dict:
    return {row.key: row.value for row in session.scalars(select(AppSetting)).all()}


def effective() -> dict:
    """Return merged defaults and persisted overrides."""
    ensure_table()
    with SessionLocal() as session:
        stored = _rows(session)
    values = _defaults()
    values.update({key: value for key, value in stored.items() if key in DEFAULTS})
    if not isinstance(values.get('model_order'), list) or not values['model_order']:
        values['model_order'] = default_model_order()
    return values


def _coerce(key: str, value):
    if key == 'provider_mode':
        value = str(value).lower()
        if value not in PROVIDER_MODES:
            raise ValueError('Недопустимый режим провайдера')
        return value
    if key == 'model_order':
        if not isinstance(value, list) or not value:
            raise ValueError('Список моделей не может быть пустым')
        result = []
        seen = set()
        for item in value:
            provider = str(item.get('provider', '')).lower()
            model = str(item.get('model', '')).strip()
            enabled = bool(item.get('enabled', True))
            if provider not in ('codex', 'opencode') or not model:
                raise ValueError('Недопустимая запись списка моделей')
            marker = (provider, model)
            if marker in seen:
                continue
            seen.add(marker)
            result.append({'provider': provider, 'model': model, 'enabled': enabled})
        if not any(item['enabled'] for item in result):
            raise ValueError('Хотя бы одна модель должна быть включена')
        return result
    if key == 'vision_model':
        return str(value or '').strip()
    if key in ('batch_size', 'max_parallel_jobs', 'max_attempts',
               'retry_base_seconds', 'retry_max_seconds', 'cooldown_seconds',
               'document_max_age_hours', 'document_research_reserve'):
        number = int(value)
        limits = {
            'batch_size': (1, 50),
            'max_parallel_jobs': (1, 8),
            'max_attempts': (1, 20),
            'retry_base_seconds': (1, 86400),
            'retry_max_seconds': (1, 604800),
            'cooldown_seconds': (1, 604800),
            'document_max_age_hours': (0, 8760),
            'document_research_reserve': (0, 1000),
        }
        low, high = limits[key]
        if not low <= number <= high:
            raise ValueError(f'Недопустимое значение {key}: {number}')
        return number
    if key == 'retry_jitter':
        number = float(value)
        if not 0 <= number <= 1:
            raise ValueError('Джиттер должен быть от 0 до 1')
        return number
    raise ValueError(f'Неизвестная настройка: {key}')


def update(patch: dict) -> dict:
    """Validate and persist a settings patch, then return the effective view."""
    if not isinstance(patch, dict):
        raise ValueError('Ожидается объект настроек')
    unknown = set(patch) - set(DEFAULTS)
    if unknown:
        raise ValueError('Неизвестные настройки: ' + ', '.join(sorted(unknown)))
    coerced = {key: _coerce(key, value) for key, value in patch.items()}
    if ('retry_base_seconds' in coerced or 'retry_max_seconds' in coerced):
        current = effective()
        base = coerced.get('retry_base_seconds', current['retry_base_seconds'])
        cap = coerced.get('retry_max_seconds', current['retry_max_seconds'])
        if cap < base:
            raise ValueError('Максимальная задержка меньше базовой')
    ensure_table()
    with SessionLocal.begin() as session:
        for key, value in coerced.items():
            row = session.get(AppSetting, key)
            if row is None:
                session.add(AppSetting(key=key, value=value, updated_at=utcnow()))
            else:
                row.value = value
                row.updated_at = utcnow()
    return effective()


def reset() -> None:
    """Drop operator overrides (used by tests and a full reset)."""
    ensure_table()
    with SessionLocal.begin() as session:
        for row in session.scalars(select(AppSetting)).all():
            session.delete(row)
