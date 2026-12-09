"""Canonical durable job states.

The database stores the stable English identifiers; the interface shows the
Russian label. Legacy Russian values from earlier versions are tolerated while
old databases are migrated.
"""

QUEUED = 'QUEUED'
RUNNING = 'RUNNING'
WAITING_PROVIDER = 'WAITING_PROVIDER'
WAITING_QUOTA = 'WAITING_QUOTA'
RETRY_SCHEDULED = 'RETRY_SCHEDULED'
PAUSED = 'PAUSED'
PARTIALLY_COMPLETED = 'PARTIALLY_COMPLETED'
COMPLETED = 'COMPLETED'
FAILED = 'FAILED'
CANCELLED = 'CANCELLED'

ALL = (
    QUEUED, RUNNING, WAITING_PROVIDER, WAITING_QUOTA, RETRY_SCHEDULED,
    PAUSED, PARTIALLY_COMPLETED, COMPLETED, FAILED, CANCELLED,
)

TERMINAL = frozenset({COMPLETED, FAILED, CANCELLED})
WAITING = frozenset({WAITING_PROVIDER, WAITING_QUOTA, RETRY_SCHEDULED})
DISPATCHABLE = frozenset({QUEUED, WAITING_PROVIDER, WAITING_QUOTA, RETRY_SCHEDULED})

LABELS = {
    QUEUED: 'в очереди',
    RUNNING: 'выполняется',
    WAITING_PROVIDER: 'ожидает провайдера',
    WAITING_QUOTA: 'ожидает квоту',
    RETRY_SCHEDULED: 'повтор запланирован',
    PAUSED: 'приостановлено',
    PARTIALLY_COMPLETED: 'частично выполнено',
    COMPLETED: 'выполнено',
    FAILED: 'ошибка',
    CANCELLED: 'отменено',
}

LEGACY = {
    'ожидает': QUEUED,
    'выполняется': RUNNING,
    'ожидает проверки источников': QUEUED,
    'исследование завершено': COMPLETED,
    'частично выполнено': PARTIALLY_COMPLETED,
    'ошибка': FAILED,
    'отменено': CANCELLED,
    'отменяется': CANCELLED,
}


def normalize(value: str | None) -> str:
    """Map a stored value (possibly from an older database) to a canonical state."""
    if not value:
        return QUEUED
    if value in ALL:
        return value
    return LEGACY.get(value, QUEUED)


def label(value: str | None) -> str:
    return LABELS.get(normalize(value), normalize(value))


def is_terminal(value: str | None) -> bool:
    return normalize(value) in TERMINAL


def is_waiting(value: str | None) -> bool:
    return normalize(value) in WAITING
