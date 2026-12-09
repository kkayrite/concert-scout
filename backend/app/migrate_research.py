"""One-time migration: preserve legacy institutions, quarantine them, and back up SQLite."""
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from sqlalchemy import inspect, select
from . import models, research_models
from .database import Base, engine, SessionLocal
from .research_models import InstitutionCandidate, CandidateInstitution

def migrate():
    if engine.dialect.name != 'sqlite' or not engine.url.database or engine.url.database == ':memory:':
        raise RuntimeError('Migration requires a persistent SQLite database')
    database = Path(engine.url.database).resolve()
    if database.exists():
        backup = database.with_name(database.name + '.pre-research-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.bak')
        with sqlite3.connect(str(database)) as source, sqlite3.connect(str(backup)) as target:
            source.backup(target)
    Base.metadata.create_all(engine)
    with SessionLocal.begin() as session:
        for institution in session.scalars(select(models.Institution)).all():
            if session.scalar(select(CandidateInstitution.candidate_id).where(CandidateInstitution.institution_id == institution.id)): continue
            existing = session.scalar(select(InstitutionCandidate).where(InstitutionCandidate.legacy_id == institution.id))
            if existing: continue
            data = {col.name: getattr(institution, col.name) for col in institution.__table__.columns}
            session.add(InstitutionCandidate(name=institution.name, category=institution.category, address=institution.address,
                locality=institution.locality, website=institution.website, legacy_id=institution.id,
                legacy_payload=json.loads(json.dumps(data, default=str, ensure_ascii=False)), status='требует ручной проверки'))
    return str(backup) if database.exists() else None

if __name__ == '__main__': print(migrate())
