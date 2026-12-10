import os,sys,sqlite3,subprocess
from pathlib import Path
base=Path(r'C:\Users\KrisS\.codex\visualizations\2026\12\10\01a26101-e34b-7843-8a60-86906f0bbce0')
root=Path(r'E:\work\work2\concert-scout-live-acceptance')
target=base/'ninth-manual-input.db'
assert not target.exists()
with sqlite3.connect(f'file:{(root / "research-work/checkpoint-live-20261210/live-snapshot.db").as_posix()}?mode=ro',uri=True) as src, sqlite3.connect(target) as dst: src.backup(dst)
os.environ['DATABASE_URL']='sqlite:///'+target.as_posix()
sys.path.insert(0,str(root/'backend'))
from app.database import SessionLocal
from app import main
from app.research_models import ContactCandidate
from fastapi.testclient import TestClient
main.start_scheduler=lambda *a:None
main.stop_scheduler=lambda:None
main.dispatch_due=lambda *a:None
url='https://xn--80abaeoqbbrbgf8aea5a2a2z.xn--p1ai/library/biblioteki/tsentralnaya-gorodskaya-biblioteka/'
with SessionLocal.begin() as s:
    cc=ContactCandidate(institution_id=1,candidate_id=1,email='cbs-korolev@yandex.ru',source_url=url,affiliation_hint='головная организация')
    s.add(cc);s.flush();cid=cc.id
with TestClient(main.app) as c:
    r=c.patch(f'/api/contacts/candidates/{cid}',json={'decision':'подтвердить','affiliation':'не установлено'})
    assert r.status_code==200,r.text
with sqlite3.connect(target) as db:
    before=db.execute('select id,affiliation,confirmed_at from contacts where confirmed_at is not null order by id desc limit 1').fetchone()
out=base/'ninth-contact-output'
assert not out.exists()
result=subprocess.run([sys.executable,str(root/'tools/reprocess_live_contacts.py'),'--db',str(target),'--out-dir',str(out)],capture_output=True,text=True,encoding='utf-8',errors='replace')
with sqlite3.connect(f'file:{(out / "live-reprocessed.db").as_posix()}?mode=ro',uri=True) as db:
    after=db.execute('select id,affiliation,confirmed_at from contacts where id=?',(before[0],)).fetchone()
print('confirmation',r.status_code,'before',before,'after',after,'tool_exit',result.returncode)
