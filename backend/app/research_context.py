"""Research Context Builder — bounded shared memory for research agents.

Every research agent receives the relevant prior results of earlier research
regardless of which model or provider produced them, so work is not repeated
and confirmed knowledge is not lost when a provider changes. The context is
scoped to the job's locality and bounded in size: the whole knowledge base is
never placed into a prompt.

This is the "prepared structured data" option from the task. It does not depend
on a particular CLI's read capability and gives the agent no access to the
working database, secrets or user files — only a compact textual summary of
what is already known.

Prior results are leads, not proof: the context says so explicitly, and source
and claim verification stays mandatory downstream.
"""
from sqlalchemy import select

from .research_models import (InstitutionCandidate, ManualReviewTask,
                              SourceAssessment, SourceDocument)
from .research_service import normalized

# Bounds keep the prompt compact and relevant.
MAX_INSTITUTIONS = 12
MAX_SOURCES = 10
MAX_OPEN_QUESTIONS = 8
MAX_CHARS = 4000


def _unavailable_sources(session, limit: int) -> list[dict]:
    """Sources already known to be unreachable, with the reason and recency.

    Agents should not waste attempts on these, but they are not excluded
    forever: a later pass may retry them.
    """
    rows = session.execute(
        select(SourceDocument.url, SourceAssessment)
        .join(SourceAssessment, SourceAssessment.document_id == SourceDocument.id)
        .where(SourceAssessment.loading == 'ошибка')
        .order_by(SourceAssessment.last_attempt.desc())
        .limit(limit)
    ).all()
    result = []
    for url, assessment in rows:
        reason = assessment.last_error or assessment.error_code or 'недоступен'
        result.append({'url': url, 'reason': str(reason)[:300]})
    return result


def _relevant_institutions(session, locality_norm: str, limit: int) -> list[dict]:
    candidates = session.scalars(
        select(InstitutionCandidate).order_by(InstitutionCandidate.id)).all()
    items = []
    for c in candidates:
        if len(items) >= limit:
            break
        if locality_norm and locality_norm not in normalized(c.locality or ''):
            continue
        items.append({'name': c.name, 'category': c.category,
                      'locality': c.locality, 'address': c.address,
                      'website': c.website, 'status': c.status})
    return items


def _open_questions(session, limit: int) -> list[dict]:
    tasks = session.scalars(
        select(ManualReviewTask)
        .where(ManualReviewTask.status == 'ожидает')
        .order_by(ManualReviewTask.id)
        .limit(limit)).all()
    return [{'question': t.question, 'reason': t.reason} for t in tasks]


def build_research_context(session, job, *, max_chars: int = MAX_CHARS) -> dict:
    """Return ``{'text': str, 'data': dict}`` — bounded prior knowledge for job.

    ``data`` is the structured form (for programmatic use and the controlled
    read interface); ``text`` is the compact rendering injected into a prompt.
    """
    locality = job.requested_locality or ''
    locality_norm = normalized(locality)
    data = {
        'locality': locality,
        'institutions': _relevant_institutions(session, locality_norm, MAX_INSTITUTIONS),
        'unavailable_sources': _unavailable_sources(session, MAX_SOURCES),
        'open_questions': _open_questions(session, MAX_OPEN_QUESTIONS),
    }
    text = _render(data)
    if len(text) > max_chars:
        text = text[:max_chars]
    return {'text': text, 'data': data}


def _render(data: dict) -> str:
    lines = ['Ранее обнаруженные в этом населённом пункте результаты — это '
             'зацепки, а не доказательство: проверяй источники и утверждения '
             'заново, не дублируй уже изученное.']
    if data['institutions']:
        lines.append('Учреждения этого города (уже найдены ранее):')
        for inst in data['institutions']:
            parts = [inst.get('name') or 'без названия']
            for key in ('address', 'website'):
                if inst.get(key):
                    parts.append(inst[key])
            suffix = f" [статус: {inst['status']}]" if inst.get('status') else ''
            lines.append('- ' + '; '.join(str(p) for p in parts) + suffix)
    if data['unavailable_sources']:
        lines.append('Недоступные источники (не трать попытки зря, но не исключай '
                     'навсегда — проверь позже):')
        for s in data['unavailable_sources']:
            lines.append(f"- {s['url']}: {s['reason']}")
    if data['open_questions']:
        lines.append('Открытые вопросы прошлых ручных проверок:')
        for q in data['open_questions']:
            lines.append(f"- {q['question']}")
    return '\n'.join(lines)


def compose_prompt(task: str, context: dict | None) -> str:
    """Prepend the bounded context to the task, or return the task unchanged."""
    if not context or not context.get('text'):
        return task
    return context['text'] + '\n\nЗадание: ' + task
