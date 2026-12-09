import pytest
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import Session
from app.database import Base
from app import models, research_models
from app.research_models import SourceDocument, Evidence
from app.claims_service import add_concert_evidence, score_claims

def test_evidence_does_not_infer_piano_or_classical(tmp_path):
    engine=create_engine('sqlite:///'+(tmp_path/'claims.db').as_posix()); Base.metadata.create_all(engine)
    with Session(engine) as session:
        inst=models.Institution(name='Губернская библиотека',category='библиотека',locality='Королёв'); session.add(inst); session.flush()
        quote='В Губернской библиотеке в Королёве представили концерт учащихся музыкальной школы.'
        doc=SourceDocument(url='https://example.org',canonical_url='https://example.org',load_status='загружен',text=quote+' В программе рояль.'); session.add(doc); session.flush()
        add_concert_evidence(session,inst,doc,quote,'Губернск')
        duplicate=SourceDocument(url='https://example.org/copy',canonical_url='https://example.org/copy',load_status='загружен',text=quote); session.add(duplicate); session.flush()
        add_concert_evidence(session,inst,duplicate,quote,'Губернск')
        assert session.scalar(select(func.count()).select_from(Evidence))==1
        score=score_claims(session,inst.id)
        assert score['confirmed']==0
        assert next(x for x in score['details'] if x['criterion']=='acoustic_instrument')['status']=='не установлено'
        with pytest.raises(ValueError): add_concert_evidence(session,inst,doc,'Концерт состоится завтра в Губернской библиотеке Королёв','Губернск')
