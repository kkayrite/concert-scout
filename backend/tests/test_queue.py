import os, subprocess, sys

def test_recover_interrupted_job(tmp_path):
    env = dict(os.environ, DATABASE_URL='sqlite:///' + (tmp_path / 'queue.db').as_posix())
    script = """from app.main import app
from app.database import SessionLocal
from app.research_models import ResearchJob
from app.research_runner import recover_interrupted
from fastapi.testclient import TestClient
with SessionLocal.begin() as s:
    s.add(ResearchJob(provider='codex',task='test',requested_locality='Королёв',status='выполняется'))
recover_interrupted()
c=TestClient(app)
jobs=c.get('/api/research-jobs').json()
assert jobs[0]['status']=='QUEUED'
assert jobs[0]['status_label']=='в очереди'
assert c.get('/api/candidates').json()==[]
"""
    subprocess.run([sys.executable, '-c', script], env=env, check=True)
