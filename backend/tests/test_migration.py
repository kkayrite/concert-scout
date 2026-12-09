import os, subprocess, sys
from pathlib import Path
from sqlalchemy import create_engine, text

def test_migration_quarantines_legacy_and_is_idempotent(tmp_path):
    path = tmp_path / 'test.db'
    env = dict(os.environ, DATABASE_URL='sqlite:///' + path.as_posix())
    create = "from app.database import Base,engine,SessionLocal; from app.models import Institution; Base.metadata.create_all(engine); s=SessionLocal(); s.add(Institution(name='Тест',category='Библиотека')); s.commit()"
    subprocess.run([sys.executable, '-c', create], env=env, check=True)
    subprocess.run([sys.executable, '-m', 'app.migrate_research'], env=env, check=True)
    subprocess.run([sys.executable, '-m', 'app.migrate_research'], env=env, check=True)
    with create_engine(env['DATABASE_URL']).connect() as con:
        assert con.scalar(text('select count(*) from institutions')) == 1
        assert con.scalar(text('select count(*) from institution_candidates')) == 1
    assert list(tmp_path.glob('*.bak'))

def test_migration_does_not_quarantine_verified_institution(tmp_path):
    path=tmp_path/'verified.db'; env=dict(os.environ,DATABASE_URL='sqlite:///'+path.as_posix())
    create="from app.database import Base,engine,SessionLocal; from app.models import Institution; from app.research_models import InstitutionCandidate,CandidateInstitution; Base.metadata.create_all(engine); s=SessionLocal(); i=Institution(name='Проверенная библиотека',category='библиотека'); s.add(i); s.flush(); c=InstitutionCandidate(name=i.name,status='подтверждён'); s.add(c); s.flush(); s.add(CandidateInstitution(candidate_id=c.id,institution_id=i.id)); s.commit()"
    subprocess.run([sys.executable,'-c',create],env=env,check=True)
    subprocess.run([sys.executable,'-m','app.migrate_research'],env=env,check=True)
    with create_engine(env['DATABASE_URL']).connect() as con:
        assert con.scalar(text('select count(*) from institution_candidates where legacy_id is not null'))==0
