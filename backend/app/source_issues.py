"""Source availability and manual review are independent of truth of claims."""
from sqlalchemy import select
from .research_models import (SourceDocument, SourceAssessment, SourceAttempt,
                              ManualReviewTask, ManualReviewAction,
                              CandidateDocument, Evidence, InstitutionCandidate)
from .timeutil import utcnow

# States that may be closed automatically: not yet decided by a human.
OPEN_TASK_STATES = ('ожидает', 'отложено')

# Предмет проверки задачи (claim subject). Для задач без явного
# claim_subject предмет выводится из ВОПРОСА (поставленного вопроса),
# затем из причины; при отсутствии однозначного предмета задача НЕ
# закрывается автоматически. Совпадение учреждения/кандидата/документа не
# является основанием для закрытия: закрывает только доказательство,
# непосредственно отвечающее на поставленный вопрос.
IDENTITY_MARKERS = ('то же учреждение', 'то же самое', 'после переезда',
                    'отдельный филиал', 'идентификац', 'это то же')
INSTRUMENT_MARKERS = ('пианино', 'рояль', 'инструмент', 'фотографи',
                      'помещени', 'акустическ')
CONCERT_MARKERS = ('состоялся ли концерт', 'концертной деятельности',
                   'состояние концерта', 'публикац')
AVAILABILITY_MARKERS = ('откройте источник', 'robots', 'captcha', 'капча',
                        'доступ ограничен', 'connecterror', 'timeout',
                        'не загружен', 'загрузк', 'недоступ', 'http')
# Маркеры содержательного вопроса: составной вопрос ("откройте источник и
# проверьте, относится ли он к учреждению...") не является чисто
# available-задачей — загрузка источника не отвечает на его содержательную
# часть, такая задача остаётся открытой.
CONTENT_MARKERS = ('учреждени', 'содержит', 'подтвержд', 'относится ли')


SUBJECT_MARKERS = (
    ('идентификация', IDENTITY_MARKERS),
    ('инструмент', INSTRUMENT_MARKERS),
    ('состояние концерта', CONCERT_MARKERS),
    ('доступность источника', AVAILABILITY_MARKERS),
)


def _subjects(text: str) -> set[str]:
    found = set()
    for subject, markers in SUBJECT_MARKERS:
        if any(marker in text for marker in markers):
            found.add(subject)
    return found


def _effective_subject(task) -> str | None:
    """Subject of the task. The POSED QUESTION defines the subject; an
    explicit claim_subject is used only when the question carries no
    recognisable subject. Composite questions (two or more subjects, e.g.
    «Это то же учреждение и есть ли там пианино?») and ambiguous tasks
    return None: such tasks are NEVER closed automatically — confirmation
    of one claim must not resolve the other."""
    question_subjects = _subjects((task.question or '').lower())
    if question_subjects:
        if len(question_subjects) > 1:
            return None  # составной вопрос: автозакрытие запрещено
        return next(iter(question_subjects))
    reason_subjects = _subjects((task.reason or '').lower())
    if reason_subjects:
        if len(reason_subjects) > 1:
            return None
        return next(iter(reason_subjects))
    return task.claim_subject


def auto_close_tasks(session, *, candidate_id=None, canonical_url=None,
                     confirming_document_id=None, comment: str) -> int:
    """Close only the tasks whose own claim the new evidence confirms.

    Identity confirmation (``candidate_id``) closes tasks whose established
    subject is ``идентификация``. Source load (``canonical_url``) closes tasks
    whose established subject is ``доступность источника`` (the blocker was
    the unloadable source). Tasks about other claims (``инструмент``,
    ``состояние концерта``, ``контакты``), tasks with composite content
    questions and tasks without an unambiguously established subject stay
    open: a match of institution/candidate/document and a successful load are
    not confirmation of the claim posed in the question.

    Manual decisions are never overwritten — only tasks in open states are
    closed, and every closure is recorded as history (ManualReviewAction).
    Returns the number of closed tasks.
    """
    def _closable(task, subject: str) -> bool:
        questions = task.questions or []
        if questions:
            # Составная задача закрывается доказательством только когда
            # ВСЕ её обязательные вопросы относятся к этому предмету.
            return any(q.get('subject') == subject and not q.get('resolved')
                       and not (subject == 'доступность источника' and
                                any(marker in (q.get('text') or '').lower()
                                    for marker in CONTENT_MARKERS))
                       for q in questions)
        return _effective_subject(task) == subject

    found: dict[int, ManualReviewTask] = {}
    if candidate_id is not None:
        for task in session.scalars(
                select(ManualReviewTask).where(
                    ManualReviewTask.candidate_id == candidate_id,
                    ManualReviewTask.status.in_(OPEN_TASK_STATES))).all():
            if _closable(task, 'идентификация'):
                found[task.id] = (task, 'идентификация', confirming_document_id)
    if canonical_url is not None:
        for task in session.scalars(
                select(ManualReviewTask).where(
                    ManualReviewTask.status.in_(OPEN_TASK_STATES),
                    ManualReviewTask.document_id.in_(
                        select(SourceDocument.id).where(
                            SourceDocument.canonical_url == canonical_url)))
        ).all():
            if _closable(task, 'доступность источника'):
                found[task.id] = (task, 'доступность источника', task.document_id)
    if not found:
        return 0
    tasks = list(found.values())
    closed = 0
    for task, subject, document_id in tasks:
        task.comment = f'{task.comment}; {comment}' if task.comment else comment
        task.updated_at = utcnow()
        if task.questions:
            questions = [dict(q) for q in task.questions]
            evidence = None
            for question in questions:
                if (question.get('subject') == subject and not question.get('resolved')
                    and not (subject == 'доступность источника' and
                             any(marker in (question.get('text') or '').lower()
                                 for marker in CONTENT_MARKERS))):
                    question['resolved'] = True
                    question['resolved_at'] = utcnow().isoformat()
                    question['evidence_document_id'] = document_id
                    if document_id is not None and session.get(SourceDocument, document_id):
                        if evidence is None:
                            source = session.get(SourceDocument, document_id)
                            candidate = session.get(InstitutionCandidate, task.candidate_id) if task.candidate_id else None
                            quote = candidate.name if (candidate and candidate.name
                                and source.text and candidate.name in source.text) else None
                            evidence = Evidence(document_id=document_id,
                                kind='автоматическая проверка', extraction_method=subject,
                                quotation=quote, confidence=1.0, comment=comment)
                            session.add(evidence)
                            session.flush()
                        question['evidence_id'] = evidence.id
            task.questions = questions  # переприсваивание: мутация JSON не детектируется
            if all(q.get('resolved') for q in questions):
                task.status = 'выполнено'
        else:
            task.status = 'выполнено'
        session.add(ManualReviewAction(task_id=task.id, status=task.status,
                                       criterion='автоматическое закрытие' if task.status == 'выполнено' else 'автоматическая проверка',
                                       comment=f'{comment} ({subject}, документ {document_id})'))
        if task.status == 'выполнено':
            closed += 1
    session.flush()
    return closed

def record_success(session, doc, candidate_id, job_id, note: str | None = None):
    state=session.get(SourceAssessment,doc.id)
    if not state:
        state=SourceAssessment(document_id=doc.id,attempt_count=0); session.add(state)
    state.availability='доступен'; state.loading='загружен'; state.extraction='успешно'
    state.last_attempt=utcnow(); state.attempt_count=(state.attempt_count or 0)+1
    state.last_error=None; state.error_code=None
    # ``note`` — причина повторной загрузки (история версий и обоснований);
    # обычная первая загрузка остаётся без примечания.
    session.add(SourceAttempt(document_id=doc.id,candidate_id=candidate_id,job_id=job_id,status='успешно',message=note))
    session.flush()

def record_failure(session, candidate_id, job_id, url, exc, phase='загрузка'):
    stmt=select(SourceDocument).where(SourceDocument.url==url)
    if phase=='анализ': stmt=stmt.where(SourceDocument.load_status=='загружен').order_by(SourceDocument.id.desc())
    else: stmt=stmt.order_by(SourceDocument.id)
    doc=session.scalar(stmt)
    if not doc:
        doc=SourceDocument(url=url,canonical_url=url,load_status='не загружен')
        session.add(doc); session.flush()
    if candidate_id is not None and not session.get(CandidateDocument,(candidate_id,doc.id)):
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
    if candidate_id is not None and not task:
        q_text=('Откройте публикацию и проверьте, состоялся ли концерт именно в этом учреждении.' if phase=='анализ' else 'Откройте источник и проверьте, относится ли он к учреждению и содержит ли полезные подтверждённые сведения.')
        subject=('состояние концерта' if phase=='анализ' else 'доступность источника')
        session.add(ManualReviewTask(document_id=doc.id,candidate_id=candidate_id,reason=message,
            question=q_text,
            potential_value=('Возможно подтверждение концертной деятельности' if phase=='анализ' else 'Не установлена; проверить связь с учреждением'),priority=('высокий' if phase=='анализ' else 'обычный'),
            claim_subject=subject,
            questions=[{'subject': subject, 'text': q_text,
                        'resolved': False, 'resolved_at': None}]))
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
