"""Source availability and manual review are independent of truth of claims."""
from sqlalchemy import and_, or_, select
from .research_models import (SourceDocument, SourceAssessment, SourceAttempt,
                              ManualReviewTask, ManualReviewAction,
                              CandidateDocument)
from .timeutil import utcnow

# States that may be closed automatically: not yet decided by a human.
OPEN_TASK_STATES = ('ожидает', 'отложено')

# Markers that a subject-less task is about source availability (its blocker
# was the unloadable source). Loading the source resolves such a blocker; it
# is NOT confirmation of any content claim.
AVAILABILITY_MARKERS = ('robots', 'captcha', 'капча', 'доступ ограничен',
                        'connecterror', 'timeout', 'не загружен', 'загрузк',
                        'недоступ', 'http')


def _closable_by_load(task) -> bool:
    if task.claim_subject == 'доступность источника':
        return True
    if task.claim_subject is not None:
        return False
    text = f'{task.reason or ""} {task.question or ""}'.lower()
    return any(marker in text for marker in AVAILABILITY_MARKERS)


def auto_close_tasks(session, *, candidate_id=None, canonical_url=None,
                     confirming_document_id=None, comment: str) -> int:
    """Close only the tasks whose own claim the new evidence confirms.

    Identity confirmation (``candidate_id`` + ``confirming_document_id``)
    closes identification tasks (``claim_subject='идентификация'``) and
    subject-less tasks bound to the confirming document. Tasks about other
    claims (``инструмент``, ``состояние концерта``, ``контакты``, ...) stay
    open: confirming one claim never closes the verification of another.

    Source load (``canonical_url``) closes availability tasks
    (``claim_subject='доступность источника'``) and subject-less tasks whose
    reason/question is about the unloadable source. A successful load is not
    confirmation of the content claim of a task.

    Manual decisions are never overwritten — only tasks in open states are
    closed, and every closure is recorded as history (ManualReviewAction).
    Returns the number of closed tasks.
    """
    found: dict[int, ManualReviewTask] = {}
    if candidate_id is not None:
        conditions = [ManualReviewTask.candidate_id == candidate_id,
                      ManualReviewTask.status.in_(OPEN_TASK_STATES)]
        if confirming_document_id is not None:
            conditions.append(or_(
                ManualReviewTask.claim_subject == 'идентификация',
                and_(ManualReviewTask.claim_subject.is_(None),
                     ManualReviewTask.document_id == confirming_document_id)))
        else:
            conditions.append(ManualReviewTask.claim_subject == 'идентификация')
        for task in session.scalars(
                select(ManualReviewTask).where(*conditions)).all():
            found[task.id] = task
    if canonical_url is not None:
        for task in session.scalars(
                select(ManualReviewTask).where(
                    ManualReviewTask.status.in_(OPEN_TASK_STATES),
                    ManualReviewTask.document_id.in_(
                        select(SourceDocument.id).where(
                            SourceDocument.canonical_url == canonical_url)))
        ).all():
            if _closable_by_load(task):
                found[task.id] = task
    if not found:
        return 0
    tasks = list(found.values())
    closed = 0
    for task in tasks:
        task.status = 'выполнено'
        task.comment = f'{task.comment}; {comment}' if task.comment else comment
        task.updated_at = utcnow()
        session.add(ManualReviewAction(task_id=task.id, status='выполнено',
                                       criterion='автоматическое закрытие',
                                       comment=comment))
        closed += 1
    if closed:
        session.flush()
    return closed

def record_success(session, doc, candidate_id, job_id):
    state=session.get(SourceAssessment,doc.id)
    if not state:
        state=SourceAssessment(document_id=doc.id,attempt_count=0); session.add(state)
    state.availability='доступен'; state.loading='загружен'; state.extraction='успешно'
    state.last_attempt=utcnow(); state.attempt_count=(state.attempt_count or 0)+1
    state.last_error=None; state.error_code=None
    session.add(SourceAttempt(document_id=doc.id,candidate_id=candidate_id,job_id=job_id,status='успешно'))
    session.flush()

def record_failure(session, candidate_id, job_id, url, exc, phase='загрузка'):
    stmt=select(SourceDocument).where(SourceDocument.url==url)
    if phase=='анализ': stmt=stmt.where(SourceDocument.load_status=='загружен').order_by(SourceDocument.id.desc())
    else: stmt=stmt.order_by(SourceDocument.id)
    doc=session.scalar(stmt)
    if not doc:
        doc=SourceDocument(url=url,canonical_url=url,load_status='не загружен')
        session.add(doc); session.flush()
    if not session.get(CandidateDocument,(candidate_id,doc.id)):
        session.add(CandidateDocument(candidate_id=candidate_id,document_id=doc.id)); session.flush()
    state=session.get(SourceAssessment,doc.id)
    if not state:
        state=SourceAssessment(document_id=doc.id,attempt_count=0); session.add(state)
    message=str(exc)[:1000]; response=getattr(exc,'response',None)
    code=f'HTTP {response.status_code}' if response is not None else type(exc).__name__
    limited=any(word in message.lower() for word in ('robots.txt','captcha','капча','авторизац')) or (response is not None and response.status_code in (401,403,429))
    state.availability=('доступ ограничен' if limited else 'не установлено') if phase=='загрузка' else 'доступен'
    state.loading='ошибка' if phase=='загрузка' else 'загружен'
    state.extraction='ошибка' if phase=='извлечение' else ('успешно' if phase=='анализ' else 'не установлено')
    state.analysis='ошибка' if phase=='анализ' else 'не выполнялся'
    state.manual_review='ожидает'; state.last_attempt=utcnow(); state.attempt_count=(state.attempt_count or 0)+1
    state.last_error=message; state.error_code=code
    session.add(SourceAttempt(document_id=doc.id,candidate_id=candidate_id,job_id=job_id,status='ошибка',error_code=code,message=message))
    task=session.scalar(select(ManualReviewTask).where(ManualReviewTask.document_id==doc.id,ManualReviewTask.candidate_id==candidate_id,ManualReviewTask.status.in_(['ожидает','отложено'])))
    if not task:
        session.add(ManualReviewTask(document_id=doc.id,candidate_id=candidate_id,reason=message,
            question=('Откройте публикацию и проверьте, состоялся ли концерт именно в этом учреждении.' if phase=='анализ' else 'Откройте источник и проверьте, относится ли он к учреждению и содержит ли полезные подтверждённые сведения.'),
            potential_value=('Возможно подтверждение концертной деятельности' if phase=='анализ' else 'Не установлена; проверить связь с учреждением'),priority=('высокий' if phase=='анализ' else 'обычный'),
            claim_subject=('состояние концерта' if phase=='анализ' else 'доступность источника')))
    session.flush()

def backfill_failures(session):
    from .research_models import ResearchJob, CandidateJobLink
    count=0
    for job in session.scalars(select(ResearchJob).where(ResearchJob.error.is_not(None))):
        candidate_ids=list(session.scalars(select(CandidateJobLink.candidate_id).where(CandidateJobLink.job_id==job.id)))
        for line in (job.error or '').splitlines():
            url, sep, message=line.partition(': ')
            if not sep or not url.startswith(('http://','https://')): continue
            docs=list(session.scalars(select(SourceDocument).where(SourceDocument.url==url)))
            for doc in docs:
                for candidate_id in candidate_ids:
                    if not session.get(CandidateDocument,(candidate_id,doc.id)): continue
                    exists=session.scalar(select(SourceAttempt.id).where(SourceAttempt.document_id==doc.id, SourceAttempt.candidate_id==candidate_id, SourceAttempt.job_id==job.id))
                    if exists: continue
                    record_failure(session,candidate_id,job.id,url,ValueError(message)); count+=1
    return count
