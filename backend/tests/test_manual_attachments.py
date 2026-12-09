"""User attachments (alternative evidence) for manual review tasks.

Uploads land in uploads/ (never in git) under a generated name; the original
filename is display-only. Extensions and size are restricted, unknown tasks
are rejected, and the file round-trips through the download endpoint.
"""
import os
import subprocess
import sys
from pathlib import Path

import app.database

BACKEND = str(Path(app.database.__file__).resolve().parents[1])

SEED_CODE = '''
from app.database import Base, engine, SessionLocal
import app.models, app.research_models
Base.metadata.create_all(bind=engine)
from app.research_models import (InstitutionCandidate, ManualReviewTask,
                                 SourceDocument)
with SessionLocal.begin() as s:
    c = InstitutionCandidate(name='Библиотека Тест', category='библиотека',
                             locality='Королёв', status='требует ручной проверки')
    s.add(c); s.flush()
    d = SourceDocument(url='https://example.org/robots-blocked',
                       canonical_url='https://example.org/robots-blocked',
                       load_status='не загружен')
    s.add(d); s.flush()
    s.add(ManualReviewTask(document_id=d.id, candidate_id=c.id,
                           reason='robots.txt запрещает загрузку',
                           question='Откройте источник и проверьте manualmente',
                           potential_value='Возможно подтверждение концертной деятельности'))
'''

CHECK_CODE = '''
import shutil
from pathlib import Path
from fastapi.testclient import TestClient
from app.config import BASE_DIR
from app.main import app

client = TestClient(app)
tasks = client.get('/api/manual-review').json()
assert tasks, 'ожидалась посеянная задача'
task = tasks[0]
tid = task['id']
assert task['attachments'] == []

payload = b'\\x89PNG\\r\\n\\x1a\\n fake evidence bytes'
r = client.post(f'/api/manual-review/{tid}/attachments',
                files={'file': ('evidence.png', payload, 'image/png')},
                data={'comment': 'скриншот публикации'})
assert r.status_code == 200, r.text
body = r.json()
assert body['filename'] == 'evidence.png'
assert body['size_bytes'] == len(payload)
assert body['comment'] == 'скриншот публикации'

d = client.get(f"/api/manual-review/attachments/{body['id']}")
assert d.status_code == 200
assert d.content == payload

listed = client.get('/api/manual-review').json()
assert listed[0]['attachments'][0]['filename'] == 'evidence.png'

# Неизвестная задача — 404.
nf = client.post('/api/manual-review/999/attachments',
                 files={'file': ('a.txt', b'x', 'text/plain')})
assert nf.status_code == 404

# Недопустимое расширение — 422, файл не сохраняется.
bad = client.post(f'/api/manual-review/{tid}/attachments',
                  files={'file': ('evil.exe', b'MZ', 'application/octet-stream')})
assert bad.status_code == 422

# Превышение размера — 413.
huge = client.post(f'/api/manual-review/{tid}/attachments',
                   files={'file': ('big.png', b'0' * (11 * 1024 * 1024),
                                   'image/png')})
assert huge.status_code == 413

# Уборка: файлы вложений лежат в uploads/ вне git — удаляем за собой.
task_dir = BASE_DIR / 'uploads' / 'manual-review' / str(tid)
if task_dir.exists():
    shutil.rmtree(task_dir, ignore_errors=True)
'''


def test_manual_review_attachments(tmp_path):
    db = tmp_path / 'att.db'
    env = dict(os.environ, DATABASE_URL='sqlite:///' + db.as_posix(),
               PYTHONPATH=BACKEND)
    seed = tmp_path / 'seed.py'
    seed.write_text(SEED_CODE, encoding='utf-8')
    subprocess.run([sys.executable, str(seed)], env=env, check=True)
    check = tmp_path / 'check.py'
    check.write_text(CHECK_CODE, encoding='utf-8')
    subprocess.run([sys.executable, str(check)], env=env, check=True)
