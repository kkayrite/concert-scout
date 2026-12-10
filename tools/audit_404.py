"""Read-only inspection of a saved acceptance DB; no requests are made."""
import json
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urldefrag

db_path, output_path = map(Path, sys.argv[1:3])
db = sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)
db.row_factory = sqlite3.Row
raw = db.execute('select raw_response from provider_calls where id=1').fetchone()[0]
result = json.loads(raw)
items = result['institutions']
rows = []
query = '''select a.id,a.candidate_id,c.name,d.url,a.error_code,a.message
           from source_attempts a join source_documents d on d.id=a.document_id
           join institution_candidates c on c.id=a.candidate_id order by a.id'''
for row in db.execute(query):
    proposed = [item for item in items if item['name'] == row['name']]
    found = any(row['url'] in item['sources'] for item in proposed)
    m = re.search(r"for url '([^']+)'", row['message'] or '')
    rows.append({'attempt_id':row['id'], 'candidate_id':row['candidate_id'],
                 'candidate':row['name'], 'original_in_model_response':found,
                 'original_url':row['url'] if found else None,
                 'stored_url':row['url'], 'normalized_url':urldefrag(row['url'])[0],
                 'http_url_from_error':m.group(1) if m else None,
                 'status':row['error_code'],
                 'redirect_chain':'не сохранена',
                 'search_result':'не сохранён',
                 'visited_by_model':'не установлено'})
output_path.write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
print('attempts',len(rows),'model_matches',sum(r['original_in_model_response'] for r in rows),
      'unique_urls',len({r['stored_url'] for r in rows}))
