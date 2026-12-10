import json, sqlite3, urllib.request, hashlib
from pathlib import Path
from openpyxl import load_workbook
root=Path(__file__).resolve().parents[1]
base='http://127.0.0.1:18010'
def get(path):
    with urllib.request.urlopen(base+path, timeout=30) as r: return r.read()
cards=json.loads(get('/api/institutions'))
db=sqlite3.connect('file:'+str(root/'live-clean.db').replace('\\','/')+'?mode=ro', uri=True)
tables=['institution_candidates','institutions','source_documents','claims','evidence','provider_calls','source_attempts']
counts={t:db.execute('select count(*) from '+t).fetchone()[0] for t in tables}
rows=[]
for c in cards:
    for s in c['sources']:
        text=s.get('extracted_text') or ''
        rows.append({'id':c['id'],'name':c['name'],'address':c['address'],'source':s['url'],'title':s['title'],'text':text,'contacts':c['contacts'],'claims':c['claims']})
out=root/'live-final.xlsx';out.write_bytes(get('/api/export.xlsx'))
sheet=load_workbook(out,data_only=True).active
xlsx=list(sheet.values)
result={'counts':counts,'cards':rows,'xlsx_rows':len(xlsx)-1,'xlsx_sha256':hashlib.sha256(out.read_bytes()).hexdigest(),'xlsx_values':xlsx}
(root/'live-evidence.json').write_text(json.dumps(result,ensure_ascii=False,indent=2,default=str),encoding='utf8')
print(json.dumps({'counts':counts,'xlsx_rows':len(xlsx)-1,'xlsx_sha256':result['xlsx_sha256']},ensure_ascii=False))
