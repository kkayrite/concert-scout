"""Conservative source loading and identity matching. Model output is never proof."""
import hashlib
import asyncio
import json
import ipaddress
import os
import re
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urldefrag
from urllib.robotparser import RobotFileParser
import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select, func, inspect
from .database import Base
from .models import Contact, Institution, Source
from .research_models import InstitutionCandidate, CandidateDocument, CandidateInstitution, InstitutionDuplicate, SourceDocument, ManualReviewTask, ContactCandidate, DocumentSearchLink
from .research_service import normalized
from .source_issues import auto_close_tasks
from .timeutil import utcnow
from .config import FETCH_PROXY, FETCH_TIMEOUT, HTTP_TRUST_ENV

def addresses_equivalent(first, second):
    a,b=normalized(first),normalized(second)
    return bool(a and b and (a==b or (min(len(a),len(b))>=12 and (a.endswith(b) or b.endswith(a)))))

def category_supported(category, title):
    """Only classify if the source itself contains a matching category marker.

    Qualifiers inside the category (e.g. 'военный' in 'военный госпиталь')
    require independent evidence in the title: a private hospital is not a
    military hospital without military markers, a children's hospital is not
    a military one, etc. Base marker alone is never sufficient for a
    qualified category.
    """
    category, title = normalized(category), normalized(title)
    groups = (
        ('библиотек', ('библиотек',), ()),
        ('госпитал', ('госпитал',), (
            ('воен', ('воен', 'армейск', 'гарнизон', 'оборон', 'военно-медицинск')),
            ('детск', ('детск',)),
            ('психиатр', ('психиатр',)),
            ('инфекцион', ('инфекцион',)),
        )),
        ('реабилитац', ('реабилитац',), ()),
        ('пансионат', ('пансионат',), ()),
        ('интернат', ('интернат',), ()),
        ('долголети', ('долголети',), ()),
        ('социальн', ('социальн',), ()),
        ('музе', ('музе',), ()),
        ('галере', ('галере',), ()),
        ('санатор', ('санатор',), ()),
        ('домучен', ('домучен',), ()),
    )
    for marker, evidence, qualifiers in groups:
        if marker in category:
            if not any(term in title for term in evidence):
                return False
            for qmarker, qevidence in qualifiers:
                if qmarker in category and not any(t in title for t in qevidence):
                    return False
            return True
    return False

USER_AGENT = 'ConcertScout/0.1 (+local public source research)'
MAX_BYTES = 2_000_000


def _next_institution_id(session):
    """Never attach legacy orphan rows to a newly created institution."""
    maximum = session.scalar(select(func.max(Institution.id))) or 0
    available = set(inspect(session.get_bind()).get_table_names())
    for table in Base.metadata.tables.values():
        if table.name not in available:
            continue
        for column in table.columns:
            if any(fk.target_fullname == 'institutions.id' for fk in column.foreign_keys):
                maximum = max(maximum, session.scalar(select(func.max(column))) or 0)
    return maximum + 1

EMAIL_RE = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
PHONE_RE = re.compile(r'(?:\+7|8)[\s(]*\d{3}[)\s]*\d{3}[\s.-]*\d{2}[\s.-]*\d{2}')
BRANCH_MARKERS = ('филиал', 'отделение', 'представительство')


HEAD_MARKERS = ('головн', 'центральный', 'главный', 'управлени')


def _affiliation_near(text: str, value: str) -> str | None:
    """Принадлежность контакта по контексту вокруг значения (±120 символов):
    подсказка 'головная организация'/'филиал'; None при отсутствии маркеров
    или при конфликте маркеров (несколько подразделений на одной странице)."""
    idx = text.find(value)
    if idx < 0:
        return None
    # Контекст только ПЕРЕД значением (60 символов): маркеры соседних
    # телефонов/подразделений после значения не должны искажать подсказку.
    wide_window = text[max(0, idx - 200):idx].lower()
    if 'централизованная библиотечная система' in wide_window:
        return 'головная организация'
    window = text[max(0, idx - 60):idx].lower()
    head = any(m in window for m in HEAD_MARKERS)
    branch = any(m in window for m in BRANCH_MARKERS)
    if head and branch:
        return None  # конфликт маркеров: принадлежность не установлена
    if head:
        return 'головная организация'
    if branch:
        return 'филиал'
    return None


def extract_contacts(session, institution, doc, candidate, section_text=None):
    """Извлекает телефон/email как КОНДИДАТЫ проверки (ContactCandidate).

    Обнаружение контакта отделяется от подтверждения его принадлежности:
    regex-находка сохраняет источник и подсказку принадлежности, но не
    создаёт подтверждённый контакт — запись в Contact выполняется только
    ручной проверкой кандидата. Для страниц-филиалов и кандидатов с
    принадлежностью головной организации создаётся задача раздельной
    ручной проверки; создание задачи не является защитой от публикации
    ошибочных сведений (до подтверждения контакт не публикуется и не
    выгружается).
    """
    text = section_text if section_text is not None else (doc.text or '')
    title = (doc.title or '').lower()
    page_branch = (section_text is not None or any(m in title for m in BRANCH_MARKERS)
                   or 'централизованная библиотечная система' in text.lower())
    created = 0
    for kind, values in (('email', list(dict.fromkeys(EMAIL_RE.findall(text)))[:5]),
                         ('phone', list(dict.fromkeys(PHONE_RE.findall(text)))[:5])):
        for value in values:
            hint = _affiliation_near(text, value)
            existing = session.scalar(select(Contact).where(
                Contact.institution_id == institution.id,
                getattr(Contact, kind) == value))
            if existing:
                continue
            dup = session.scalar(select(ContactCandidate).where(
                ContactCandidate.institution_id == institution.id,
                getattr(ContactCandidate, kind) == value,
                ContactCandidate.status == 'не подтверждён'))
            if dup:
                continue
            # Текст всей страницы может включать общие шапку и подвал.
            # Извлечение само по себе не доказывает принадлежность контакта.
            if hint is not None or page_branch:
                session.add(ContactCandidate(
                    institution_id=institution.id, candidate_id=candidate.id,
                    phone=value if kind == 'phone' else None,
                    email=value if kind == 'email' else None,
                    affiliation_hint=hint, source_url=doc.url))
            else:
                session.add(Contact(institution_id=institution.id,
                                   phone=value if kind == 'phone' else None,
                                   email=value if kind == 'email' else None,
                                   source_url=doc.url,
                                   affiliation='не установлено'))
            created += 1
    session.flush()
    if created:
        # Любой автоматически извлечённый контакт на странице ЦБС/филиала —
        # кандидат ручной проверки: общие шапка и подвал содержат контакты
        # головной организации, и автоматическая принадлежность недостоверна.
        if not session.scalar(select(ManualReviewTask).where(
                ManualReviewTask.document_id == doc.id,
                ManualReviewTask.candidate_id == candidate.id,
                ManualReviewTask.claim_subject == 'контакты',
                ManualReviewTask.status.in_(['ожидает', 'отложено']))):
            session.add(ManualReviewTask(
                document_id=doc.id, candidate_id=candidate.id,
                reason='Контакты извлечены из источника; принадлежность филиалу или головной организации не установлена',
                question='Проверьте раздельно: контакт относится к филиалу или к головной организации?',
                potential_value='Актуальные контакты учреждения',
                claim_subject='контакты',
                questions=[{'subject': 'контакты',
                            'text': 'Проверьте раздельно: контакт относится к филиалу или к головной организации?',
                            'resolved': False, 'resolved_at': None}]))
    return created

def public_url(url):
    p = urlsplit(url)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password or p.port not in (None, 80, 443):
        raise ValueError('Недопустимый URL источника')
    addresses = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == 'https' else 80), type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError('Источник указывает на непубличный адрес')
    return urldefrag(url)[0]

def _extract_pdf_text(data: bytes):
    """Parse untrusted PDF in a separate process with a hard wall-clock limit."""
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    try:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).with_name('pdf_worker.py'))],
            input=data, capture_output=True, timeout=15, env=env,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired as exc:
        raise ValueError('Превышено время обработки PDF') from exc
    try:
        parsed = json.loads(result.stdout.decode('utf-8'))
    except (ValueError, UnicodeError) as exc:
        raise ValueError('PDF не удалось безопасно обработать') from exc
    if result.returncode or 'error' in parsed:
        raise ValueError('PDF не удалось обработать: ' + str(parsed.get('error', 'ошибка'))[:500])
    return parsed['text'], parsed['page_count']


async def load_document(url):
    """Маршрутизация по фактическому типу содержимого (ADR-024):
    HTML, PDF с текстовым слоем; PDF без текстового слоя — ручная проверка
    или поддерживаемый визуальный анализ; изображения — существующий
    механизм анализа. Ограничения размера/времени и защиты сохраняются."""
    url = public_url(url)
    origin = urlsplit(url)
    client_kwargs = {'timeout': FETCH_TIMEOUT, 'follow_redirects': False,
                     'headers': {'User-Agent': USER_AGENT},
                     'trust_env': HTTP_TRUST_ENV}
    if FETCH_PROXY:
        client_kwargs['proxy'] = FETCH_PROXY
    async with httpx.AsyncClient(**client_kwargs) as client:
        robots_url = f'{origin.scheme}://{origin.netloc}/robots.txt'
        robots = await client.get(robots_url)
        if robots.status_code == 200:
            rules = RobotFileParser(); rules.set_url(robots_url); rules.parse(robots.text.splitlines())
            if not rules.can_fetch(USER_AGENT, url): raise ValueError('robots.txt запрещает загрузку')
        elif robots.status_code not in (404, 410):
            raise ValueError(f'Не удалось проверить robots.txt: HTTP {robots.status_code}')
        async with client.stream('GET', url) as response:
            response.raise_for_status()
            content_type = response.headers.get('content-type', '').lower()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_BYTES: raise ValueError('Превышен размер источника')
            raw = bytes(data)
        is_pdf = 'pdf' in content_type or raw[:5] == b'%PDF-'
        if is_pdf:
            text, page_count = await asyncio.to_thread(_extract_pdf_text, raw)
            if text is None:
                raise ValueError('PDF без текстового слоя: требуется ручная проверка '
                                 'или поддерживаемый визуальный анализ')
            return {'url': url, 'title': None, 'text': text,
                    'checksum': hashlib.sha256(raw).hexdigest(),
                    'images': [], 'links': [],
                    'content_type': 'application/pdf', 'page_count': page_count}
        if 'html' not in content_type:
            raise ValueError(f'Неподдерживаемый тип содержимого: {content_type or "неизвестен"}; '
                             'маршрутизация HTML/PDF/изображение')
        soup = BeautifulSoup(raw.decode(response.encoding or 'utf-8', 'replace'), 'html.parser')
        page_title = soup.title.get_text(' ', strip=True).lower() if soup.title else ''
        if any(s in page_title for s in ('captcha', 'капча', 'проверка безопасности', 'доступ ограничен')):
            raise ValueError('CAPTCHA или проверка доступа: требуется ручная проверка')
        if any(s in page_title for s in ('авторизация', 'вход в личный кабинет', 'sign in', 'login')):
            raise ValueError('Страница требует авторизации')
        for node in soup(['script', 'style', 'noscript']): node.decompose()
        title = soup.title.get_text(' ', strip=True) if soup.title else None
        text = soup.get_text(' ', strip=True)
        return {'url':url, 'title':title, 'text':text, 'checksum':hashlib.sha256(raw).hexdigest(),
                'images':[urljoin(url, image.get('src')) for image in soup.select('img[src]')[:100]],
                'links':[(a.get_text(' ',strip=True),urljoin(url,a.get('href'))) for a in soup.select('a[href]')[:500]],
                'content_type': 'text/html', 'page_count': None}

def save_document(session, candidate, content):
    doc = session.scalar(select(SourceDocument).where(SourceDocument.canonical_url == content['url'], SourceDocument.checksum == content['checksum']))
    if not doc:
        # Существовавшая ещё не загруженная запись того же URL (созданная
        # импортом результатов модели) заполняется, а не дублируется:
        # идентичность документа одна, история версий — отдельные checksum.
        doc = session.scalar(select(SourceDocument).where(
            SourceDocument.canonical_url == content['url'],
            SourceDocument.load_status == 'не загружен'
        ).order_by(SourceDocument.id).limit(1))
        if doc:
            doc.title = content['title']
            doc.text = content['text']
            doc.image_urls = content['images']
            doc.checksum = content['checksum']
            doc.load_status = 'загружен'
            doc.analysis_status = 'ожидает анализа'
            doc.source_type = 'загруженный источник'
            doc.content_type = content.get('content_type')
            doc.page_count = content.get('page_count')
            doc.fetched_at = utcnow()
    if not doc:
        doc = SourceDocument(url=content['url'], canonical_url=content['url'], title=content['title'], text=content['text'],
            image_urls=content['images'], checksum=content['checksum'], load_status='загружен', analysis_status='ожидает анализа',
            source_type='загруженный источник',
            content_type=content.get('content_type'), page_count=content.get('page_count'))
        session.add(doc); session.flush()
        search_ids=session.scalars(select(DocumentSearchLink.result_id).join(
            SourceDocument,SourceDocument.id==DocumentSearchLink.document_id
        ).where(SourceDocument.canonical_url==content['url'],SourceDocument.id!=doc.id)).all()
        for result_id in search_ids:
            if not session.get(DocumentSearchLink,(doc.id,result_id)):
                session.add(DocumentSearchLink(document_id=doc.id,result_id=result_id))
    else:
        # История версий: строки с иным checksum остаются отдельными версиями;
        # совпавшее содержимое — повторное подтверждение актуальности, срок
        # актуальности отсчитывается от этой проверки.
        doc.fetched_at = utcnow()
        doc.load_status = 'загружен'
        if content.get('title') and not doc.title:
            doc.title = content['title']
    if not session.get(CandidateDocument, (candidate.id, doc.id)):
        session.add(CandidateDocument(candidate_id=candidate.id, document_id=doc.id)); session.flush()
    if doc.load_status == 'загружен':
        # Источник стал доступен: утратившие актуальность задачи по этому URL
        # закрываются автоматически, решение человека не переписывается.
        auto_close_tasks(session, canonical_url=doc.canonical_url,
                         comment='Закрыто автоматически: источник стал доступен и загружен.')
    return doc

def identify_candidate(session, candidate, doc, requested_locality):
    """Only exact evidence; near matches and ambiguous addresses require human review."""
    text = normalized(doc.text)
    name = normalized(candidate.name)
    locality = normalized(requested_locality)
    if not name or len(name) < 12: return None
    # Require the page title to identify this institution itself, not just mention it.
    title=re.sub(r'^\s*(контакты|о нас|адрес|contacts)\s*[-–—|:]\s*','',doc.title or '',flags=re.I)
    title_match = name in text and normalized(title).startswith(name)
    if not title_match:
        # A catalogue may list several branches in one document. Require one
        # unambiguous numbered library heading and the address in its own
        # bounded section; never treat the catalogue title as the venue name.
        number = re.search(r'№\s*(\d+)', candidate.name or '')
        if not number or 'библиотек' not in normalized(candidate.category):
            return None
        headings = list(re.finditer(r'библиотек[а-яё]*\s*[-–—]?\s*(?:филиал)?\s*№\s*(\d+)\b', doc.text or '', re.I))
        matches = [i for i,h in enumerate(headings) if h.group(1) == number.group(1)]
        if len(matches) != 1: return None
        i = matches[0]
        start = headings[i].start()
        end = min(headings[i+1].start() if i+1 < len(headings) else len(doc.text), start + 1200)
        raw_section = doc.text[start:end]
        parent = re.search(r'№\s*\d+\s+(.{3,60}?)\s+Адрес учреждения\s*:', raw_section, re.I)
        if not parent or normalized(parent.group(1)) not in normalized(title):
            return None
        section = normalized(raw_section)
        if not candidate.address or normalized(candidate.address) not in section or locality not in section:
            return None
    if not locality or locality not in text or locality not in normalized(candidate.locality): return None
    if not category_supported(candidate.category, title if title_match else doc.text[start:end]): return None
    if not candidate.address or normalized(candidate.address) not in text: return None
    same_name = [i for i in session.scalars(select(Institution).where(~Institution.id.in_(select(InstitutionDuplicate.duplicate_id)))).all()
                 if normalized(i.name) == name and locality in normalized(i.locality)]
    existing = [i for i in same_name if addresses_equivalent(i.address,candidate.address)]
    if same_name and not existing:
        candidate.status='обнаружено возможное совпадение'; candidate.possible_duplicates=[i.id for i in same_name]
        task=session.scalar(select(ManualReviewTask).where(ManualReviewTask.candidate_id==candidate.id,ManualReviewTask.document_id==doc.id,ManualReviewTask.status.in_(['ожидает','отложено'])))
        if not task: session.add(ManualReviewTask(candidate_id=candidate.id,document_id=doc.id,reason='Совпадает название, но адрес отличается',question='Это то же учреждение после переезда или отдельный филиал?',potential_value='Предотвращение ошибочного объединения или дубля',priority='обычный',claim_subject='идентификация',questions=[{'subject':'идентификация','text':'Это то же учреждение после переезда или отдельный филиал?','resolved':False,'resolved_at':None}]))
        return None
    if len(existing) > 1:
        candidate.status='обнаружено возможное совпадение'; return None
    if existing and session.scalar(select(InstitutionCandidate.id).where(InstitutionCandidate.legacy_id==existing[0].id)) and not session.scalar(select(CandidateInstitution.candidate_id).where(CandidateInstitution.institution_id==existing[0].id)):
        candidate.status='обнаружено возможное совпадение'; candidate.possible_duplicates=[existing[0].id]; return None
    institution = existing[0] if existing else Institution(id=_next_institution_id(session),name=candidate.name, category=candidate.category,
        locality=requested_locality, address=candidate.address, research_status='требует ручной проверки', score=0, completeness=0)
    if not existing: session.add(institution); session.flush()
    link=session.get(CandidateInstitution,candidate.id)
    if link and link.institution_id!=institution.id:
        candidate.status='обнаружено возможное совпадение'; return None
    if not link: session.add(CandidateInstitution(candidate_id=candidate.id,institution_id=institution.id))
    if not session.scalar(select(Source).where(Source.institution_id==institution.id, Source.url==doc.url)):
        session.add(Source(institution_id=institution.id, url=doc.url, source_type='источник идентификации', title=doc.title, extracted_text=doc.text))
    candidate.status = 'подтверждён' if not existing else 'объединён с существующим учреждением'
    candidate.researched_at = utcnow()
    # Точное совпадение с загруженным источником закрывает только задачи
    # проверки идентичности (своего утверждения); задачи о других утверждениях
    # (инструмент, состояние концерта, контакты) остаются открытыми.
    auto_close_tasks(session, candidate_id=candidate.id,
                     confirming_document_id=doc.id,
                     comment='Закрыто автоматически: идентичность подтверждена точным совпадением с загруженным источником.')
    extract_contacts(session, institution, doc, candidate, None if title_match else raw_section)
    session.flush()
    return institution
