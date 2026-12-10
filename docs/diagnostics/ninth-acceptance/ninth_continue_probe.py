import os,sys,uuid
os.environ['DATABASE_URL']='sqlite:///C:/Users/KrisS/.codex/visualizations/2026/12/10/01a26101-e34b-7843-8a60-86906f0bbce0/ninth-probe.db'
sys.path.insert(0,r'E:\work\work2\concert-scout-live-acceptance\backend')
from app.database import Base,engine,SessionLocal
from app import models,research_models,main
from app.research_models import ResearchJob,ResearchBudget,ResearchOperationKey
from fastapi.testclient import TestClient
from sqlalchemy import select
Base.metadata.create_all(engine)
main.dispatch_due=lambda *a:None
main.start_scheduler=lambda *a:None
main.stop_scheduler=lambda:None
with SessionLocal.begin() as s:
    root=ResearchJob(task='test',provider='opencode',requested_locality='x',status='PARTIALLY_COMPLETED',kind='discovery',result={'identified':[]})
    s.add(root);s.flush();rid=root.id
    s.add(ResearchBudget(root_job_id=rid,provider_calls=30,document_loads=40,event_calls=0,image_calls=0))
with TestClient(main.app) as c:
    p=f'/api/research-jobs/{rid}/continue'
    def call(k):
        r=c.post(p,headers={'Idempotency-Key':k});assert r.status_code==202,r.text;return r.json()
    keys=[uuid.uuid4().hex for _ in range(4)]
    abc=[call(k) for k in keys[:3]]
    with SessionLocal.begin() as s:s.get(ResearchJob,abc[0]['id']).status='COMPLETED'
    replay=[call(k) for k in keys[:3]]
    d=call(keys[3])
    with SessionLocal() as s:
        bindings=[(x.operation_key,x.job_id) for x in s.scalars(select(ResearchOperationKey)).all()]
        budget=s.get(ResearchBudget,rid)
        print('accepted',abc,'replay',replay,'D',d,'bindings',bindings,'original_budget',budget.provider_calls,budget.document_loads)
    assert len({x['id'] for x in abc+replay})==1
    assert d['id']!=abc[0]['id']
