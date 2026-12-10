# -*- coding: utf-8 -*-
"""LIVE-01: регрессия на шести реальных страницах живой приёмки 10.12.2026.

Стенд: ``backend/tests/fixtures/live_cbs_pages.json`` — тексты страниц,
сохранённые живой сессией (ЦБС г. Королёв), без сетевых обращений.

Дефект: общие контакты централизованной библиотечной системы (шапка/подвал,
блок «Реквизиты») ошибочно записывались как подтверждённые CONTACT-ы каждого
филиала с принадлежностью «не установлено». Ожидание после исправления:
контакты головной организации не присваиваются филиалу автоматически; они
сохраняются кандидатами с подсказкой принадлежности и уходят на ручную
проверку. Отсутствие сведений не является доказательством отсутствия.
"""
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.research_models import (ContactCandidate, InstitutionCandidate,
                                 ManualReviewTask, SourceDocument)
from app.models import Contact, Institution
from app.source_verification import extract_contacts

FIXTURE_PATH = Path(__file__).resolve().parent / 'fixtures' / 'live_cbs_pages.json'
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding='utf-8'))

# Общие контакты ЦБС г. Королёв, обнаруженные на всех шести страницах
# живой сессии (блок «Реквизиты»/общая шапка): их запрещено автоматически
# присваивать филиалам.
CBS_SHARED_EMAIL = 'cbs-korolev@yandex.ru'
CBS_SHARED_PHONE = '+7 (495) 511-4954'


def _session(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path / 'cbs.db').as_posix())
    Base.metadata.create_all(engine)
    return Session(engine)


@pytest.mark.parametrize('page', FIXTURE['pages'],
                         ids=[p['institution'] for p in FIXTURE['pages']])
def test_cbs_shared_contacts_not_assigned_to_branch(tmp_path, page):
    with _session(tmp_path) as s:
        institution = Institution(name=page['institution'], category='библиотека',
                                  locality='Королёв')
        candidate = InstitutionCandidate(name=page['institution'],
                                         category='библиотека', locality='Королёв')
        doc = SourceDocument(url=page['url'], canonical_url=page['url'],
                             title=page['title'], text=page['text'],
                             load_status='загружен', analysis_status='ожидает анализа')
        s.add_all([institution, candidate, doc])
        s.flush()

        created = extract_contacts(s, institution, doc, candidate)
        s.flush()

        # На страницах сайта ЦБС извлечение не подтверждает принадлежность:
        # ни один контакт не становится подтверждённым Contact-ом автоматически.
        assert created > 0
        confirmed = s.scalars(select(Contact)).all()
        assert confirmed == [], (
            'автоматически присвоены контакты на странице ЦБС: '
            + str([(c.phone, c.email) for c in confirmed]))

        candidates_found = s.scalars(select(ContactCandidate)).all()
        values = {(c.phone, c.email) for c in candidates_found}
        assert (None, CBS_SHARED_EMAIL) in values
        assert (CBS_SHARED_PHONE, None) in values
        # Общие контакты ЦБС сохранены с подсказкой «головная организация»,
        # а не удалены и не выданы за собственные контакты филиала.
        shared = [c for c in candidates_found
                  if CBS_SHARED_EMAIL in (c.email or '') or CBS_SHARED_PHONE in (c.phone or '')]
        assert shared and all(c.affiliation_hint == 'головная организация'
                              for c in shared)
        assert all(c.status == 'не подтверждён' for c in candidates_found)
        # Неоднозначность передана человеку: задача ручной проверки создана.
        task = s.scalar(select(ManualReviewTask).where(
            ManualReviewTask.claim_subject == 'контакты'))
        assert task is not None and task.status == 'ожидает'


def test_fixture_covers_all_six_live_pages():
    assert len(FIXTURE['pages']) == 6
    assert len({p['institution_id'] for p in FIXTURE['pages']}) == 6
    for page in FIXTURE['pages']:
        text = page['text'] or ''
        low = text.lower()
        assert 'централизованная библиотечная система' in low
        assert CBS_SHARED_EMAIL in text and CBS_SHARED_PHONE in text
