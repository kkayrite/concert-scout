"""Visual model suggestions are evidence requiring review, not confirmed claims."""
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
import httpx
from .database import SessionLocal
from .research_models import SourceDocument, Evidence, CandidateDocument, ManualReviewTask
from .source_verification import public_url, USER_AGENT
from .codex_provider import CodexAgentProvider
from sqlalchemy import select

async def analyze_source_image(document_id: int, image_url: str, workdir: Path):
    with SessionLocal() as db:
        doc=db.get(SourceDocument,document_id)
        if not doc or doc.load_status!='загружен' or image_url not in (doc.image_urls or []):
            raise ValueError('Изображение не связано с загруженным источником')
        candidate_id=db.scalar(select(CandidateDocument.candidate_id).where(CandidateDocument.document_id==doc.id))
        if not candidate_id: raise ValueError('Источник не связан с кандидатом')
    url=public_url(image_url); origin=urlsplit(url)
    async with httpx.AsyncClient(timeout=15,follow_redirects=False,headers={'User-Agent':USER_AGENT}) as client:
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
    with tempfile.TemporaryDirectory(prefix='concert-scout-image-') as tmp:
        path=Path(tmp)/('image'+suffix); path.write_bytes(data)
        result=await CodexAgentProvider(workdir).analyze_image(path)
    with SessionLocal.begin() as db:
        evidence=Evidence(document_id=document_id,kind='визуальное предположение модели',image_url=image_url,
            visual_description=result.model_dump_json(),extraction_method='Codex CLI',model='Codex CLI: выбранная модель',confidence=0,
            comment='Требуется ручная проверка; принадлежность и доступность инструмента не установлены.')
        db.add(evidence); db.flush()
        existing=db.scalar(select(ManualReviewTask).where(ManualReviewTask.document_id==document_id,ManualReviewTask.candidate_id==candidate_id,ManualReviewTask.status.in_(['ожидает','отложено'])))
        if not existing:
            db.add(ManualReviewTask(document_id=document_id,candidate_id=candidate_id,reason='Визуальный анализ требует подтверждения',
                question='Проверьте фотографию и видимые признаки; принадлежность и доступность инструмента уточняются отдельно.',potential_value='Возможные сведения о помещении или инструменте',priority='высокий' if result.instrument in ('рояль','пианино') else 'обычный'))
        return {'evidence_id':evidence.id,'result':result.model_dump()}
