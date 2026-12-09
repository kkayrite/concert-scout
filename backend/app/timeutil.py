"""Timezone-aware UTC timestamps.

``datetime.utcnow()`` returns a naive value and is deprecated since Python
3.12. Every timestamp the application writes comes from :func:`utcnow`.
SQLite stores datetimes without a timezone, so values read back from the
database are naive; :func:`as_utc` normalizes either kind to aware UTC
before any comparison. Existing naive-UTC rows keep their exact meaning.
"""
from datetime import datetime, timezone


def utcnow() -> datetime:
    """Current moment as an aware UTC datetime."""
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    """Normalize a datetime to aware UTC; naive values are interpreted as UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def to_iso_utc(value: datetime | None) -> str | None:
    """Serialize a timestamp the way the API has always done: naive UTC text.

    SQLite cannot store timezone offsets, so every stored timestamp is naive
    UTC. API consumers keep receiving that same format; computed values that
    are aware internally are normalized here before serialization.
    """
    if value is None:
        return None
    return as_utc(value).replace(tzinfo=None).isoformat()
