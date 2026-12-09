"""Research Context Builder: scoped, bounded shared memory for agents."""
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.research_context import build_research_context, compose_prompt
from app.research_models import (InstitutionCandidate, ManualReviewTask,
                                 ResearchJob, SourceAssessment, SourceDocument)


def _seed(engine):
    with Session(engine) as s:
        korolev = InstitutionCandidate(
            name='Библиотека Королёва', category='библиотека', locality='Королёв',
            address='пр. Королёва, 24', website='https://gubmo.ru',
            status='подтверждён')
        moscow = InstitutionCandidate(
            name='Дом культуры Москвы', category='дом культуры', locality='Москва',
            address='ул. Тверская, 1', status='требует ручной проверки')
        s.add_all([korolev, moscow]); s.flush()
        doc = SourceDocument(url='https://dead.example/page',
                             canonical_url='https://dead.example/page',
                             load_status='не загружен')
        s.add(doc); s.flush()
        s.add(SourceAssessment(document_id=doc.id, loading='ошибка',
                               last_error='robots.txt запрещает загрузку'))
        s.add(ManualReviewTask(
            document_id=doc.id, candidate_id=korolev.id, reason='robots.txt',
            question='Проводился ли концерт в Библиотеке Королёва?',
            potential_value='Возможно подтверждение концертной деятельности',
            status='ожидает'))
        s.commit()
        job = ResearchJob(provider='codex', task='Найди площадки Королёва',
                          requested_locality='Королёв')
        s.add(job); s.commit()
        return job.id


def test_context_is_scoped_bounded_and_complete(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path / 'ctx.db').as_posix())
    Base.metadata.create_all(engine)
    job_id = _seed(engine)
    with Session(engine) as s:
        job = s.get(ResearchJob, job_id)
        ctx = build_research_context(s, job)

    text = ctx['text']
    # Relevant prior institution is surfaced.
    assert 'Библиотека Королёва' in text
    # A different locality is scoped out (we never dump the whole base).
    assert 'Дом культуры Москвы' not in text
    # Unavailable source and its reason are carried over (do not waste attempts).
    assert 'https://dead.example/page' in text
    assert 'robots.txt' in text
    # Open manual-review question is carried over.
    assert 'Проводился ли концерт' in text
    # Context states prior results are leads, not proof.
    assert 'не доказательство' in text
    # Bounded.
    assert len(text) <= 4000


def test_context_respects_max_chars(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path / 'ctx2.db').as_posix())
    Base.metadata.create_all(engine)
    job_id = _seed(engine)
    with Session(engine) as s:
        job = s.get(ResearchJob, job_id)
        ctx = build_research_context(s, job, max_chars=40)
    assert len(ctx['text']) <= 40


def test_compose_prompt_prepends_and_handles_empty():
    ctx = {'text': 'Ранее обнаруженные результаты…', 'data': {}}
    prompt = compose_prompt('Ищи библиотеки', ctx)
    assert prompt.startswith('Ранее обнаруженные')
    assert prompt.endswith('Задание: Ищи библиотеки')
    # Empty/None context leaves the task unchanged.
    assert compose_prompt('Ищи библиотеки', None) == 'Ищи библиотеки'
    assert compose_prompt('Ищи библиотеки', {'text': '', 'data': {}}) == 'Ищи библиотеки'
