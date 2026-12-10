import os
import socket
import subprocess
import sys
import time
from pathlib import Path
import sqlite3

def test_real_app_restart_dispatches_recovered_job(tmp_path):
    worker=tmp_path/'server.py'
    worker.write_text(r'''
import os,sys
from app import main, research_runner, settings_service
from app.database import SessionLocal
from app.research_models import ResearchJob
from app.codex_provider import ResearchResponse
import uvicorn
class Provider:
    last_kind='research'; last_provider='fake'; last_model='test'; last_prompt_version='t'; last_schema_version='t'; last_raw='{}'; last_validated=True; last_validation_result='validated'; last_validation_error=None
    def __init__(self,*args): pass
    async def research(self,task):
        if sys.argv[1]=='crash': os._exit(23)
        return ResearchResponse(institutions=[])
research_runner.ResearchProvider=Provider
settings=dict(settings_service.DEFAULTS)
settings.update(direction_max_iterations=1,direction_stale_iterations=1,max_provider_calls_per_job=10)
settings_service.effective=lambda:settings
if sys.argv[1]=='crash':
    with SessionLocal.begin() as s:
        j=ResearchJob(task='research',provider='fake',requested_locality='Королёв',status='QUEUED',kind='discovery',result={'search_plan':[{'id':0,'status':'pending','locality':'Королёв','category':'библиотека'}]})
        s.add(j)
uvicorn.run(main.app,host='127.0.0.1',port=int(sys.argv[2]),log_level='error')
''',encoding='utf-8')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
    env=os.environ.copy()
    env['DATABASE_URL']='sqlite:///'+(tmp_path/'app.db').as_posix()
    env['PYTHONPATH']=str(Path(__file__).resolve().parents[1])
    first=subprocess.Popen([sys.executable,str(worker),'crash',str(port)],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    try:
        assert first.wait(timeout=25)==23
        second=subprocess.Popen([sys.executable,str(worker),'resume',str(port)],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            deadline=time.monotonic()+25
            while time.monotonic()<deadline:
                with sqlite3.connect(tmp_path/'app.db') as db:
                    state=db.execute('select status from research_jobs where id=1').fetchone()[0]
                if state=='COMPLETED': break
                assert second.poll() is None
                time.sleep(.2)
            assert state=='COMPLETED'
        finally:
            second.terminate()
            second.wait(timeout=10)
    finally:
        if first.poll() is None: first.kill()
