# -*- coding: utf-8 -*-
"""Шестая приёмка P1-02: инструмент повторной обработки контактов
``tools/reprocess_live_contacts.py`` защищал manualmente подтверждённые
контакты только по affiliation; запись с confirmed_at и принадлежностью
«не установлено» удалялась, что нарушало приоритет ручной верификации.

Проверяется все допустимые комбинации происхождения/принадлежности/статуса
верификации, создание задачи повторной проверки для неоднозначных записей,
состав архива (confirmed_at/checked_at/affiliation/status) и идемпотентность
повторной обработки результата.
"""
import json
import subprocess
import sys
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models import Contact, Institution
from app.research_models import (CandidateDocument, CandidateInstitution,
                                 ContactCandidate, InstitutionCandidate,
                                 ManualReviewTask, SourceDocument)
from app.timeutil import utcnow

TOOLS = Path(__file__).resolve().parents[2] / 'tools'

CBS_TEXT = ('Реквизиты Централизованная библиотечная система города Королёв. '
            'Общий телефон +7 (495) 000-00-00, почта cbs@example.org. '
            'Контакты филиала: +7 (495) 111-11-11, филиал@example.org.')


def _build_source_db(path):
    """Исходная база: все допустимые комбинации контактов одной библиотеки."""
    engine = create_engine('sqlite:///' + str(path))
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        inst = Institution(name='Центральная городская библиотека',
                           category='библиотека', locality='Королёв')
        cand = InstitutionCandidate(name='Центральная городская библиотека',
                                    category='библиотека', locality='Королёв')
        doc = SourceDocument(
            url='https://example.org/cbs/', canonical_url='https://example.org/cbs/',
            title='Центральная городская библиотека — Королёв', text=CBS_TEXT,
            load_status='загружен', analysis_status='ожидает анализа',
            checksum='cbs1')
        other_doc = SourceDocument(
            url='https://example.org/other/', canonical_url='https://example.org/other/',
            title='Страница учреждения',
            text='Учреждение. Прочий контакт: other@example.org. '
                 'Телефон учреждения +7 (496) 222-22-22.',
            load_status='загружен', analysis_status='ожидает анализа',
            checksum='other1')
        s.add_all([inst, cand, doc, other_doc])
        s.flush()
        s.add(CandidateInstitution(candidate_id=cand.id, institution_id=inst.id))
        s.add(CandidateDocument(candidate_id=cand.id, document_id=doc.id))
        s.add(CandidateDocument(candidate_id=cand.id, document_id=other_doc.id))
        now = utcnow()
        s.add_all([
            # (a) автоматическая ошибка прежнего extractor-а: подлежит исправлению
            Contact(institution_id=inst.id, phone='+7 (495) 000-00-00',
                    source_url='https://example.org/cbs/',
                    affiliation='не установлено', checked_at=now),
            # (b) РУЧНОЕ решение, принадлежность «не установлено»: защищено
            Contact(institution_id=inst.id, email='cbs@example.org',
                    source_url='https://example.org/cbs/',
                    affiliation='не установлено', confirmed_at=now, checked_at=now),
            # (c) РУЧНОЕ решение с принадлежностью «филиал»: защищено
            Contact(institution_id=inst.id, phone='+7 (495) 111-11-11',
                    source_url='https://example.org/cbs/',
                    affiliation='филиал', confirmed_at=now, checked_at=now),
            # (d) неоднозначная: значение не найдено в тексте страницы-источника
            Contact(institution_id=inst.id, email='ambiguous@example.org',
                    source_url='https://example.org/cbs/',
                    affiliation='не установлено', checked_at=now),
            # (e) страница вне области ЦБС: авто-присвоение не является ошибкой
            Contact(institution_id=inst.id, email='other@example.org',
                    source_url='https://example.org/other/',
                    affiliation='не установлено', checked_at=now),
        ])
        s.flush()
        s.commit()  # Session(...) не коммитит автоматически при выходе


def _run_tool(src, out):
    result = subprocess.run(
        [sys.executable, str(TOOLS / 'reprocess_live_contacts.py'),
         '--db', str(src), '--out-dir', str(out)],
        capture_output=True, text=True, encoding='utf-8', errors='replace')
    if result.returncode != 0:
        raise AssertionError('инструмент завершился с ошибкой:\n'
                             f'{result.stdout[-800:]}\n{result.stderr[-800:]}')
    return result


def _contact_rows(db_path):
    engine = create_engine('sqlite:///' + str(db_path))
    with Session(engine) as s:
        return sorted(
            [(c.phone, c.email, c.affiliation, c.confirmed_at is not None)
             for c in s.scalars(select(Contact)).all()],
            key=lambda row: (row[0] or '', row[1] or ''))


def test_tool_protects_manual_contacts_and_is_idempotent(tmp_path):
    src = tmp_path / 'sixth-manual-input.db'
    _build_source_db(src)
    out1 = tmp_path / 'out1'
    out2 = tmp_path / 'out2'

    _run_tool(src, out1)
    processed = out1 / 'live-reprocessed.db'
    assert processed.exists()

    rows = _contact_rows(processed)
    emails = {r[1] for r in rows}
    phones = {r[0] for r in rows}
    # Ручные решения защищены независимо от значения affiliation.
    assert 'cbs@example.org' in emails, \
        'ручной контакт с affiliation «не установлено» удалён'
    assert '+7 (495) 111-11-11' in phones, \
        'ручной контакт с принадлежностью «филиал» удалён'
    protected = [r for r in rows if r[3]]
    assert len(protected) == 2
    # Автоматически ошибочное присвоение исправлено.
    assert '+7 (495) 000-00-00' not in phones
    # Неоднозначная и внеобластная записи сохранены.
    assert 'ambiguous@example.org' in emails
    assert 'other@example.org' in emails

    engine = create_engine('sqlite:///' + str(processed))
    with Session(engine) as s:
        tasks = s.scalars(select(ManualReviewTask).where(
            ManualReviewTask.claim_subject == 'контакты')).all()
        assert tasks, 'задача повторной ручной проверки не создана'
        # Кандидаты не задублированы для защищённых ручных значений.
        cands = s.scalars(select(ContactCandidate)).all()
        assert len({(c.phone, c.email) for c in cands}) == len(cands)

    # Архив решений: полная история верификации и статус по каждой строке.
    archive = json.loads((out1 / 'removed-contacts.json').read_text(encoding='utf-8'))
    records = archive['removed_contacts']
    assert any('cbs@example.org' in (r.get('email') or '') for r in records), \
        'защищённый ручной контакт не отражён в архиве со статусом'
    for record in records:
        assert 'confirmed_at' in record and 'checked_at' in record
        assert 'affiliation' in record and record.get('status')

    # Повторная обработка РЕЗУЛЬТАТА идемпотентна: ноль удалений, тот же состав.
    _run_tool(processed, out2)
    assert _contact_rows(out2 / 'live-reprocessed.db') == rows
    report2 = json.loads((out2 / 'reprocess-report.json').read_text(encoding='utf-8'))
    assert report2['totals']['removed_contacts'] == 0
    assert report2['totals']['protected_manual'] == 2


SHARED_TEXT = ('Реквизиты Централизованная библиотечная система города Королёв. '
               'Общий телефон +7 (495) 511-4954, почта cbs-korolev@yandex.ru.')


def _build_shared_source_db(path):
    """Ручной общий контакт ЦБС + автоматический общий контакт ЦБС."""
    engine = create_engine('sqlite:///' + str(path))
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        inst = Institution(name='Библиотека №12', category='библиотека',
                           locality='Королёв')
        cand = InstitutionCandidate(name='Библиотека №12', category='библиотека',
                                    locality='Королёв')
        doc = SourceDocument(url='https://example.org/cbs/12/',
                             canonical_url='https://example.org/cbs/12/',
                             title='Библиотека №12 — Королёв', text=SHARED_TEXT,
                             load_status='загружен',
                             analysis_status='ожидает анализа', checksum='sh1')
        s.add_all([inst, cand, doc])
        s.flush()
        s.add(CandidateInstitution(candidate_id=cand.id, institution_id=inst.id))
        s.add(CandidateDocument(candidate_id=cand.id, document_id=doc.id))
        now = utcnow()
        s.add_all([
            # РУЧНОЕ решение с общим контактом ЦБС: защищено, конфликт —
            # предупреждение + задача повторной проверки (седьмая приёмка).
            Contact(institution_id=inst.id, phone='+7 (495) 511-4954',
                    source_url='https://example.org/cbs/12/',
                    affiliation='не установлено', confirmed_at=now,
                    checked_at=now),
            # Автоматический общий контакт: подлежит удалению.
            Contact(institution_id=inst.id, email='cbs-korolev@yandex.ru',
                    source_url='https://example.org/cbs/12/',
                    affiliation='не установлено', checked_at=now),
        ])
        s.flush()
        s.commit()


def test_tool_warns_not_fails_on_manual_shared_contact(tmp_path):
    src = tmp_path / 'shared-input.db'
    _build_shared_source_db(src)
    out = tmp_path / 'out-shared'
    # Инструмент НЕ должен завершаться ошибкой из-за защищённого ручного
    # решения (седьмая приёмка: ошибка завершала обработку).
    _run_tool(src, out)
    processed = out / 'live-reprocessed.db'
    rows = _contact_rows(processed)
    phones = {r[0] for r in rows}
    emails = {r[1] for r in rows}
    assert '+7 (495) 511-4954' in phones, 'ручной общий контакт удалён'
    assert 'cbs-korolev@yandex.ru' not in emails, 'автоматический общий контакт сохранён'
    report = json.loads((out / 'reprocess-report.json').read_text(encoding='utf-8'))
    assert report['totals']['removed_contacts'] == 1
    assert report['totals']['protected_manual'] == 1
    assert len(report['checks']['shared_cbs_contacts_manual']) == 1
    assert report['checks']['shared_cbs_contacts_auto'] == []
    assert report['warnings'], 'предупреждение о конфликте ручного решения не зафиксировано'
    engine = create_engine('sqlite:///' + str(processed))
    with Session(engine) as s:
        tasks = s.scalars(select(ManualReviewTask).where(
            ManualReviewTask.claim_subject == 'контакты')).all()
        assert any('Вручную подтверждённый контакт' in (t.reason or '')
                   or 'Вручную подтверждённый контакт' in (t.comment or '')
                   for t in tasks), \
            'задача (или комментарий к задаче) повторной проверки конфликта не созданы'
