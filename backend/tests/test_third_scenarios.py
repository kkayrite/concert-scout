# -*- coding: utf-8 -*-
"""Сценарии третьей независимой приёмки (THIRD_ACCEPTANCE.md, разделы 2-8).

Бизнес-инварианты проверяются через фактические точки входа приложения:
execute_job/диспетчер очереди, API (TestClient), а не только вспомогательные
функции. Жёсткий лимит и резервирование — централизованный механизм
(research_budget); составные задачи — вопросы с разрешением; PDF-маршрутизация;
сохранность подтверждённых контактов.
"""
import asyncio
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base, SessionLocal as AppSession
from app.models import Contact, Institution
from app.research_models import (CandidateDocument, ContactCandidate,
                                 InstitutionCandidate, ManualReviewAction,
                                 ManualReviewTask, ResearchJob, SourceDocument)
from app import research_runner
from app import settings_service
from app.codex_provider import EventResponse, ResearchResponse
from app.research_budget import BudgetExhausted, reserve, snapshot
from app.research_runner import (_process_candidate, _research_events,
                                 execute_job)


def _settings(**overrides):
    base = dict(settings_service.DEFAULTS)
    base.update(overrides)
    return base


class ScriptedProvider:
    last_kind = 'research'
    last_provider = 'codex'
    last_model = 'test'
    last_prompt_version = 'test'
    last_schema_version = 'test'
    last_validation_result = 'validated'
    last_validation_error = None
    last_validated = True
    last_raw = None

    def __init__(self, responses=(), events=()):
        self.responses = list(responses)
        self.events = list(events)
        self.calls = 0
        self.event_calls = 0

    async def research(self, task):
        self.calls += 1
        if self.responses:
            return self.responses.pop(0)
        return ResearchResponse.model_validate({'institutions': []})

    async def research_events(self, task):
        self.event_calls += 1
        if self.events:
            return self.events.pop(0)
        return EventResponse.model_validate({'events': []})

    async def analyze_image(self, image):
        raise RuntimeError('not used')


def _inst(name='Учр'):
    return ResearchResponse.model_validate({'institutions': [
        {'name': name, 'category': 'библиотека', 'locality': 'Королёв',
         'address': 'улица Мира 15', 'sources': ['https://example.org/1'],
         'uncertainty': ''}]})


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///' + (tmp_path / 'third.db').as_posix())
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(research_runner, 'SessionLocal', factory)
    monkeypatch.setattr('app.settings_service.effective', lambda: _settings())
    return engine, factory


def test_execute_job_respects_provider_budget_across_directions(tmp_path, monkeypatch, env):
    engine, factory = env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(max_provider_calls_per_job=1))
    provider = ScriptedProvider([_inst('А'), _inst('Б')])
    monkeypatch.setattr(research_runner, 'ResearchProvider',
                        lambda workdir: provider)

    async def fake_load(url):
        return {'url': url, 'title': None, 'text': 'x', 'checksum': 'c',
                'images': [], 'links': [], 'content_type': 'text/html',
                'page_count': None}
    monkeypatch.setattr(research_runner, 'load_document', fake_load)
    with factory.begin() as s:
        job = ResearchJob(provider='codex', model='t',
                          task='поиск библиотека Королёв',
                          requested_locality='Королёв', status='QUEUED',
                          kind='discovery',
                          result={'search_plan': [
                              {'id': 0, 'locality': 'Королёв', 'category': 'а',
                               'status': 'pending'},
                              {'id': 1, 'locality': 'Королёв', 'category': 'б',
                               'status': 'pending'}]})
        s.add(job); s.flush(); jid = job.id
    asyncio.run(execute_job(jid, Path('.')))
    with factory() as s:
        result = s.get(ResearchJob, jid).result or {}
        assert provider.calls == 1  # жёсткий лимит через фактический execute_job
        assert result.get('research_limit_reached') is True
        plan = result['search_plan']
        assert plan[1]['status'] == 'done'
        assert plan[1]['reason'] == 'budget_exhausted'
        assert result.get('discovery_volume_done') is False  # объём не выполнен


def test_nested_sources_share_document_budget(tmp_path, monkeypatch, env):
    engine, factory = env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(max_documents_per_job=2))
    seen = []

    async def fake_load(url):
        seen.append(url)
        return {'url': url, 'title': 'x', 'text': 'y', 'checksum': 'c',
                'images': [], 'links': [], 'content_type': 'text/html',
                'page_count': None}
    monkeypatch.setattr(research_runner, 'load_document', fake_load)
    monkeypatch.setattr(research_runner, 'matching_catalog_links',
                        lambda content, name: ['https://example.org/l1',
                                               'https://example.org/l2'])
    with factory.begin() as s:
        cand = InstitutionCandidate(name='Библиотека городская',
                                    category='библиотека', locality='Королёв',
                                    address='улица Мира 15')
        s.add(cand); s.flush()
        doc = SourceDocument(url='https://example.org/main',
                             canonical_url='https://example.org/main',
                             title=None, text='y', load_status='не загружен')
        s.add(doc); s.flush()
        s.add(CandidateDocument(candidate_id=cand.id, document_id=doc.id))
        job = ResearchJob(provider='codex', model='t', task='t',
                          requested_locality='Королёв', status='RUNNING',
                          kind='discovery')
        s.add(job); s.flush(); jid = job.id; cid = cand.id
    identified, problems = asyncio.run(_process_candidate(jid, cid))
    assert len(seen) == 2  # основной источник + один вложенный; лимит 2
    assert any('исчерпан' in p or 'лимит' in p.lower() for p in problems)


def test_event_calls_are_budget_controlled(tmp_path, monkeypatch, env):
    engine, factory = env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(max_event_calls_per_job=1))
    provider = ScriptedProvider()
    with factory.begin() as s:
        job = ResearchJob(provider='codex', model='t', task='t',
                          requested_locality='Королёв', status='RUNNING',
                          kind='discovery')
        s.add(job); s.flush(); jid = job.id
    entries = [{'institution_id': 1, 'name': 'А', 'locality': 'Королёв'},
               {'institution_id': 2, 'name': 'Б', 'locality': 'Королёв'}]
    failures = []
    asyncio.run(_research_events(provider, jid, jid, entries, set(), 5,
                                 {}, failures))
    assert provider.event_calls == 1  # лимит мероприятий соблюдён
    assert failures  # вторая запись помечена исчерпанием лимита


def test_concurrent_reserve_last_slot_only_one_wins(tmp_path, monkeypatch, env):
    engine, factory = env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(max_provider_calls_per_job=1))
    from app.research_budget import ensure_row
    with factory.begin() as s:
        ensure_row(s, 1)  # строка бюджета готова до конкурентных резервов
    results = []
    errors = []
    barrier = threading.Barrier(2)

    def worker():
        with factory.begin() as s:
            barrier.wait()
            try:
                reserve(s, 1, 'provider_call')
                results.append('ok')
            except BudgetExhausted:
                results.append('exhausted')
            except Exception as exc:  # noqa: BLE001
                errors.append(f'{type(exc).__name__}: {exc}')
    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert sorted(results) == ['exhausted', 'ok']
    with factory() as s:
        assert snapshot(s, 1)['provider_calls'] == 1


def test_counters_survive_restart(tmp_path, env):
    engine, factory = env
    with factory.begin() as s:
        reserve(s, 7, 'provider_call')
        reserve(s, 7, 'provider_call')
        reserve(s, 7, 'document_load')
    # «перезапуск»: новая фабрика сессий поверх того же хранилища
    factory2 = sessionmaker(bind=engine)
    with factory2() as s:
        snap = snapshot(s, 7)
    assert snap == {'provider_calls': 2, 'document_loads': 1,
                    'event_calls': 0, 'image_calls': 0}


def test_partial_composite_resolution():
    with AppSession.begin() as s:
        task = ManualReviewTask(
            document_id=1, candidate_id=1, reason='составной вопрос',
            question='Это то же учреждение и есть ли там пианино?',
            potential_value='инструмент', status='ожидает',
            questions=[{'subject': 'идентификация',
                        'text': 'это то же учреждение?',
                        'resolved': False, 'resolved_at': None},
                       {'subject': 'инструмент', 'text': 'есть ли пианино?',
                        'resolved': False, 'resolved_at': None}])
        s.add(task); s.flush(); tid = task.id
    from app.main import app
    client = TestClient(app)
    r1 = client.patch(f'/api/manual-review/{tid}/questions/0',
                      json={'decision': 'resolved', 'comment': 'подтверждено'})
    assert r1.status_code == 200 and r1.json()['status'] == 'ожидает'
    r2 = client.patch(f'/api/manual-review/{tid}/questions/1',
                      json={'decision': 'resolved'})
    assert r2.status_code == 200 and r2.json()['status'] == 'выполнено'
    with AppSession() as s:
        actions = s.scalars(select(ManualReviewAction).where(
            ManualReviewAction.task_id == tid)).all()
        assert len(actions) >= 2  # история решений сохранена


def _minimal_pdf(with_text: bool) -> bytes:
    """Минимальный корректный PDF (с xref) с текстовым слоем или без."""
    stream = (b'BT /F1 12 Tf 72 720 Td (Hello page one) Tj ET'
              if with_text else b'')
    contents = (b'<< /Length ' + str(len(stream)).encode() +
                b' >>\nstream\n' + stream + b'\nendstream')
    bodies = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] '
        b'/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>',
        contents,
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    out = bytearray(b'%PDF-1.4\n')
    offsets = []
    for index, body in enumerate(bodies, start=1):
        offsets.append(len(out))
        out += f'{index} 0 obj\n'.encode() + body + b'\nendobj\n'
    xref_pos = len(out)
    out += f'xref\n0 {len(bodies) + 1}\n'.encode()
    out += b'0000000000 65535 f \n'
    for offset in offsets:
        out += f'{offset:010d} 00000 n \n'.encode()
    out += (f'trailer\n<< /Size {len(bodies) + 1} /Root 1 0 R >>\n'
            f'startxref\n{xref_pos}\n%%EOF\n').encode()
    return bytes(out)


def test_pdf_routing_and_page_numbers(tmp_path, monkeypatch):
    from app import source_verification as sv
    text, pages = sv._extract_pdf_text(_minimal_pdf(with_text=True))
    assert '[стр. 1]' in text and 'Hello page one' in text and pages == 1
    text, pages = sv._extract_pdf_text(_minimal_pdf(with_text=False))
    assert text is None and pages == 1

    pdf_bytes = _minimal_pdf(with_text=True)

    class FakeResponse:
        def __init__(self, content_type, body):
            self.headers = {'content-type': content_type}
            self._body = body
            self.status_code = 404 if content_type == 'robots' else 200
            self.text = ''
            self.encoding = None

        def raise_for_status(self):
            return None

        async def aiter_bytes(self):
            yield self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def get(self, url):
            return FakeResponse('robots', b'')

        def stream(self, method, url):
            return FakeResponse('application/pdf', pdf_bytes)

    monkeypatch.setattr(sv.httpx, 'AsyncClient', FakeClient)
    result = asyncio.run(sv.load_document('https://example.org/doc.pdf'))
    assert result['content_type'] == 'application/pdf'
    assert result['page_count'] == 1
    assert '[стр. 1]' in result['text']
    # PDF без текстового слоя — ручная проверка, а не доказательство
    monkeypatch.setattr(sv, '_extract_pdf_text', lambda data: (None, 1))
    with pytest.raises(ValueError):
        asyncio.run(sv.load_document('https://example.org/doc.pdf'))


def test_confirmed_contacts_survive_and_display():
    from app.source_verification import identify_candidate
    with AppSession.begin() as s:
        cand = InstitutionCandidate(name='Библиотека городская № 1',
                                    category='библиотека', locality='Королёв',
                                    address='улица Мира 15')
        s.add(cand); s.flush()
        doc = SourceDocument(
            url='https://example.org/mb',
            canonical_url='https://example.org/mb',
            title='Библиотека городская № 1 — филиал',
            text='Библиотека городская № 1. Королёв. улица Мира 15. '
                 'Телефон филиала +7 495 111-22-33.', load_status='загружен')
        s.add(doc); s.flush()
        institution = identify_candidate(s, cand, doc, 'Королёв')
        s.flush(); iid = institution.id
        cc_id = s.scalar(select(ContactCandidate.id).where(
            ContactCandidate.institution_id == iid))
    from app.main import app
    client = TestClient(app)
    r = client.patch(f'/api/contacts/candidates/{cc_id}',
                     json={'decision': 'подтвердить', 'affiliation': 'филиал'})
    assert r.status_code == 200
    with AppSession.begin() as s:
        cand = s.scalar(select(InstitutionCandidate))
        doc = s.scalar(select(SourceDocument))
        identify_candidate(s, cand, doc, 'Королёв')  # повтор не теряет контакт
    with AppSession() as s:
        contacts = s.scalars(select(Contact).where(
            Contact.institution_id == iid)).all()
        assert len(contacts) == 1
        assert contacts[0].affiliation == 'филиал'
        assert contacts[0].confirmed_at is not None
    resp = client.get(f'/api/institutions/{iid}')
    assert resp.status_code == 200
    data = resp.json()
    assert data['contacts'][0]['affiliation'] == 'филиал'
    assert data['contact_candidates'] == []
    export = client.get('/api/export.xlsx')
    assert export.status_code == 200
    from io import BytesIO
    from openpyxl import load_workbook
    book = load_workbook(BytesIO(export.content))
    sheet = book.active
    values = [str(cell.value) for row in sheet.iter_rows() for cell in row
              if cell.value is not None]
    assert any('[филиал]' in value for value in values), values


def test_search_plan_created_by_api_and_budget_visible(tmp_path, monkeypatch, env):
    engine, factory = env
    monkeypatch.setattr('app.main.dispatch_due', lambda *a, **k: None)
    from app.main import app as main_app
    from app.main import search
    from app.schemas import SearchRequest
    with AppSession() as db:
        result = asyncio.run(search(
            SearchRequest(localities=['Королёв'],
                          categories=['библиотека', 'музей'],
                          query_limit=1), db))
        job = db.get(ResearchJob, result['job_ids'][0])
        plan = (job.result or {}).get('search_plan') or []
        assert len(plan) == 1  # жёсткий лимит направлений через фактический API
        assert (job.result or {}).get('plan_truncated') is True
        assert job.query_limit == 1
