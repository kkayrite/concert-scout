import os,sys,asyncio
os.environ['DATABASE_URL']='sqlite:///C:/Users/KrisS/.codex/visualizations/2026/12/10/01a26101-e34b-7843-8a60-86906f0bbce0/ninth-probe.db'
sys.path.insert(0,r'E:\work\work2\concert-scout-live-acceptance\backend')
from app.opencode_provider import OpenCodeProvider
from app.provider_errors import QuotaExceeded,failure_reason
p=OpenCodeProvider('.',models=['opencode/test-free'])
async def fail(*args):
    e=QuotaExceeded('free usage limit reached');e.shared=True;e.retry_after=3600;raise e
p._invoke=fail
async def run():
    try: await p.research('test')
    except Exception as e: print('actual_type',type(e).__name__,'reason',failure_reason(e),'retry_after',getattr(e,'retry_after',None),'shared',getattr(e,'shared',None))
asyncio.run(run())
