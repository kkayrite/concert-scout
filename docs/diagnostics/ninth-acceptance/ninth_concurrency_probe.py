import os,sys,asyncio,uuid
os.environ['DATABASE_URL']='sqlite:///C:/Users/KrisS/.codex/visualizations/2026/12/10/01a26101-e34b-7843-8a60-86906f0bbce0/ninth-probe.db'
sys.path.insert(0,r'E:\work\work2\concert-scout-live-acceptance\backend')
from app.database import SessionLocal
from app import main
from app.research_models import ResearchJob,ResearchOperationKey
from sqlalchemy import select
import httpx
main.dispatch_due=lambda *args:None
with SessionLocal.begin() as s:
    root=ResearchJob(task='concurrent',provider='opencode',requested_locality='x',status='COMPLETED',kind='discovery',result={'identified':[]})
    s.add(root);s.flush();rid=root.id
async def run():
    keys=[uuid.uuid4().hex for _ in range(8)]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),base_url='http://test') as c:
        rs=await asyncio.gather(*[c.post(f'/api/research-jobs/{rid}/continue',headers={'Idempotency-Key':k}) for k in keys])
        print('responses',[(r.status_code,r.json()['id'],r.json()['reason']) for r in rs])
    with SessionLocal() as s:
        rows=s.scalars(select(ResearchOperationKey).where(ResearchOperationKey.operation_key.in_(keys))).all()
        print('stored',len(rows),'ids',sorted({x.job_id for x in rows}))
asyncio.run(run())
