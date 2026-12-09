from datetime import datetime
from io import BytesIO
from fastapi import FastAPI, Depends, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import select, func
from openpyxl import Workbook
from .database import Base, engine, get_db
from .models import Institution, Contact, Source, Instrument, SearchRun
from .schemas import SearchRequest, InstitutionUpdate
from .search import build_queries, discover, fetch_page, classify_instrument

Base.metadata.create_all(bind=engine)
app = FastAPI(title="Concert Scout", version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173"], allow_methods=["*"], allow_headers=["*"])
DEFAULT_SETTINGS = {"categories":[{"name":"Библиотеки","priority":1},{"name":"Военные госпитали","priority":1},{"name":"Реабилитационные центры","priority":1},{"name":"Пансионаты для пожилых","priority":1},{"name":"Центры активного долголетия","priority":1}],"exclusions":["Дом культуры","Дворец культуры","караоке","ночной клуб","конкурс"],"weights":{"instrument":30,"classical_events":20,"external_artists":15,"audience":15,"free":10,"contact":5,"transport":5}}
def as_dict(x):
    return {"id":x.id,"name":x.name,"category":x.category,"category_priority":x.category_priority,"locality":x.locality,"address":x.address,"website":x.website,"description":x.description,"distance_km":x.distance_km,"freshness_status":x.freshness_status,"research_status":x.research_status,"crm_status":x.crm_status,"score":x.score,"completeness":x.completeness,"user_notes":x.user_notes,"checked_at":x.checked_at.isoformat() if x.checked_at else None,"contacts":[{"id":c.id,"full_name":c.full_name,"role":c.role,"phone":c.phone,"email":c.email,"source_url":c.source_url} for c in x.contacts],"sources":[{"id":s.id,"url":s.url,"title":s.title,"source_type":s.source_type,"extracted_text":s.extracted_text} for s in x.sources],"instruments":[{"id":i.id,"kind":i.kind,"confidence":i.confidence,"evidence_url":i.evidence_url,"owned_by_institution":i.owned_by_institution,"available_for_performance":i.available_for_performance} for i in x.instruments]}
@app.get("/api/health")
def health(): return {"status":"ok"}
@app.get("/api/settings")
def settings(): return DEFAULT_SETTINGS
@app.get("/api/dashboard")
def dashboard(db: Session = Depends(get_db)):
    total=db.scalar(select(func.count()).select_from(Institution)) or 0
    return {"total":total,"promising":db.scalar(select(func.count()).select_from(Institution).where(Institution.score>=50)) or 0,"with_acoustic":db.scalar(select(func.count()).select_from(Instrument).where(Instrument.kind.in_(["акустический рояль","акустическое пианино"]))) or 0,"needs_review":db.scalar(select(func.count()).select_from(Institution).where(Institution.research_status=="требует ручной проверки")) or 0,"negotiating":db.scalar(select(func.count()).select_from(Institution).where(Institution.crm_status=="ведутся переговоры")) or 0,"agreed":db.scalar(select(func.count()).select_from(Institution).where(Institution.crm_status=="получено согласие")) or 0}
@app.get("/api/institutions")
def list_institutions(q:str="", category:str="", db: Session=Depends(get_db)):
    stmt=select(Institution).options(selectinload(Institution.contacts),selectinload(Institution.sources),selectinload(Institution.instruments)).order_by(Institution.score.desc(),Institution.name)
    if q: stmt=stmt.where(Institution.name.ilike(f"%{q}%"))
    if category: stmt=stmt.where(Institution.category==category)
    return [as_dict(x) for x in db.scalars(stmt).all()]
@app.get("/api/institutions/{item_id}")
def institution(item_id:int, db:Session=Depends(get_db)):
    x=db.scalar(select(Institution).options(selectinload(Institution.contacts),selectinload(Institution.sources),selectinload(Institution.instruments)).where(Institution.id==item_id))
    if not x: raise HTTPException(404,"Учреждение не найдено")
    return as_dict(x)
@app.patch("/api/institutions/{item_id}")
def update_institution(item_id:int, body:InstitutionUpdate, db:Session=Depends(get_db)):
    x=db.get(Institution,item_id)
    if not x: raise HTTPException(404,"Учреждение не найдено")
    for k,v in body.model_dump(exclude_none=True).items(): setattr(x,k,v)
    db.commit(); return {"ok":True}
@app.post("/api/search")
async def search(body:SearchRequest, db:Session=Depends(get_db)):
    run=SearchRun(parameters=body.model_dump()); db.add(run); db.commit(); db.refresh(run); log=[]; found=0; errors=0
    for query in build_queries(body.localities,body.categories,body.excluded_terms):
        try:
            results=await discover(query,body.query_limit)
            for result in results:
                title=result["title"]
                if any(term.lower() in (title+result["text"]).lower() for term in body.excluded_terms): continue
                existing=db.scalar(select(Institution).where(Institution.website==result["url"]))
                if existing: continue
                item=Institution(name=title[:400],category=next((c for c in body.categories if c.lower() in (title+result['text']).lower()),body.categories[0]),locality=next((p for p in body.localities if p.lower() in (title+result['text']).lower()),None),website=result["url"],description=result["text"],research_status="ожидает исследования")
                db.add(item); db.flush(); db.add(Source(institution_id=item.id,url=result["url"],source_type="поисковая выдача",title=title,extracted_text=result["text"])); found+=1
                try:
                    text,emails,phones=await fetch_page(result["url"])
                    db.add(Source(institution_id=item.id,url=result["url"],source_type="страница учреждения",title=title,extracted_text=text)); item.checked_at=datetime.utcnow(); item.completeness=30
                    for email in emails[:3]: db.add(Contact(institution_id=item.id,email=email,source_url=result["url"],is_primary=True))
                    for phone in phones[:2]: db.add(Contact(institution_id=item.id,phone=phone,source_url=result["url"]))
                    kind,confidence=classify_instrument(text)
                    if kind: db.add(Instrument(institution_id=item.id,kind=kind,confidence=confidence,evidence_url=result["url"])); item.score=30; item.completeness=45
                except Exception as exc: log.append(f"Страница недоступна: {result['url']}: {type(exc).__name__}")
            db.commit()
        except Exception as exc: errors+=1; log.append(f"Запрос не выполнен: {query}: {type(exc).__name__}")
    run.status="completed"; run.finished_at=datetime.utcnow(); run.found_count=found; run.errors=errors; run.log="\n".join(log); db.commit()
    return {"run_id":run.id,"found":found,"errors":errors,"log":log}
@app.get("/api/search-runs")
def runs(db:Session=Depends(get_db)):
    return [{"id":x.id,"started_at":x.started_at.isoformat(),"status":x.status,"found_count":x.found_count,"errors":x.errors,"log":x.log} for x in db.scalars(select(SearchRun).order_by(SearchRun.id.desc())).all()]
@app.get("/api/export.xlsx")
def export_xlsx(db:Session=Depends(get_db)):
    book=Workbook(); sheet=book.active; sheet.title="Площадки"; sheet.append(["Название","Город","Категория","Адрес","Сайт","Рейтинг","Полнота","Статус переговоров"])
    for x in db.scalars(select(Institution).order_by(Institution.name)): sheet.append([x.name,x.locality,x.category,x.address,x.website,x.score,x.completeness,x.crm_status])
    data=BytesIO(); book.save(data); data.seek(0)
    return StreamingResponse(data,media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",headers={"Content-Disposition":"attachment; filename=concert-scout.xlsx"})
