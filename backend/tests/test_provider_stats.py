"""GET /api/provider-stats aggregates only real, stored data (no invented numbers)."""
import os
import subprocess
import sys
from pathlib import Path

import app.database

BACKEND = str(Path(app.database.__file__).resolve().parents[1])

SEED_CODE = '''
from datetime import timedelta
from app.database import Base, engine, SessionLocal
import app.models, app.research_models
Base.metadata.create_all(bind=engine)
from app.research_models import (ProviderCall, ResearchJob, SourceDocument,
                                 SourceAssessment)
from app.timeutil import utcnow

with SessionLocal.begin() as s:
    now = utcnow()
    s.add(ProviderCall(kind='research', provider='codex', model='m1',
                       started_at=now - timedelta(seconds=10), finished_at=now,
                       status='success', validated=True))
    s.add(ProviderCall(kind='research', provider='codex', model='m1',
                       started_at=now - timedelta(seconds=5), finished_at=now,
                       status='success', validated=True))
    s.add(ProviderCall(kind='events', provider='opencode', model='m2',
                       started_at=now - timedelta(seconds=3), finished_at=now,
                       status='error', validated=False, error_reason='quota'))
    s.add(ResearchJob(provider='codex', task='t', requested_locality='Korolev',
                      status='COMPLETED', total_discovered=3, processed_count=2,
                      technical_retries=1, quota_waits=2, provider_switches=1))
    d1 = SourceDocument(url='https://example.org/a',
                        canonical_url='https://example.org/a',
                        load_status='загружен')
    d2 = SourceDocument(url='https://example.org/b',
                        canonical_url='https://example.org/b',
                        load_status='не загружен')
    s.add_all([d1, d2])
    s.flush()
    s.add(SourceAssessment(document_id=d2.id, loading='ошибка',
                           last_error='robots.txt'))
'''

CHECK_CODE = '''
from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)
r = client.get('/api/provider-stats')
assert r.status_code == 200, r.text
data = r.json()
providers = {p['provider']: p for p in data['providers']}
assert providers['codex']['calls'] == 2
assert providers['codex']['success'] == 2
assert providers['codex']['failed'] == 0
assert providers['codex']['kinds'] == {'research': 2}
assert providers['codex']['duration_total_seconds'] == 15.0
assert providers['codex']['duration_avg_seconds'] == 7.5
assert providers['opencode']['calls'] == 1
assert providers['opencode']['failed'] == 1
assert providers['opencode']['error_reasons'] == {'quota': 1}
assert data['jobs']['jobs_total'] == 1
assert data['jobs']['discovered'] == 3
assert data['jobs']['processed'] == 2
assert data['jobs']['technical_retries'] == 1
assert data['jobs']['quota_waits'] == 2
assert data['jobs']['provider_switches'] == 1
assert data['jobs']['by_status'] == {'COMPLETED': 1}
assert data['sources'] == {'discovered': 2, 'loaded': 1, 'unavailable': 1}
assert data['reported_limits'] is None, 'остатки лимитов не выдумываются'
by_provider = {j['provider']: j for j in data['jobs_by_provider']}
assert by_provider['codex']['completed'] == 1
assert by_provider['codex']['discovered'] == 3
'''


def test_provider_stats_endpoint(tmp_path):
    db = tmp_path / 'stats.db'
    env = dict(os.environ, DATABASE_URL='sqlite:///' + db.as_posix(),
               PYTHONPATH=BACKEND)
    seed = tmp_path / 'seed.py'
    seed.write_text(SEED_CODE, encoding='utf-8')
    subprocess.run([sys.executable, str(seed)], env=env, check=True)
    check = tmp_path / 'check.py'
    check.write_text(CHECK_CODE, encoding='utf-8')
    subprocess.run([sys.executable, str(check)], env=env, check=True)
