# -*- coding: utf-8 -*-
"""Централизованный контроль исследовательского бюджета (ADR-021).

Единственный механизм ограничения исследовательских операций: все
контролируемые пути вызова (discovery, исследование мероприятий,
исследование инструментов, анализ изображений, загрузка документов и
вложенных источников, повторные вызовы провайдеров) проходят через
``reserve``/``release``. Проверка и резервирование атомарны (единый
UPDATE ... WHERE counter < limit), счётчики хранятся в БД
(``research_budget``) и переживают перезапуск процесса.

Семантика учёта:
- резерв создаётся в начале ограничиваемой операции;
- неуспешная сетевая/разборная операция удерживает резерв (издержки
  понесены: запрос/загрузка состоялся);
- ``AllProvidersUnavailable`` (вызов провайдеру не состоялся) освобождает
  резерв;
- прерывание процесса оставляет резерв (консервативно, счётчики в БД);
- отмена до начала операции резерва не создаёт;
- внутренние поисковые вызовы CLI-агентов централизованным механизмом НЕ
  контролируемы и обозначаются как негарантируемые (ADR-018).
"""
from sqlalchemy import update

from . import settings_service
from .research_models import ResearchBudget

# Операция -> счётчик в ResearchBudget и ключ лимита в настройках.
OPS = {
    'provider_call': ('provider_calls', 'max_provider_calls_per_job'),
    'document_load': ('document_loads', 'max_documents_per_job'),
    'event_call': ('event_calls', 'max_event_calls_per_job'),
    'image_call': ('image_calls', 'max_image_calls_per_job'),
}


class BudgetExhausted(Exception):
    """Жёсткий серверный лимит операции исчерпан."""

    def __init__(self, op: str, limit):
        super().__init__(f'Исследовательский лимит исчерпан: {op} (limit={limit})')
        self.op = op
        self.limit = limit


def manual_context(session, task: str, locality: str) -> int:
    """Persist a separate budget owner for a user-initiated external operation."""
    from .research_models import ResearchJob
    job = ResearchJob(provider='manual', task=task, requested_locality=locality,
                      status='COMPLETED', kind='manual')
    session.add(job)
    session.flush()
    return job.id


def ensure_row(session, root_job_id: int) -> ResearchBudget:
    if session.get_bind().dialect.name == 'sqlite':
        from sqlalchemy.dialects.sqlite import insert
        session.execute(insert(ResearchBudget).values(
            root_job_id=root_job_id, provider_calls=0, document_loads=0,
            event_calls=0, image_calls=0).on_conflict_do_nothing(
                index_elements=['root_job_id']))
        return session.query(ResearchBudget).filter_by(root_job_id=root_job_id).one()
    row = session.query(ResearchBudget).filter_by(root_job_id=root_job_id).one_or_none()
    if row is None:
        row = ResearchBudget(root_job_id=root_job_id)
        session.add(row)
        session.flush()
    return row


def reserve(session, root_job_id: int, op: str) -> None:
    """Атомарная проверка и резервирование операции; BudgetExhausted при лимите."""
    if op not in OPS:
        raise ValueError(f'Неизвестная операция бюджета: {op}')
    counter, limit_key = OPS[op]
    limit = int(settings_service.effective().get(limit_key) or 0)
    ensure_row(session, root_job_id)
    column = getattr(ResearchBudget, counter)
    stmt = update(ResearchBudget).where(
        ResearchBudget.root_job_id == root_job_id)
    if limit > 0:
        stmt = stmt.where(column < limit)
    result = session.execute(stmt.values({counter: column + 1}))
    if limit > 0 and result.rowcount == 0:
        raise BudgetExhausted(op, limit)


def release(session, root_job_id: int, op: str) -> None:
    """Освобождение резерва (операция не состоялась): счётчик не отрицателен."""
    if op not in OPS:
        raise ValueError(f'Неизвестная операция бюджета: {op}')
    counter, _ = OPS[op]
    column = getattr(ResearchBudget, counter)
    session.execute(
        update(ResearchBudget)
        .where(ResearchBudget.root_job_id == root_job_id, column > 0)
        .values({counter: column - 1}))


def snapshot(session, root_job_id: int) -> dict:
    row = session.query(ResearchBudget).filter_by(root_job_id=root_job_id).one_or_none()
    if row is None:
        return {'provider_calls': 0, 'document_loads': 0,
                'event_calls': 0, 'image_calls': 0}
    return {'provider_calls': row.provider_calls,
            'document_loads': row.document_loads,
            'event_calls': row.event_calls,
            'image_calls': row.image_calls}
