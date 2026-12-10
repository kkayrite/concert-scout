"""Visual model suggestions are evidence requiring review, not confirmed claims."""
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
import httpx
from . import provenance, research_budget
from .database import SessionLocal
from .research_models import (CandidateDocument, Evidence, ManualReviewTask,
                              ResearchJob, SourceDocument)
from .source_verification import public_url, USER_AGENT
from .provider_errors import AllProvidersUnavailable, ProviderUnavailable
from .provider_router import ResearchProvider
from .config import FETCH_TIMEOUT, FETCH_PROXY, HTTP_TRUST_ENV
from sqlalchemy import select

async def analyze_source_image(document_id: int, image_url: str, workdir: Path,
                               job_id: int | None = None):
    with SessionLocal() as db:
        doc=db.get(SourceDocument,document_id)
        if not doc or doc.load_status!='загружен' or image_url not in (doc.image_urls or []):
            raise ValueError('Изображение не связано с загруженным источником')
        candidate_id=db.scalar(select(CandidateDocument.candidate_id).where(CandidateDocument.document_id==doc.id))
        if not candidate_id: raise ValueError('Источник не связан с кандидатом')
    with SessionLocal.begin() as db:
        j = db.get(ResearchJob, job_id) if job_id else None
        if job_id and not j:
            raise ValueError('Задание не найдено')
        root = (j.parent_job_id or j.id) if j else research_budget.manual_context(
            db, f'Ручной анализ изображения документа {document_id}', 'не установлено')
        if not job_id:
            job_id = root
        research_budget.reserve(db, root, 'document_load')
    url=public_url(image_url); origin=urlsplit(url)
    options = {'timeout': FETCH_TIMEOUT, 'follow_redirects': False,
               'headers': {'User-Agent': USER_AGENT}, 'trust_env': HTTP_TRUST_ENV}
    if FETCH_PROXY:
        options['proxy'] = FETCH_PROXY
    async with httpx.AsyncClient(**options) as client:
        robots=await client.get(f'{origin.scheme}://{origin.netloc}/robots.txt')
        if robots.status_code==200:
            parser=RobotFileParser(); parser.parse(robots.text.splitlines())
            if not parser.can_fetch(USER_AGENT,url): raise ValueError('robots.txt запрещает загрузку изображения')
        elif robots.status_code not in (404,410): raise ValueError('Не удалось проверить robots.txt')
        async with client.stream('GET',url) as response:
            response.raise_for_status()
            mime=response.headers.get('content-type','').split(';')[0].lower()
            suffix={'image/jpeg':'.jpg','image/png':'.png','image/webp':'.webp'}.get(mime)
            if not suffix: raise ValueError('Неподдерживаемый тип изображения')
            data=bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data)>5_000_000: raise ValueError('Изображение превышает 5 МБ')
    # Централизованный бюджет: анализ изображений резервируется через единый
    # механизм (ADR-021); при недоступности провайдера резерв освобождается.
    if root:
        with SessionLocal.begin() as db:
            research_budget.reserve(db, root, 'image_call')
    with tempfile.TemporaryDirectory(prefix='concert-scout-image-') as tmp:
        path=Path(tmp)/('image'+suffix); path.write_bytes(data)
        provider=ResearchProvider(workdir)
        def reserve_fallback():
            with SessionLocal.begin() as db:
                research_budget.reserve(db, root, 'image_call')
        provider.fallback_reserve = reserve_fallback
        try:
            result=await provider.analyze_image(path)
        except (ProviderUnavailable, AllProvidersUnavailable):
            from .research_runner import _record_failed_calls
            with SessionLocal.begin() as db:
                _record_failed_calls(db, job_id, provider)
                if root and not getattr(provider, 'last_attempt_started', False):
                    research_budget.release(db, root, 'image_call')
            raise
        method='OpenCode CLI' if provider.last_provider=='opencode' else 'Codex CLI'
    with SessionLocal.begin() as db:
        from .research_runner import _record_failed_calls
        _record_failed_calls(db, job_id, provider)
        call = provenance.create_call(
            db, job_id=job_id, kind='image', provider=provider.last_provider or 'unknown',
            model=provider.last_model or 'unknown',
            prompt_version=provider.last_prompt_version, schema=provider.last_schema_version,
            raw_response=provider.last_raw, validated=provider.last_validated,
            validation_result=provider.last_validation_result,
            validation_error=provider.last_validation_error)
        evidence=Evidence(document_id=document_id,kind='визуальное предположение модели',image_url=image_url,
            visual_description=result.model_dump_json(),extraction_method=method,
            model=provider.last_model or method,
            job_id=job_id, call_id=call.id, provider=provider.last_provider,
            prompt_version=provider.last_prompt_version,
            schema_version=provider.last_schema_version,
            validation_result=provider.last_validation_result or 'validated',confidence=0,
            comment='Требуется ручная проверка; принадлежность и доступность инструмента не установлены.')
        db.add(evidence); db.flush()
        provenance.record_result(db, call, 'image_evidence', evidence.id, job_id=job_id)
        existing=db.scalar(select(ManualReviewTask).where(ManualReviewTask.document_id==document_id,ManualReviewTask.candidate_id==candidate_id,ManualReviewTask.status.in_(['ожидает','отложено'])))
        if not existing:
            q_text='Проверьте фотографию и видимые признаки; принадлежность и доступность инструмента уточняются отдельно.'
            db.add(ManualReviewTask(document_id=document_id,candidate_id=candidate_id,reason='Визуальный анализ требует подтверждения',
                question=q_text,potential_value='Возможные сведения о помещении или инструменте',priority='высокий' if result.instrument in ('рояль','пианино') else 'обычный',
                claim_subject='инструмент',
                questions=[{'subject':'инструмент','text':q_text,'resolved':False,'resolved_at':None}]))
        return {'evidence_id':evidence.id,'result':result.model_dump()}
