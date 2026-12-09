from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import Session
from app.database import Base
from app import models, research_models
from app.research_models import InstitutionCandidate, SourceDocument, SourceAssessment, SourceAttempt, ManualReviewTask
from app.source_issues import record_failure

def test_robots_failure_preserves_source_and_deduplicates_task(tmp_path):
    engine=create_engine('sqlite:///'+(tmp_path/'issues.db').as_posix()); Base.metadata.create_all(engine)
    with Session(engine) as session:
        candidate=InstitutionCandidate(name='Тестовая библиотека'); session.add(candidate); session.flush()
        for _ in range(2):
            record_failure(session,candidate.id,None,'https://example.org/restricted',ValueError('robots.txt запрещает загрузку')); session.commit()
        doc=session.scalar(select(SourceDocument))
        assessment=session.get(SourceAssessment,doc.id)
        assert doc.url=='https://example.org/restricted'
        assert assessment.availability=='доступ ограничен' and assessment.credibility=='не установлено'
        assert assessment.attempt_count==2
        assert session.scalar(select(func.count()).select_from(SourceAttempt))==2
        assert session.scalar(select(func.count()).select_from(ManualReviewTask))==1
