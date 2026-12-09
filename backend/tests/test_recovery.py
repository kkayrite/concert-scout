"""Durable-queue recovery and provider-unavailability handling.

Verifies acceptance criteria that the research core already implements:
- an exhausted/unavailable provider parks the job in a WAITING state, not FAILED;
- a waiting job survives an application restart (state lives in SQLite);
- an interrupted RUNNING job is requeued on restart (see test_queue.py).
"""
import os
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import job_states, research_runner
from app.database import Base
from app.provider_errors import AllProvidersUnavailable
from app.research_models import ResearchJob


def _engine(tmp_path, name):
    engine = create_engine('sqlite:///' + (tmp_path / name).as_posix())
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


def _make_job(factory):
    with factory() as s:
        job = ResearchJob(provider='codex', task='test',
                          requested_locality='Королёв', status=job_states.QUEUED)
        s.add(job); s.commit()
        return job.id


def test_unavailable_provider_parks_waiting_not_failed(tmp_path, monkeypatch):
    factory = _engine(tmp_path, 'park.db')
    monkeypatch.setattr(research_runner, 'SessionLocal', factory)
    jid = _make_job(factory)
    research_runner._park(jid, AllProvidersUnavailable('все модели недоступны',
                                                       'provider', 300))
    with factory() as s:
        job = s.get(ResearchJob, jid)
        assert job.status == job_states.WAITING_PROVIDER
        assert job.status != job_states.FAILED, \
            'недоступность провайдера — ожидание, а не окончательная ошибка'
        # Ожидание не расходует ни бюджет попыток, ни бюджет технических повторов.
        assert job.attempt_count == 0
        assert job.technical_retries == 0
        assert job.quota_waits == 0
        assert job.next_attempt_at is not None


def test_quota_parks_waiting_quota(tmp_path, monkeypatch):
    factory = _engine(tmp_path, 'quota.db')
    monkeypatch.setattr(research_runner, 'SessionLocal', factory)
    jid = _make_job(factory)
    research_runner._park(jid, AllProvidersUnavailable('исчерпан лимит', 'quota', 600))
    with factory() as s:
        job = s.get(ResearchJob, jid)
        assert job.status == job_states.WAITING_QUOTA
        assert job.status != job_states.FAILED
        assert job.quota_waits == 1, 'ожидание квоты считается отдельно'
        assert job.technical_retries == 0


def test_waiting_queue_survives_restart(tmp_path):
    """A WAITING job is durable: a new process reads it back intact and
    dispatchable, so the queue is not lost across a restart."""
    db = tmp_path / 'q.db'
    env = dict(os.environ, DATABASE_URL='sqlite:///' + db.as_posix())
    setup = (
        'from datetime import timedelta\n'
        'from app.database import Base, engine, SessionLocal\n'
        'import app.models, app.research_models\n'
        'Base.metadata.create_all(bind=engine)\n'
        'from app.research_models import ResearchJob\n'
        'from app.timeutil import utcnow\n'
        'with SessionLocal.begin() as s:\n'
        "    s.add(ResearchJob(provider='codex', task='t', requested_locality='Korolev',"
        " status='WAITING_QUOTA', next_attempt_at=utcnow()+timedelta(hours=1)))\n"
    )
    subprocess.run([sys.executable, '-c', setup], env=env, check=True)
    # "Restart": a fresh process must see the waiting job, still dispatchable.
    check = (
        'from sqlalchemy import select\n'
        'from app.database import SessionLocal\n'
        'from app.research_models import ResearchJob\n'
        'from app import job_states\n'
        'with SessionLocal() as s:\n'
        '    job = s.scalar(select(ResearchJob))\n'
        "    assert job.status == 'WAITING_QUOTA'\n"
        '    assert job.status in job_states.DISPATCHABLE\n'
        '    assert job.next_attempt_at is not None\n'
    )
    subprocess.run([sys.executable, '-c', check], env=env, check=True)
