"""Automatic closure of stale manual-review tasks on alternative confirmation.

ТЗ §7: задачи, утратившие актуальность, закрываются автоматически при
достаточном альтернативном подтверждении; ручные решения не переписываются,
история закрытий сохраняется.
"""
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.research_models import (InstitutionCandidate, ManualReviewAction,
                                 ManualReviewTask, SourceAssessment,
                                 SourceDocument)
from app.source_issues import auto_close_tasks
from app.source_verification import identify_candidate, save_document


def _engine(tmp_path, name):
    engine = create_engine('sqlite:///' + (tmp_path / name).as_posix())
    Base.metadata.create_all(engine)
    return engine


def _seed_task(engine, status='ожидает', comment=None):
    with Session(engine) as s:
        cand = InstitutionCandidate(name='Библиотека Тест', category='библиотека',
                                    locality='Королёв', status='ожидает обработки')
        s.add(cand); s.flush()
        dead = SourceDocument(url='https://example.org/page',
                              canonical_url='https://example.org/page',
                              load_status='не загружен')
        s.add(dead); s.flush()
        s.add(SourceAssessment(document_id=dead.id, loading='ошибка',
                               last_error='robots.txt запрещает загрузку'))
        task = ManualReviewTask(document_id=dead.id, candidate_id=cand.id,
                                reason='robots.txt', question='Откройте источник и проверьте',
                                potential_value='Возможно подтверждение', status=status,
                                comment=comment)
        s.add(task); s.commit()
        return cand.id, dead.id, task.id


def test_source_becomes_available_closes_task(tmp_path):
    engine = _engine(tmp_path, 'ac1.db')
    cand_id, dead_id, task_id = _seed_task(engine)
    with Session(engine) as s:
        cand = s.get(InstitutionCandidate, cand_id)
        content = {'url': 'https://example.org/page', 'title': 'Библиотека Тест',
                   'text': 'Текст страницы', 'checksum': 'aaa', 'images': [], 'links': []}
        doc = save_document(s, cand, content)
        s.commit()
        assert doc.load_status == 'загружен'
        task = s.get(ManualReviewTask, task_id)
        assert task.status == 'выполнено'
        assert 'автоматически' in task.comment
        actions = s.scalars(select(ManualReviewAction).where(
            ManualReviewAction.task_id == task_id)).all()
        assert len(actions) == 1
        assert actions[0].criterion == 'автоматическое закрытие'


def test_identified_institution_closes_candidate_tasks(tmp_path):
    engine = _engine(tmp_path, 'ac2.db')
    name = 'Московская губернская универсальная библиотека'
    with Session(engine) as s:
        cand = InstitutionCandidate(name=name, category='библиотека',
                                    locality='Королёв',
                                    address='проспект Королёва, 24',
                                    status='ожидает обработки')
        s.add(cand); s.flush()
        doc = SourceDocument(url='https://example.org/contacts',
                             canonical_url='https://example.org/contacts',
                             title=name,
                             text=f'{name}. Королёв. проспект Королёва, 24. Библиотека.',
                             load_status='загружен', checksum='bbb')
        s.add(doc); s.flush()
        task = ManualReviewTask(document_id=doc.id, candidate_id=cand.id,
                                reason='проверка', question='Это то же учреждение?',
                                potential_value='Идентификация')
        s.add(task); s.commit()
        task_id = task.id
        institution = identify_candidate(s, cand, doc, 'Королёв')
        s.commit()
        assert institution is not None
        s.refresh(cand); s.refresh(task)
        assert cand.status == 'подтверждён'
        assert task.status == 'выполнено'


def test_manual_decisions_are_not_overwritten(tmp_path):
    engine = _engine(tmp_path, 'ac3.db')
    cand_id, dead_id, decided_id = _seed_task(
        engine, status='выполнено',
        comment='Ручное решение: источник окончательно недоступен')
    with Session(engine) as s:
        deferred = ManualReviewTask(document_id=dead_id, candidate_id=cand_id,
                                    reason='robots.txt', question='Проверить позже',
                                    potential_value='Возможно', status='отложено')
        s.add(deferred); s.commit()
        deferred_id = deferred.id
    with Session(engine) as s:
        closed = auto_close_tasks(s, canonical_url='https://example.org/page',
                                  comment='тест автЗакрытия')
        s.commit()
        assert closed == 1, 'закрывается только открытая задача'
        decided = s.get(ManualReviewTask, decided_id)
        assert decided.status == 'выполнено'
        assert decided.comment.startswith('Ручное решение')
        deferred_task = s.get(ManualReviewTask, deferred_id)
        assert deferred_task.status == 'выполнено'
