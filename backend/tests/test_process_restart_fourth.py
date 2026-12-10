import os
import subprocess
import sys
from pathlib import Path

def test_real_process_restart_resumes_iteration(tmp_path):
    worker = tmp_path / 'worker.py'
    worker.write_text(r'''
import asyncio, os, sys
from pathlib import Path
from app.database import Base, engine, SessionLocal
from app import models, research_models, research_runner, settings_service
from app.codex_provider import ResearchResponse
from app.research_models import ResearchJob
Base.metadata.create_all(engine)
settings=dict(settings_service.DEFAULTS)
settings.update(direction_max_iterations=3, direction_stale_iterations=3, max_provider_calls_per_job=10)
settings_service.effective=lambda: settings
class Provider:
    last_kind='research'; last_provider='codex'; last_model='test'; last_prompt_version='test'; last_schema_version='test'; last_raw='{}'; last_validated=True; last_validation_result='validated'; last_validation_error=None
    async def research(self, task):
        if sys.argv[1] == 'crash': os._exit(23)
        return ResearchResponse(institutions=[])
if sys.argv[1]=='crash':
    with SessionLocal.begin() as s:
        j=ResearchJob(task='research',provider='codex',requested_locality='Королёв',status='RUNNING',kind='discovery',result={'search_plan':[{'id':0,'status':'pending','locality':'Королёв','category':'библиотека','iterations':1}]})
        s.add(j); s.flush(); jid=j.id
    asyncio.run(research_runner._discover(Provider(),jid,jid,10,{'search_plan':[{'id':0,'status':'pending','locality':'Королёв','category':'библиотека','iterations':1}]},[]))
else:
    research_runner.recover_interrupted()
    with SessionLocal() as s:
        job=s.get(ResearchJob,1); assert job.status=='QUEUED'; state=job.result
    asyncio.run(research_runner._discover(Provider(),1,1,10,state,[]))
    with SessionLocal() as s:
        plan=s.get(ResearchJob,1).result['search_plan'][0]
        assert plan['iterations']==3, plan
''', encoding='utf-8')
    env=os.environ.copy()
    env['DATABASE_URL']='sqlite:///'+(tmp_path/'restart.db').as_posix()
    env['PYTHONPATH']=str(Path(__file__).resolve().parents[1])
    assert subprocess.run([sys.executable,str(worker),'crash'],env=env).returncode==23
    result=subprocess.run([sys.executable,str(worker),'resume'],env=env,capture_output=True,text=True,encoding='utf-8',errors='replace')
    assert result.returncode==0, result.stderr

def test_concurrent_first_reservation(tmp_path, monkeypatch):
    import threading
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.database import Base
    from app import research_budget, settings_service
    engine=create_engine('sqlite:///'+(tmp_path/'budget.db').as_posix(),connect_args={'timeout':10})
    Base.metadata.create_all(engine)
    factory=sessionmaker(bind=engine)
    monkeypatch.setattr(settings_service,'effective',lambda:{'max_provider_calls_per_job':1})
    barrier=threading.Barrier(2)
    outcomes=[]
    def run():
        try:
            with factory.begin() as s:
                barrier.wait(timeout=5)
                research_budget.reserve(s,1,'provider_call')
            outcomes.append('ok')
        except research_budget.BudgetExhausted:
            outcomes.append('exhausted')
        except Exception as exc:
            outcomes.append(type(exc).__name__)
    threads=[threading.Thread(target=run) for _ in range(2)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=15)
    assert sorted(outcomes)==['exhausted','ok']
