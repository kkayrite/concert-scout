import os, subprocess, sys

def test_manual_evidence_contributes_to_score(tmp_path):
    env=dict(os.environ,DATABASE_URL='sqlite:///'+(tmp_path/'manual.db').as_posix())
    code="""from fastapi.testclient import TestClient
from app.main import app
from app.database import SessionLocal
from app.models import Institution
from app.research_models import InstitutionCandidate,CandidateInstitution,SourceDocument,ManualReviewTask
with SessionLocal.begin() as s:
    i=Institution(name='Проверенная библиотека',category='библиотека'); s.add(i); s.flush()
    c=InstitutionCandidate(name=i.name); s.add(c); s.flush(); s.add(CandidateInstitution(candidate_id=c.id,institution_id=i.id))
    d=SourceDocument(url='https://example.org',canonical_url='https://example.org',load_status='не загружен'); s.add(d); s.flush()
    t=ManualReviewTask(candidate_id=c.id,document_id=d.id,reason='robots.txt',question='Есть инструмент?',potential_value='инструмент'); s.add(t); s.flush(); task_id=t.id
client=TestClient(app)
r=client.patch('/api/manual-review/'+str(task_id),json={'status':'выполнено','criterion':'acoustic_instrument','decision':'подтверждено','evidence':'Личное посещение: рояль в зале'})
assert r.status_code==200,r.text
assert client.get('/api/institutions').json()[0]['score']==30
"""
    subprocess.run([sys.executable,'-c',code],env=env,check=True)
