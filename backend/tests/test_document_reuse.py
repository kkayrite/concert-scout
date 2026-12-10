# -*- coding: utf-8 -*-
"""Переиспользование сохранённых документов и сетевой гейт (P0, диагностика
живой приёмки: 11 из 40 загрузок были необоснованными повторными
обращениями — девять повторов одного каталога для разных кандидатов).

Проверяется без сети: ``load_document`` подменяется подсчётчиком.
"""
import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import research_runner, settings_service
from app.database import Base
from app.models import Institution
from app.research_models import (CandidateDocument, InstitutionCandidate,
                                 ResearchJob, SourceAttempt, SourceDocument)
from app.research_budget import snapshot
from app.timeutil import utcnow


def _settings(**overrides):
    base = dict(settings_service.DEFAULTS)
    base.update(overrides)
    return base


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///' + (tmp_path / 'reuse.db').as_posix())
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(research_runner, 'SessionLocal', factory)
    monkeypatch.setattr('app.settings_service.effective', lambda: _settings())
    return engine, factory


def _content(url, checksum='c', text='x', links=None):
    return {'url': url, 'title': None, 'text': text, 'checksum': checksum,
            'images': [], 'links': links or [], 'content_type': 'text/html',
            'page_count': None}


def _job_candidate_doc(factory, *, urls, load_status='не загружен',
                       checksum=None, fetched_at=None, name='Библиотека'):
    """Задание, кандидат и связанные документы (одна запись на каждый URL)."""
    with factory.begin() as s:
        job = ResearchJob(provider='codex', model='t', task='t',
                          requested_locality='Королёв', status='RUNNING',
                          kind='discovery')
        cand = InstitutionCandidate(name=name, category='библиотека',
                                    locality='Королёв')
        s.add_all([job, cand])
        s.flush()
        for url in urls:
            doc = SourceDocument(url=url, canonical_url=url,
                                 load_status=load_status,
                                 checksum=checksum, text='x' if checksum else None,
                                 fetched_at=fetched_at)
            s.add(doc)
            s.flush()
            s.add(CandidateDocument(candidate_id=cand.id, document_id=doc.id))
        s.flush()
        return job.id, cand.id


def _patch_load(monkeypatch, seen, checksum_fn=None, text='x'):
    async def fake_load(url):
        seen.append(url)
        return _content(url, checksum=(checksum_fn(url) if checksum_fn else 'c'),
                        text=text)
    monkeypatch.setattr(research_runner, 'load_document', fake_load)
    async def no_wait(_):
        return None
    monkeypatch.setattr('app.research_runner.asyncio.sleep', no_wait)


CATALOG = 'https://example.org/library/'


def test_one_catalog_nine_candidates_single_download(env, monkeypatch):
    """§16.1: один каталог на девять учреждений — одна сетевая загрузка
    и девять корректных связей; переиспользование не расходует бюджет."""
    engine, factory = env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(max_documents_per_job=40))
    seen = []
    _patch_load(monkeypatch, seen)
    with factory.begin() as s:
        job = ResearchJob(provider='codex', model='t', task='t',
                          requested_locality='Королёв', status='RUNNING',
                          kind='discovery')
        s.add(job)
        s.flush()
        jid = job.id
        cids = []
        for n in range(1, 10):
            cand = InstitutionCandidate(name=f'Библиотека №{n}',
                                        category='библиотека', locality='Королёв')
            s.add(cand)
            s.flush()
            doc = s.scalar(select(SourceDocument).where(
                SourceDocument.canonical_url == CATALOG))
            if doc is None:
                doc = SourceDocument(url=CATALOG, canonical_url=CATALOG,
                                     load_status='не загружен')
                s.add(doc)
                s.flush()
            s.add(CandidateDocument(candidate_id=cand.id, document_id=doc.id))
            cids.append(cand.id)
    for cid in cids:
        asyncio.run(research_runner._process_candidate(jid, cid))
    assert seen == [CATALOG]  # одна сетевая загрузка на весь каталог
    with factory() as s:
        links = s.scalar(select(func.count()).select_from(CandidateDocument))
        assert links == 9  # девять корректных связей
        assert snapshot(s, jid)['document_loads'] == 1  # бюджет не потрачен зря
        statuses = [a.status for a in s.scalars(select(SourceAttempt)).all()]
        assert statuses.count('успешно') == 1
        assert statuses.count('переиспользован') == 8


def test_stale_document_reloaded_with_version_history(env, monkeypatch):
    """§16.3: устаревший документ перезагружается, прежняя версия сохраняется."""
    engine, factory = env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(document_max_age_hours=168))
    seen = []
    _patch_load(monkeypatch, seen, checksum_fn=lambda url: 'new-checksum')
    stale = utcnow() - timedelta(hours=200)
    jid, cid = _job_candidate_doc(
        factory, urls=[CATALOG], load_status='загружен', checksum='old-checksum',
        fetched_at=stale)
    identified, failures = asyncio.run(research_runner._process_candidate(jid, cid))
    assert failures == []
    assert seen == [CATALOG]
    with factory() as s:
        versions = s.scalars(select(SourceDocument).where(
            SourceDocument.canonical_url == CATALOG)).all()
        assert {d.checksum for d in versions} == {'old-checksum', 'new-checksum'}
        notes = [a.message for a in s.scalars(select(SourceAttempt)).all()]
        assert any(n and 'срок актуальности' in n for n in notes)


def test_same_checksum_reload_refreshes_freshness(env, monkeypatch):
    """Повторное подтверждение того же содержимого обновляет срок
    актуальности, а не плодит дубли строк."""
    engine, factory = env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(document_max_age_hours=168))
    seen = []
    _patch_load(monkeypatch, seen, checksum_fn=lambda url: 'same')
    stale = utcnow() - timedelta(hours=200)
    jid, cid = _job_candidate_doc(
        factory, urls=[CATALOG], load_status='загружен', checksum='same',
        fetched_at=stale)
    asyncio.run(research_runner._process_candidate(jid, cid))
    assert seen == [CATALOG]
    with factory() as s:
        docs = s.scalars(select(SourceDocument).where(
            SourceDocument.canonical_url == CATALOG)).all()
        assert len(docs) == 1
        assert docs[0].fetched_at > stale.replace(tzinfo=None)


def test_previous_failure_allows_reload_with_reason(env, monkeypatch):
    """Предыдущая неуспешная загрузка — законное основание повторить."""
    engine, factory = env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(document_max_age_hours=168))
    seen = []
    _patch_load(monkeypatch, seen, checksum_fn=lambda url: 'ok')
    jid, cid = _job_candidate_doc(factory, urls=[CATALOG],
                                  load_status='не загружен')
    asyncio.run(research_runner._process_candidate(jid, cid))
    assert seen == [CATALOG]
    with factory() as s:
        notes = [a.message for a in s.scalars(select(SourceAttempt)).all()]
        assert any(n and 'предыдущая загрузка неуспешна' in n for n in notes)


def test_concurrent_candidates_do_not_duplicate_download(env, monkeypatch):
    """§16.4: конкурентные обращения к одному URL не вызывают повторных
    загрузок — вторая задача ждёт гейт и переиспользует результат."""
    engine, factory = env

    async def slow_load(url):
        seen.append(url)
        await asyncio.sleep(0.05)
        return _content(url, checksum='c')
    seen = []
    monkeypatch.setattr(research_runner, 'load_document', slow_load)

    async def scenario():
        ids = []
        with factory.begin() as s:
            job = ResearchJob(provider='codex', model='t', task='t',
                              requested_locality='Королёв', status='RUNNING',
                              kind='discovery')
            s.add(job)
            s.flush()
            doc = SourceDocument(url=CATALOG, canonical_url=CATALOG,
                                 load_status='не загружен')
            s.add(doc)
            s.flush()
            for n in ('A', 'B'):
                cand = InstitutionCandidate(name='Библиотека ' + n,
                                            category='библиотека',
                                            locality='Королёв')
                s.add(cand)
                s.flush()
                s.add(CandidateDocument(candidate_id=cand.id, document_id=doc.id))
                ids.append((job.id, cand.id))
        await asyncio.gather(*[research_runner._process_candidate(jid, cid)
                               for jid, cid in ids])
    asyncio.run(scenario())
    assert seen == [CATALOG]
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(CandidateDocument)) == 2


def test_event_reuses_saved_document_without_network(env, monkeypatch):
    """§16.2: исследование мероприятий использует сохранённый актуальный
    документ; повторной загрузки нет."""
    engine, factory = env
    quote = 'В Губернской библиотеке в Королёве представили концерт учащихся музыкальной школы.'

    async def forbidden_load(url):
        raise AssertionError('сеть не должна вызываться при переиспользовании')
    monkeypatch.setattr(research_runner, 'load_document', forbidden_load)

    with factory.begin() as s:
        job = ResearchJob(provider='codex', model='t', task='t',
                          requested_locality='Королёв', status='RUNNING',
                          kind='backlog', parent_job_id=None)
        inst = Institution(name='Губернская библиотека', category='библиотека',
                           locality='Королёв')
        doc = SourceDocument(url=CATALOG, canonical_url=CATALOG,
                             load_status='загружен', checksum='ev',
                             text=quote + ' В программе рояль.',
                             fetched_at=utcnow())
        s.add_all([job, inst, doc])
        s.flush()
        jid, iid, did = job.id, inst.id, doc.id
    asyncio.run(research_runner._process_event(
        jid, {'quotation': quote, 'subject_anchor': 'Губернск', 'url': CATALOG},
        iid, None, None))
    with factory() as s:
        from app.research_models import Evidence
        assert s.scalar(select(func.count()).select_from(Evidence)) == 1
        attempt = s.scalar(select(SourceAttempt).where(
            SourceAttempt.document_id == did))
        assert attempt.status == 'переиспользован'


def test_budget_not_exceeded_under_concurrent_loads(env, monkeypatch):
    """§16.10: общий бюджет не превышается при конкурентном выполнении."""
    engine, factory = env
    monkeypatch.setattr('app.settings_service.effective',
                        lambda: _settings(max_documents_per_job=2))
    seen = []

    async def counted_load(url):
        seen.append(url)
        return _content(url, checksum='c-' + url)
    monkeypatch.setattr(research_runner, 'load_document', counted_load)
    async def no_wait(_):
        return None
    monkeypatch.setattr('app.research_runner.asyncio.sleep', no_wait)

    async def scenario():
        pairs = []
        with factory.begin() as s:
            job = ResearchJob(provider='codex', model='t', task='t',
                              requested_locality='Королёв', status='RUNNING',
                              kind='discovery')
            s.add(job)
            s.flush()
            for n, letters in enumerate(('AB', 'CD')):
                cand = InstitutionCandidate(name='Библиотека ' + letters,
                                            category='библиотека',
                                            locality='Королёв')
                s.add(cand)
                s.flush()
                for ch in letters:
                    url = f'https://example.org/{ch}'
                    doc = SourceDocument(url=url, canonical_url=url,
                                         load_status='не загружен')
                    s.add(doc)
                    s.flush()
                    s.add(CandidateDocument(candidate_id=cand.id,
                                            document_id=doc.id))
                pairs.append((job.id, cand.id))
        await asyncio.gather(*[research_runner._process_candidate(jid, cid)
                               for jid, cid in pairs])
        return pairs[0][0]
    root_id = asyncio.run(scenario())
    assert len(seen) <= 2
    with factory() as s:
        assert snapshot(s, root_id)['document_loads'] <= 2
