"""Durable overflow queue.

``MAX_RESEARCH_ITEMS`` limits one processing batch, not how much a model may
discover. Everything valid is persisted; work beyond the batch is queued here
and drained by continuation jobs, so no result is silently dropped.
"""
from datetime import datetime

from sqlalchemy import select

from .database import Base, engine
from .research_models import ResearchBacklog


def ensure_table() -> None:
    Base.metadata.create_all(bind=engine, tables=[ResearchBacklog.__table__])


def enqueue(session, *, root_job_id: int, parent_job_id: int | None, kind: str,
            dedupe_key: str, candidate_id: int | None = None,
            institution_id: int | None = None,
            payload: dict | None = None) -> ResearchBacklog:
    ensure_table()
    row = session.scalar(select(ResearchBacklog).where(
        ResearchBacklog.root_job_id == root_job_id,
        ResearchBacklog.kind == kind,
        ResearchBacklog.dedupe_key == dedupe_key))
    if row is not None:
        return row
    row = ResearchBacklog(
        root_job_id=root_job_id, parent_job_id=parent_job_id, kind=kind,
        candidate_id=candidate_id, institution_id=institution_id,
        dedupe_key=dedupe_key[:400], payload=payload, status='pending')
    session.add(row)
    session.flush()
    return row


def pending(session, root_job_id: int, kind: str, limit: int) -> list[ResearchBacklog]:
    return list(session.scalars(select(ResearchBacklog).where(
        ResearchBacklog.root_job_id == root_job_id,
        ResearchBacklog.kind == kind,
        ResearchBacklog.status == 'pending',
    ).order_by(ResearchBacklog.id).limit(limit)).all())


def pending_count(session, root_job_id: int, kind: str | None = None) -> int:
    query = select(ResearchBacklog).where(
        ResearchBacklog.root_job_id == root_job_id,
        ResearchBacklog.status == 'pending')
    if kind:
        query = query.where(ResearchBacklog.kind == kind)
    return len(session.scalars(query).all())


def mark_processed(session, row: ResearchBacklog, error: str | None = None) -> None:
    row.status = 'failed' if error else 'processed'
    row.last_error = error[-2000:] if error else None
    row.processed_at = datetime.utcnow()
    session.flush()


def requeue_stale(root_job_id: int) -> None:
    """Nothing is marked in-flight, so recovery only needs a no-op hook."""
    return None
