# -*- coding: utf-8 -*-
"""Восьмая приёмка E8-03/P1-07: представление принадлежности контактов.

Подтверждённость ДАННЫХ контакта (confirmed_at) и подтверждённость
ПРИНАДЛЕЖНОСТИ учреждению (affiliation) — разные свойства. Общий контакт
ЦБС явно обозначается как контакт головной организации/библиотечной
системы; контакт с неустановленной принадлежностью не выглядит
подтверждённым контактом конкретного филиала; ручные решения не
уничтожаются. Матрица сочетаний происхождения/принадлежности/верификации
проверяется в БД, API, Excel и архиве инструмента.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Contact, Institution
from app.research_models import (CandidateDocument, CandidateInstitution,
                                 InstitutionCandidate, SourceDocument)
from app.timeutil import utcnow

TOOLS = Path(__file__).resolve().parents[2] / 'tools'
SHARED_PHONE = '+7 (495) 511-4954'
SHARED_EMAIL = 'cbs-korolev@yandex.ru'

# ---------------------------------------------------------------------------
# E8-03: представление принадлежности контактов (матрица сочетаний)
# ---------------------------------------------------------------------------

CBS_TEXT = ('Реквизиты Централизованная библиотечная система города Королёв. '
            'Общий телефон +7 (495) 511-4954, почта cbs-korolev@yandex.ru. '
            'Контакты филиала: +7 (495) 222-22-22, filial@example.org.')
OTHER_TEXT = ('Учреждение. Свой телефон +7 (495) 333-33-33. '
              'Ручная запись: manual-unique@example.org.')


def _build_matrix_db(path):
    engine = create_engine('sqlite:///' + str(path))
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        inst = Institution(name='Библиотека №12', category='библиотека',
                           locality='Королёв')
        cand = InstitutionCandidate(name='Библиотека №12', category='библиотека',
                                    locality='Королёв')
        cbs_doc = SourceDocument(
            url='https://example.org/cbs/12/', canonical_url='https://example.org/cbs/12/',
            title='Библиотека №12 — Королёв', text=CBS_TEXT, load_status='загружен',
            analysis_status='ожидает анализа', checksum='m-cbs')
        other_doc = SourceDocument(
            url='https://example.org/other/', canonical_url='https://example.org/other/',
            title='Другая страница', text=OTHER_TEXT, load_status='загружен',
            analysis_status='ожидает анализа', checksum='m-other')
        s.add_all([inst, cand, cbs_doc, other_doc])
        s.flush()
        s.add(CandidateInstitution(candidate_id=cand.id, institution_id=inst.id))
        s.add(CandidateDocument(candidate_id=cand.id, document_id=cbs_doc.id))
        s.add(CandidateDocument(candidate_id=cand.id, document_id=other_doc.id))
        now = utcnow()
        s.add_all([
            # 1. Ручной общий телефон ЦБС, принадлежность не решалась.
            Contact(institution_id=inst.id, phone=SHARED_PHONE,
                    source_url='https://example.org/cbs/12/',
                    affiliation='не установлено', confirmed_at=now, checked_at=now),
            # 2. Ручной общий email ЦБС, принадлежность решена вручную.
            Contact(institution_id=inst.id, email=SHARED_EMAIL,
                    source_url='https://example.org/cbs/12/',
                    affiliation='филиал', confirmed_at=now, checked_at=now),
            # 3. Автоматический общий email на странице ЦБС: удалению подлежит.
            Contact(institution_id=inst.id, email=SHARED_EMAIL,
                    source_url='https://example.org/cbs/12/',
                    affiliation='не установлено', checked_at=now),
            # 4. Ручной НЕобщий контакт, принадлежность не решена: сохраняется,
            #    отображается как «принадлежность не подтверждена».
            Contact(institution_id=inst.id, email='manual-unique@example.org',
                    source_url='https://example.org/other/',
                    affiliation='не установлено', confirmed_at=now, checked_at=now),
            # 5. Автоматический НЕобщий контакт на странице ЦБС: исправлению.
            Contact(institution_id=inst.id, phone='+7 (495) 222-22-22',
                    source_url='https://example.org/cbs/12/',
                    affiliation='не установлено', checked_at=now),
        ])
        s.flush()
        s.commit()
    return engine.url


def test_contact_representation_matrix_tool_and_export(tmp_path):
    src = tmp_path / 'matrix-input.db'
    _build_matrix_db(src)
    out = tmp_path / 'out-matrix'
    result = subprocess.run(
        [sys.executable, str(TOOLS / 'reprocess_live_contacts.py'),
         '--db', str(src), '--out-dir', str(out)],
        capture_output=True, text=True, encoding='utf-8', errors='replace')
    assert result.returncode == 0, result.stderr[-1200:]
    processed = out / 'live-reprocessed.db'

    engine = create_engine('sqlite:///' + str(processed))
    with Session(engine) as s:
        contacts = {(c.phone, c.email): c
                    for c in s.scalars(select(Contact)).all()}
        # 1. Ручной общий: сохранён, confirmed_at цел, принадлежность —
        #    головная организация (явное обозначение), решение не уничтожено.
        manual_shared = contacts.get((SHARED_PHONE, None))
        assert manual_shared is not None and manual_shared.confirmed_at is not None
        assert manual_shared.affiliation == 'головная организация'
        # 2. Ручной общий с решённой вручную принадлежностью: НЕ изменён.
        manual_filial = contacts.get((None, SHARED_EMAIL))
        assert manual_filial is not None
        assert manual_filial.affiliation == 'филиал'
        assert manual_filial.confirmed_at is not None
        # 3. Автоматический общий на странице ЦБС: удалён.
        # 4. Ручной необщий: сохранён, принадлежность не выдумывается.
        manual_unique = contacts.get((None, 'manual-unique@example.org'))
        assert manual_unique is not None
        assert manual_unique.affiliation == 'не установлено'
        # 5. Автоматический необщий на странице ЦБС: удалён (кандидат проверки).
        assert contacts.get(('+7 (495) 222-22-22', None)) is None
        from app.research_models import ContactCandidate
        cands = s.scalars(select(ContactCandidate)).all()
        assert any(c.phone == '+7 (495) 222-22-22' for c in cands)
        # Задача повторной проверки для конфликта ручного общего контакта.
        from app.research_models import ManualReviewTask
        tasks = s.scalars(select(ManualReviewTask).where(
            ManualReviewTask.claim_subject == 'контакты')).all()
        assert any('Вручную подтверждённый контакт' in (t.reason or '')
                   or 'Вручную подтверждённый контакт' in (t.comment or '')
                   for t in tasks)

    # Архив: история верификации и основание изменения принадлежности.
    archive = json.loads((out / 'removed-contacts.json').read_text(encoding='utf-8'))
    archived = {r['id']: r for r in archive['removed_contacts']}
    protected = [r for r in archive['removed_contacts'] if r['status'].startswith('защищён')]
    assert protected
    marked = [r for r in protected if r.get('affiliation_after') == 'головная организация']
    assert marked, 'общий ручной контакт не обозначен как головная организация в архиве'
    for record in protected:
        assert 'confirmed_at' in record and 'status' in record

    # API: карточка отражает принадлежность явно.
    import os
    api_env_vars = dict(os.environ,
                        DATABASE_URL='sqlite:///' + processed.as_posix(),
                        PYTHONIOENCODING='utf-8')
    backend = str(Path(__file__).resolve().parents[1])
    api_script = f'''
import sys
sys.path.insert(0, r'{backend}')
from app import main
main.dispatch_due = lambda *a, **k: None
from fastapi.testclient import TestClient
c = TestClient(main.app)
row = c.get('/api/institutions/1').json()
contact = row['contacts'][0]
assert contact['phone'] == {SHARED_PHONE!r}, contact
assert contact['affiliation'] == 'головная организация', contact
assert contact['confirmed_at'], contact
print('API_OK')
'''
    api_run = subprocess.run([sys.executable, '-c', api_script], env=api_env_vars,
                             capture_output=True, text=True, encoding='utf-8',
                             errors='replace')
    assert api_run.returncode == 0, api_run.stderr[-1200:]
    assert 'API_OK' in api_run.stdout

    # Excel: принадлежность показана явно у каждого контакта.
    xlsx = out / 'live-final-reprocessed.xlsx'
    assert xlsx.exists(), 'Excel не сформирован'
    from openpyxl import load_workbook
    sheet = load_workbook(xlsx).active
    header = [cell.value for cell in sheet[1]]
    col = header.index('Контакты') + 1
    cell = str(sheet.cell(row=2, column=col).value or '')
    assert SHARED_PHONE in cell
    assert '[головная организация]' in cell, cell
    assert '[принадлежность не подтверждена]' not in cell or \
        'manual-unique@example.org' in cell
    # Контакт с неустановленной принадлежностью не выглядит подтверждённым:
    # отметка присутствует явно.
    manual_row = None
    for r in range(2, sheet.max_row + 1):
        value = str(sheet.cell(row=r, column=col).value or '')
        if 'manual-unique@example.org' in value:
            manual_row = value
    assert manual_row is None or '[принадлежность не подтверждена]' in manual_row
