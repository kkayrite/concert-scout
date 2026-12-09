from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import Session
from app.database import Base
from app import models, research_models
from app.research_models import InstitutionCandidate
from app.source_verification import save_document, identify_candidate, category_supported
from app.merge_service import merge_exact_duplicate
from app.research_models import InstitutionDuplicate

def test_identity_and_repeat_deduplicate(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path / 'identity.db').as_posix())
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        candidate = InstitutionCandidate(name='Центральная городская библиотека', category='библиотека', locality='Королёв', address='улица Мира 15')
        session.add(candidate); session.flush()
        doc=save_document(session,candidate,{'url':'https://example.org','title':'Центральная городская библиотека — контакты', 'text':'Центральная городская библиотека Королёв улица Мира 15', 'checksum':'a'*64, 'images':[]})
        assert identify_candidate(session,candidate,doc,'Мытищи') is None
        first=identify_candidate(session,candidate,doc,'Королёв')
        second=identify_candidate(session,candidate,doc,'Королёв')
        session.commit()
        assert first.id == second.id
        assert session.scalar(select(func.count()).select_from(models.Institution)) == 1
        assert session.scalar(select(func.count()).select_from(models.Source)) == 1

def test_category_must_match_source_title():
    assert category_supported('музей', 'Музей космонавтики')
    assert category_supported('реабилитационный центр', 'Реабилитационный центр Радуга')
    assert category_supported('пансионат для пожилых', 'Пансионат Вишня')
    assert not category_supported('музей', 'Библиотека Восток')
    assert not category_supported('военный госпиталь', 'Городская больница')

def test_duplicate_merge_preserves_rows_and_sources(tmp_path):
    engine=create_engine('sqlite:///'+(tmp_path/'merge.db').as_posix()); Base.metadata.create_all(engine)
    with Session(engine) as session:
        a=models.Institution(name='Городская библиотека',category='библиотека',locality='Королёв',address='141077, Московская область, г. Королёв, пр-т Королёва, 24')
        b=models.Institution(name='Городская библиотека',category='библиотека',locality='Королёв',address='г. Королёв, пр-т Королёва, 24')
        session.add_all([a,b]); session.flush(); session.add(models.Source(institution_id=b.id,url='https://example.org',source_type='официальный')); session.flush()
        merge_exact_duplicate(session,a.id,b.id); session.commit()
        assert session.scalar(select(func.count()).select_from(models.Institution))==2
        assert session.get(InstitutionDuplicate,b.id).canonical_id==a.id
        assert session.scalar(select(models.Source).where(models.Source.institution_id==a.id)).url=='https://example.org'
