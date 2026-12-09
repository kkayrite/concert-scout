import asyncio

from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import Session, sessionmaker
from app.database import Base
from app import backlog, models, research_models, research_runner
from app.codex_provider import EventResponse, ResearchResponse
from app.models import Institution
from app.research_models import (InstitutionCandidate, ResearchJob,
                                 SourceDocument)
from app.research_service import import_research

def test_import_remains_unverified_and_deduplicates(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path / 'service.db').as_posix())
    Base.metadata.create_all(engine)
    output = ResearchResponse.model_validate({'institutions':[{'name':'Библиотека','category':'библиотека','locality':'Королёв','address':'ул. Тестовая, 1','sources':['https://example.org/library'],'uncertainty':'тест'}]})
    with Session(engine) as session:
        for i in range(2):
            job = ResearchJob(provider='test',task='test',requested_locality='Королёв')
            session.add(job); session.flush()
            import_research(session,job,output); session.commit()
        assert session.scalar(select(func.count()).select_from(InstitutionCandidate)) == 1
        assert session.scalar(select(func.count()).select_from(models.Institution)) == 0
        assert session.scalar(select(func.count()).select_from(SourceDocument)) == 1
        assert session.scalar(select(InstitutionCandidate)).status == 'требует ручной проверки'

def _items(count):
    return [{'name': f'Библиотека {i}', 'category': 'библиотека', 'locality': 'Королёв',
             'address': f'ул. Тестовая, {i}',
             'sources': [f'https://example.org/library/{i}'],
             'uncertainty': 'тест'} for i in range(count)]


def test_import_caps_institutions_per_run(tmp_path):
    """MAX_RESEARCH_ITEMS is a processing batch, not a storage cap.

    Required scenario: 17 institutions discovered with a batch size of 10.
    All 17 are stored, the first 10 are returned for immediate processing,
    the remaining 7 are queued in the durable backlog, nothing is lost, and
    re-running the same answer stores no duplicates.
    """
    engine = create_engine('sqlite:///' + (tmp_path / 'cap.db').as_posix())
    Base.metadata.create_all(engine)
    output = ResearchResponse.model_validate({'institutions': _items(17)})
    with Session(engine) as session:
        job = ResearchJob(provider='test', task='test', requested_locality='Королёв')
        session.add(job); session.flush()
        immediate, deferred = import_research(session, job, output, batch_size=10)
        session.commit()

        # All 17 discovered institutions are stored — none dropped.
        assert session.scalar(
            select(func.count()).select_from(InstitutionCandidate)) == 17
        assert job.total_discovered == 17
        assert len(job.result['institutions']) == 17

        # The batch size only decides what is processed now.
        assert len(immediate) == 10
        assert len(deferred) == 7

        # The remaining seven are queued in the single durable backlog.
        assert backlog.pending_count(session, job.id, 'candidate') == 7
        queued = session.scalars(select(InstitutionCandidate).where(
            InstitutionCandidate.processing_status == 'в очереди')).all()
        assert len(queued) == 7
        assert job.result['deferred'] == 7

        # Re-running the identical answer stores no duplicate candidates and
        # loses nothing: dedup keeps the stored count at 17.
        job2 = ResearchJob(provider='test', task='test', requested_locality='Королёв')
        session.add(job2); session.flush()
        import_research(session, job2, output, batch_size=10)
        session.commit()
        assert session.scalar(
            select(func.count()).select_from(InstitutionCandidate)) == 17


class FakeEventProvider:
    """Controlled test adapter: a fixed events answer, no live CLI call."""

    last_provider = 'opencode'
    last_model = 'test/event-model'
    last_kind = 'events'
    last_raw = '{}'
    last_prompt_version = 'events-v2'
    last_schema_version = 'schema-test'
    last_validated = True
    last_validation_result = 'validated'
    last_validation_error = None

    def __init__(self, events):
        self.events = events
        self.calls = 0

    async def research_events(self, task):
        self.calls += 1
        return EventResponse.model_validate({'events': self.events})


def test_event_overflow_goes_to_backlog(tmp_path, monkeypatch):
    """Events obey the same batch rule: 17 found, slots 10 → 7 queued.

    The runner splits the answer into the events processed now and the
    overflow, which is stored in the single durable backlog (kind='event').
    Re-running the same answer does not duplicate the queue. Network work for
    the immediate events is stubbed out; the queueing under test is real.
    """
    engine = create_engine('sqlite:///' + (tmp_path / 'events.db').as_posix())
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(research_runner, 'SessionLocal', factory)

    async def _no_network(*args, **kwargs):
        return None
    monkeypatch.setattr(research_runner, '_process_event', _no_network)

    events = [{'url': f'https://example.org/event/{i}',
               'quotation': f'Концерт {i} состоялся в Королёве',
               'subject_anchor': f'якорь{i}'} for i in range(17)]
    provider = FakeEventProvider(events)

    with factory() as session:
        institution = Institution(name='Тестовая библиотека', category='библиотека',
                                  locality='Королёв')
        session.add(institution); session.flush()
        job = ResearchJob(provider='opencode', task='test',
                          requested_locality='Королёв', kind='discovery')
        session.add(job); session.flush()
        institution_id, job_id = institution.id, job.id
        session.commit()

    entries = [{'institution_id': institution_id, 'name': 'Тестовая библиотека',
                'locality': 'Королёв', 'candidate_id': None}]

    asyncio.run(research_runner._research_events(
        provider, job_id, job_id, entries, set(), 10, {}, []))
    with factory() as session:
        # 10 processed now, the remaining 7 are queued — nothing lost.
        assert backlog.pending_count(session, job_id, 'event') == 7
        assert provider.calls == 1

    # Re-running the identical answer under the same root must not duplicate
    # the queued overflow.
    asyncio.run(research_runner._research_events(
        provider, job_id, job_id, entries, set(), 10, {}, []))
    with factory() as session:
        assert backlog.pending_count(session, job_id, 'event') == 7
