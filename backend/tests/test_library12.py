import pytest
from sqlalchemy import create_engine,select
from sqlalchemy.orm import Session
from app.database import Base
from app.models import Institution
from app.research_models import InstitutionCandidate,SourceDocument,Claim,Evidence
from app.source_verification import identify_candidate
from app.claims_service import add_music_event_evidence

def test_catalogue_identity_requires_same_branch_and_parent(tmp_path):
    engine=create_engine('sqlite:///'+(tmp_path/'db.sqlite').as_posix()); Base.metadata.create_all(engine)
    with Session(engine) as db:
        cand=InstitutionCandidate(name='Библиотека №12',category='Библиотека',locality='Королёв',address='Королёв, ул. Кирова, д. 5')
        doc=SourceDocument(url='https://example.org',canonical_url='https://example.org',title='МБУК ЦБС',
            text='Библиотека–филиал № 12 МБУК ЦБС Адрес учреждения: Королёв, ул. Кирова, д. 5 Телефон 8 (495) 111-22-33 Библиотека–филиал № 13 МБУК ЦБС Адрес учреждения: Королёв, ул. Мира, д. 2 Телефон 8 (495) 999-88-77',load_status='загружен')
        db.add_all([cand,doc]);db.flush()
        inst=identify_candidate(db,cand,doc,'Королёв')
        assert inst and identify_candidate(db,cand,doc,'Королёв').id==inst.id
        assert db.query(Institution).count()==1
        from app.models import Contact
        from app.research_models import ContactCandidate
        assert db.query(Contact).filter_by(institution_id=inst.id).count()==0
        phones=[c.phone for c in db.query(ContactCandidate).filter_by(institution_id=inst.id).all()]
        assert '8 (495) 111-22-33' in phones and '8 (495) 999-88-77' not in phones
        wrong=InstitutionCandidate(name='Библиотека №13',category='Библиотека',locality='Королёв',address='Королёв, ул. Кирова, д. 5')
        db.add(wrong);db.flush(); assert identify_candidate(db,wrong,doc,'Королёв') is None

def test_music_event_evidence_is_exact_and_no_piano_inferred(tmp_path):
    engine=create_engine('sqlite:///'+(tmp_path/'db.sqlite').as_posix()); Base.metadata.create_all(engine)
    quote='Детская библиотека № 12 города Королёва отметила юбилей. Подарили музыкальные номера. На сцене выступили юные скрипачи.'
    with Session(engine) as db:
        inst=Institution(name='Библиотека №12',category='Библиотека',locality='Королёв')
        doc=SourceDocument(url='https://example.org/a',canonical_url='https://example.org/a',title='Библиотека №12',text=quote,load_status='загружен')
        db.add_all([inst,doc]);db.flush()
        add_music_event_evidence(db,inst,doc,quote);add_music_event_evidence(db,inst,doc,quote)
        claims=db.scalars(select(Claim)).all()
        assert [c.kind for c in claims]==['music_event']
        evidence=db.scalars(select(Evidence)).all()
        assert len(evidence)==1 and evidence[0].quotation==quote and evidence[0].event_at is None
        with pytest.raises(ValueError): add_music_event_evidence(db,inst,doc,quote+' пианино')
        claims[0].status='опровергнуто'; claims[0].manually_confirmed=True
        db.flush()
        with pytest.raises(ValueError): add_music_event_evidence(db,inst,doc,quote)
        assert claims[0].status=='опровергнуто'

def test_new_institution_does_not_inherit_orphan_contact(tmp_path):
    from app.models import Contact
    engine=create_engine('sqlite:///'+(tmp_path/'orphan.sqlite').as_posix()); Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Contact(institution_id=1,phone='+7 495 000-00-00'))
        cand=InstitutionCandidate(name='Библиотека №12',category='Библиотека',locality='Королёв',address='Королёв, ул. Кирова, д. 5')
        doc=SourceDocument(url='https://example.org',canonical_url='https://example.org',title='МБУК ЦБС',
            text='Библиотека–филиал № 12 МБУК ЦБС Адрес учреждения: Королёв, ул. Кирова, д. 5',load_status='загружен')
        db.add_all([cand,doc]);db.flush()
        inst=identify_candidate(db,cand,doc,'Королёв');db.flush()
        assert inst.id!=1
        assert db.query(Contact).filter_by(institution_id=inst.id).count()==0
