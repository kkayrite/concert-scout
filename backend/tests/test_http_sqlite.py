import os, subprocess, sys

def test_search_disabled_and_empty_export(tmp_path):
    env = dict(os.environ, DATABASE_URL='sqlite:///' + (tmp_path / 'http.db').as_posix())
    code = """from fastapi.testclient import TestClient
from app.main import app
c=TestClient(app)
r=c.get('/api/export.xlsx')
assert r.status_code==404
assert 'пуст' in r.json()['detail']
from app.database import SessionLocal
from app.models import Institution
from app.research_models import InstitutionCandidate
with SessionLocal.begin() as s:
    old=Institution(name='Старая непроверенная запись',category='библиотека'); s.add(old); s.flush()
    s.add(InstitutionCandidate(name=old.name,legacy_id=old.id,status='требует ручной проверки'))
assert c.get('/api/institutions').json()==[]
assert c.get('/api/export.xlsx').status_code==404
"""
    subprocess.run([sys.executable, '-c', code], env=env, check=True)
