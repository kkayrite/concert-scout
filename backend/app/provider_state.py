"""Durable availability state for every provider and model.

A model is not a separate quota: ``model='*'`` is the provider group row and
can block all models (for example OpenCode's shared free-usage window). The
router always checks both the group and the concrete model.

Timestamps are written as aware UTC. SQLite stores them without a timezone,
so rows read back are naive UTC; ``as_utc`` normalizes both kinds before any
comparison, and existing naive rows keep their meaning unchanged.
"""
from datetime import datetime, timedelta

from sqlalchemy import select

from .database import Base, SessionLocal, engine
from .research_models import ProviderState
from .timeutil import as_utc, to_iso_utc, utcnow

GROUP = '*'


def ensure_table() -> None:
    Base.metadata.create_all(bind=engine, tables=[ProviderState.__table__])


def _get(session, provider: str, model: str, create: bool = False) -> ProviderState | None:
    row = session.scalar(select(ProviderState).where(
        ProviderState.provider == provider, ProviderState.model == model))
    if row is None and create:
        row = ProviderState(provider=provider, model=model, available=True,
                            consecutive_errors=0, cooldown_seconds=0)
        session.add(row)
        session.flush()
    return row


def is_available(provider: str, model: str, now: datetime | None = None) -> bool:
    ensure_table()
    now = as_utc(now or utcnow())
    with SessionLocal() as session:
        for key in (GROUP, model):
            row = _get(session, provider, key)
            if row and row.next_allowed_at and as_utc(row.next_allowed_at) > now:
                return False
            if row and row.available is False and not row.next_allowed_at:
                return False
    return True


def endpoint_reason(provider: str, model: str) -> str | None:
    """Why the endpoint is currently blocked (model row first, then group)."""
    with SessionLocal() as session:
        for key in (model, GROUP):
            row = _get(session, provider, key)
            if row and row.unavailable_reason:
                return row.unavailable_reason
    return None


def next_allowed_at(provider: str, model: str) -> datetime | None:
    ensure_table()
    with SessionLocal() as session:
        values = []
        for key in (GROUP, model):
            row = _get(session, provider, key)
            if row and row.next_allowed_at:
                values.append(as_utc(row.next_allowed_at))
        return max(values) if values else None


def record_success(provider: str, model: str) -> None:
    ensure_table()
    now = utcnow()
    with SessionLocal.begin() as session:
        for key in {GROUP, model}:
            row = _get(session, provider, key, create=True)
            row.available = True
            row.last_success_at = now
            row.last_error = None
            row.unavailable_reason = None
            row.next_allowed_at = None
            row.consecutive_errors = 0
            row.cooldown_seconds = 0
            row.updated_at = now


def record_failure(provider: str, model: str, reason: str, cooldown_seconds: int,
                   group: bool = False, error: str | None = None) -> datetime:
    """Store a failure and return the next allowed attempt time."""
    ensure_table()
    now = utcnow()
    cooldown = max(1, int(cooldown_seconds))
    allowed = now + timedelta(seconds=cooldown)
    keys = {model, GROUP} if group else {model}
    with SessionLocal.begin() as session:
        for key in keys:
            row = _get(session, provider, key, create=True)
            row.available = False
            row.unavailable_reason = reason
            row.last_error = (error or '')[-2000:] or None
            row.consecutive_errors = (row.consecutive_errors or 0) + 1
            row.cooldown_seconds = cooldown
            previous = as_utc(row.next_allowed_at)
            row.next_allowed_at = max(previous, allowed) if previous else allowed
            row.updated_at = now
    return allowed


def snapshot() -> list[dict]:
    ensure_table()
    now = utcnow()
    with SessionLocal() as session:
        rows = session.scalars(select(ProviderState).order_by(
            ProviderState.provider, ProviderState.model)).all()
        result = []
        for row in rows:
            allowed = as_utc(row.next_allowed_at)
            remaining = max(0, int((allowed - now).total_seconds())) if allowed else 0
            result.append({
                'provider': row.provider,
                'model': row.model,
                'group': row.model == GROUP,
                'available': remaining == 0 and row.available is not False,
                'last_success_at': row.last_success_at.isoformat() if row.last_success_at else None,
                'last_error': row.last_error,
                'reason': row.unavailable_reason,
                'next_allowed_at': to_iso_utc(allowed),
                'resumes_in_seconds': remaining,
                'consecutive_errors': row.consecutive_errors or 0,
                'cooldown_seconds': row.cooldown_seconds or 0,
            })
        return result


def reset() -> None:
    ensure_table()
    with SessionLocal.begin() as session:
        for row in session.scalars(select(ProviderState)).all():
            session.delete(row)
