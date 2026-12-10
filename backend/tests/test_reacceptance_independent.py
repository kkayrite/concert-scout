from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.database import Base
from app.models import Contact, Institution
from app.research_models import InstitutionCandidate, SourceDocument, ManualReviewTask
from app.source_verification import identify_candidate

def test_null_subject_same_document_instrument_task_survives_identification(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path / 'case.db').as_posix())
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        candidate = InstitutionCandidate(name='Центральная городская библиотека', category='библиотека', locality='Королёв', address='улица Мира 15')
        document = SourceDocument(url='https://example.org/a', canonical_url='https://example.org/a', title=candidate.name, text='Центральная городская библиотека Королёв улица Мира 15', load_status='загружен')
        db.add_all([candidate, document]); db.flush()
        task = ManualReviewTask(document_id=document.id, candidate_id=candidate.id, reason='Проверить фотографию', question='Есть ли акустическое пианино?', potential_value='Инструмент', status='ожидает')
        db.add(task); db.flush()
        assert identify_candidate(db, candidate, document, 'Королёв') is not None
        assert task.status == 'ожидает'

def test_branch_never_gets_head_office_phone_as_its_own(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path / 'contacts.db').as_posix())
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        candidate = InstitutionCandidate(name='Библиотека филиал Северный', category='библиотека', locality='Королёв', address='улица Мира 15')
        document = SourceDocument(url='https://example.org/a', canonical_url='https://example.org/a', title=candidate.name, text='Библиотека филиал Северный Королёв улица Мира 15. Телефон головной организации +7 495 123-45-67. Телефон филиала не опубликован.', load_status='загружен')
        db.add_all([candidate, document]); db.flush()
        institution = identify_candidate(db, candidate, document, 'Королёв'); db.flush()
        assert institution is not None
        assert db.query(Contact).filter_by(institution_id=institution.id, phone='+7 495 123-45-67').count() == 0
