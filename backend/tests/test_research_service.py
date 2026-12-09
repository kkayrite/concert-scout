from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import Session
from app.database import Base
from app import models, research_models
from app.codex_provider import ResearchResponse
from app.research_models import InstitutionCandidate, ResearchJob, SourceDocument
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
