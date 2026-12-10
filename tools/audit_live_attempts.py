import sqlite3
from collections import defaultdict

db = sqlite3.connect('file:live-clean.db?mode=ro', uri=True)
rows = db.execute('''select a.id,d.canonical_url,a.status,a.message,a.candidate_id,a.job_id
                     from source_attempts a join source_documents d on d.id=a.document_id
                     order by a.id''')
grouped = defaultdict(list)
for ident, url, status, message, candidate, job in rows:
    grouped[url].append((ident, status, message, candidate, job))
for url, attempts in grouped.items():
    if len(attempts) > 1:
        print(url)
        for attempt in attempts:
            print(' ', attempt)
