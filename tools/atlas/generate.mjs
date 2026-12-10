#!/usr/bin/env node
/**
 * Генерация архитектурного альбома Concert Scout из исходников Mermaid.
 *
 * Запуск:  node tools/atlas/generate.mjs [--force]
 *   --force  — перендрить все диаграммы (по умолчанию — только изменившиеся)
 *
 * Конвейер:
 *   1. рендер исходников .mmd в SVG + PNG (mermaid-cli; тема по разделу:
 *      AS-IS — синяя; цвета legend-совместимые; публичная редакция);
 *   2. обрезка устаревших выходов (svg/png без исходника);
 *   3. выбор формата и ориентации страницы для каждой диаграммы по её
 *      внутренним размерам (viewBox) и целевому минимальному кеглю 9 pt
 *      (A4/A3, портрет/альбом; смешанные форматы в едином PDF);
 *   4. печать каждой диаграммы как неделимой одностраничной части
 *      (заголовок + описание + диаграмма + техническая подпись + колонтитул
 *      с номером страницы и названием раздела); размер изображения — через
 *      flex-раскладку, исключающую переполнение страницы;
 *   5. печать вводных страниц (титул, оглавление/реестр, легенда +
 *      сокращения, назначение + ограничения, история изменений) с глобальной
 *      нумерацией (два прохода: сначала подсчёт страниц, затем простановка
 *      номеров в оглавлении);
 *   6. сборка единого PDF (pdf-lib; размеры страниц сохраняются как есть);
 *   7. сборка самодостаточного ARCHITECTURE_ATLAS.html (инлайновые SVG,
 *      интерактив скрыт в print-CSS);
 *   8. валидация всех выходов.
 *
 * Зависимости: @mermaid-js/mermaid-cli, pdf-lib, puppeteer. Браузер
 * определяется автоматически (env CONCERT_SCOUT_ATLAS_BROWSER /
 * PUPPETEER_EXECUTABLE_PATH, puppeteer-config.json, типовые пути установки
 * Chrome/Edge); Chromium НЕ скачивается; платные сервисы не используются;
 * абсолютных путей компьютера владельца в репозитории нет.
 */
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { PDFDocument } from 'pdf-lib';

const TOOLS = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(TOOLS, '..', '..');
const ATLAS = path.join(ROOT, 'docs', 'architecture');
const MMDC = path.join(TOOLS, 'node_modules', '@mermaid-js', 'mermaid-cli', 'src', 'cli.js');
const PUP_CFG = path.join(TOOLS, 'puppeteer-config.json');
const FORCE = process.argv.includes('--force');

const PX_PER_MM = 96 / 25.4;          // CSS px на мм
const MIN_TEXT_PT = 9;                // целевой минимальный кегль при печати
const BASE_FONT_PX = 16;              // базовый шрифт mermaid (в единицах viewBox)
const PT_PER_PX = 0.75;               // 1 CSS px = 0.75 pt (96dpi vs 72pt)
const MIN_SCALE = MIN_TEXT_PT / (BASE_FONT_PX * PT_PER_PX); // = 0.75

// Поля страницы (мм): задаются внутри .part/.page (padding), @page margin = 0.
const PAD_TOP = 10, PAD_SIDE = 12, PAD_BOTTOM = 10;
// Оценка высоты текстовой обвязки (бегущий колонтитул + заголовок + подзаголовок
// + описание + техническая подпись + нижний колонтитул) для ВЫБОРА формата;
// фактическая раскладка — flex, изображение занимает остаток страницы.
const CHROME_MM = 42;

const PAPER = {
  A4P: { w: 210, h: 297, label: 'A4 портрет' },
  A4L: { w: 297, h: 210, label: 'A4 альбом' },
  A3P: { w: 297, h: 420, label: 'A3 портрет' },
  A3L: { w: 420, h: 297, label: 'A3 альбом' },
};

const LEGEND = [
  ['Синий — существующие компоненты', '#dbeafe', '#1d4ed8'],
  ['Зелёный — реализовано и проверено', '#dcfce7', '#15803d'],
  ['Оранжевый — реализовано, ожидает приёмки', '#ffedd5', '#c2410c'],
  ['Серый — внешние системы', '#e5e7eb', '#4b5563'],
  ['Красный — известные риски и блокирующие ограничения', '#fee2e2', '#b91c1c'],
];
const LINE_STYLE = [
  ['Тонкая рамка / тонкая сплошная линия', 'существующие компоненты (данные, модели, инфраструктура)'],
  ['Утолщённая рамка / утолщённая сплошная линия', 'реализовано и проверено (автотесты и/или ручные проверки)'],
  ['Пунктирная рамка / пунктирная линия', 'реализовано, ожидает живой приёмки (зависит от провайдеров)'],
  ['Мелкая точечная рамка / мелкая точечная линия', 'внешние системы (CLI, сайт, браузер)'],
  ['Утолщённая красная рамка / утолщённая линия', 'риски и блокирующие ограничения'],
];
const ABBREV = [
  ['C4', 'модель описания архитектуры: Context / Container / Component'],
  ['ER', 'диаграмма «сущность — связь» (entity-relationship)'],
  ['DFD', 'диаграмма потоков данных (data-flow diagram)'],
  ['ADR', 'архитектурное решение (Architecture Decision Record)'],
  ['SSRF', 'Server-Side Request Forgery — подделка запросов со стороны сервера'],
  ['CLI', 'интерфейс командной строки (Codex CLI, OpenCode CLI)'],
  ['API', 'прикладной программный интерфейс (HTTP)'],
  ['PK / FK', 'первичный / внешний ключ'],
  ['UTC', 'всемирное координированное время (основа хранения дат)'],
  ['JSON', 'текстовый формат обмена данными (схемы ответов моделей)'],
  ['SPA', 'single-page application (интерфейс React)'],
];

const SECTIONS = [
  {
    id: 'as-is',
    label: 'AS-IS',
    title: 'AS-IS — фактическая архитектура',
    theme: 'mermaid-theme-asis.json',
    intro: 'Диаграммы соответствуют фактическому исходному коду (коммит 473c563). ' +
      'Основание каждой диаграммы указано в описании и в файлах source/. ' +
      'Компоненты исследовательского конвейера, зависящие от живых провайдеров, ' +
      'помечены оранжевым: их приёмка отложена до восстановления лимитов ' +
      '(LIVE_ACCEPTANCE_PLAN.md). Зелёным помечены только компоненты, проверенные ' +
      'автотестами и/или ручными проверками без живых провайдеров.',
    items: [
      { file: '01-c4-context.mmd', title: 'C4 Level 1 — System Context',
        desc: 'Кто использует систему и какие внешние процессы её окружают.',
        basis: 'app/main.py, app/provider_router.py, app/isolation.py, start.ps1' },
      { file: '02-c4-container.mmd', title: 'C4 Level 2 — Container Diagram',
        desc: 'Контейнеры на машине владельца: backend, frontend, SQLite, дочерние процессы CLI.',
        basis: 'start.ps1, app/main.py, app/database.py, frontend/vite.config.ts' },
      { file: '03-c4-component-overview.mmd', title: 'C4 Level 3 — обзорная схема компонентов',
        desc: 'Контуры backend и основные потоки между ними; детализация контуров — диаграммы 04–07.',
        basis: 'модули app/ (см. подписи контуров)' },
      { file: '04-component-queue.mmd', title: 'Контур очереди и выполнения (детализация)',
        desc: 'Эндпоинты, задание и счётчики, планировщик, захват, парковка, повторы, восстановление.',
        basis: 'app/research_runner.py, app/backlog.py, app/job_states.py' },
      { file: '05-component-providers.mmd', title: 'Контур провайдеров (детализация)',
        desc: 'Роутер, состояние доступности, адаптеры Codex/OpenCode, изоляция, классификация исходов.',
        basis: 'app/provider_router.py, app/provider_state.py, адаптеры, app/isolation.py' },
      { file: '06-component-validation.mmd', title: 'Контур валидации и доказательств (детализация)',
        desc: 'Загрузка источников, точное совпадение, цитатная валидация, слияния, фото-анализ.',
        basis: 'app/source_verification.py, app/claims_service.py, app/merge_service.py' },
      { file: '07-component-data-config.mmd', title: 'Контур данных, памяти и конфигурации (детализация)',
        desc: 'Модели, миграции, время, конфигурация, настройки рантайма, контекст, провенанс.',
        basis: 'app/models.py, app/research_models.py, app/config.py, app/research_context.py' },
      { file: '08-er-overview.mmd', title: 'ER-обзор: 27 сущностей (только связи) — интерактивно',
        desc: 'Общая концептуальная карта всей базы (все 27 сущностей, только связи). ' +
          'Чрезмерно широка для печати при кегле 9 pt, поэтому сохранена как ' +
          'интерактивный артефакт HTML/SVG (просмотр с зумом); печатная версия — ' +
          'детальные контурные ER-диаграммы 09–15. Поля, типы и ограничения ' +
          'целостности — DATA_MODEL.md.',
        basis: 'app/research_models.py, app/models.py',
        interactive: true },
      { file: '09-er-registry.mmd', title: 'ER: реестр учреждений (1/2): сущность и дубликаты',
        desc: 'Контур разбит на две схемы по требованию читаемости (кегль 9 pt). ' +
          'Institution — карточка реестра; institution_duplicates — обратимое скрытие ' +
          'дублей (canonical_id/duplicate_id). Поля, типы, PK/FK; длины String, ' +
          'индексы и дефолты — DATA_MODEL.md §1.',
        basis: 'app/models.py' },
      { file: '09b-er-registry-children.mmd', title: 'ER: реестр учреждений (2/2): контакты, источники, инструменты',
        desc: 'Зависимые сущности реестра; связи 1:M с institutions через FK ' +
          'institution_id, каскад all, delete-orphan. Детали полей — DATA_MODEL.md §1.',
        basis: 'app/models.py' },
      { file: '10-er-research-data.mmd', title: 'ER: исследовательские данные (1/2): кандидаты и идентификация',
        desc: 'Контур разбит на две схемы по требованию читаемости (кегль 9 pt). ' +
          'Кандидаты, их документы/идентификация/связи с заданиями, backlog; ' +
          'legacy_id UNIQUE (карантин легаси); связи уровня приложения (без FK-ограничения). ' +
          'Детали полей — DATA_MODEL.md §2.',
        basis: 'app/research_models.py' },
      { file: '10b-er-source-data.mmd', title: 'ER: исследовательские данные (2/2): источники и оценки',
        desc: 'SourceDocument (checksum sha256), SourceAssessment (1:1 с документом), ' +
          'журнал попыток (candidate_id/job_id — целые БЕЗ FK, связь на уровне ' +
          'приложения), связи с результатами поиска (легаси). Детали — DATA_MODEL.md §2.',
        basis: 'app/research_models.py' },
      { file: '11-er-claims-evidence.mmd', title: 'ER: Claims & Evidence',
        desc: 'Утверждения и доказательства, цитатная валидация (quotation обязана ' +
          'содержаться в тексте SourceDocument), поля провенанса вызова. Детали — DATA_MODEL.md §3.',
        basis: 'app/research_models.py, app/claims_service.py' },
      { file: '12-er-queue-checkpoints.mmd', title: 'ER: очередь и контрольные точки',
        desc: 'Задания, backlog с UNIQUE (root_job_id, kind, dedupe_key), независимые ' +
          'счётчики (attempt_count, technical_retries, quota_waits, provider_switches), ' +
          'чекпоинты в job.result. Детали — DATA_MODEL.md §4.',
        basis: 'app/research_models.py, app/job_states.py' },
      { file: '13-er-providers-stats.mmd', title: 'ER: провайдеры и статистика',
        desc: 'Состояния доступности (UNIQUE provider+model, групповые строки model=\'*\'), ' +
          'вызовы (success/error — честная статистика), провенанс результатов ' +
          '(UNIQUE call_id+entity_type+entity_id). Детали — DATA_MODEL.md §4.',
        basis: 'app/research_models.py' },
      { file: '14-er-manual-review.mmd', title: 'ER: ручная верификация и вложения',
        desc: 'Задачи, полная история действий (включая criterion=\'автоматическое закрытие\'), ' +
          'вложения (uploads/ вне git и веб-корня, генерируемые имена, лимит 10 МБ). Детали — DATA_MODEL.md §4.',
        basis: 'app/research_models.py, app/main.py' },
      { file: '15-er-settings-service.mmd', title: 'ER: настройки и служебные сущности',
        desc: 'app_settings (рантайм-переопределения,живают перезапуск), search_runs (легаси). ' +
          'Детали — DATA_MODEL.md §5.',
        basis: 'app/research_models.py, app/models.py' },
      { file: '16-research-pipeline.mmd', title: 'Конвейер: от запроса до подтверждённого учреждения',
        desc: 'Задание → контекст (≤4000 символов) → провайдер → import_research (discovery без ' +
          'промпт-квоты; партия ≤ MAX_RESEARCH_ITEMS обрабатывается сразу, остаток — в backlog) ' +
          '→ загрузка источников (SSRF/robots/CAPTCHA/2 МБ) → identify_candidate (точное ' +
          'совпадение) → карточка или ManualReviewTask → извлечение контактов (с происхождением; ' +
          'филиалы — раздельная ручная проверка) → события → цитатные ворота → score_claims. ' +
          'Живая приёмка конвейера отложена (лимиты провайдеров, LIVE_ACCEPTANCE_PLAN.md).',
        basis: 'app/research_runner.py, app/research_service.py, app/source_verification.py, app/claims_service.py' },
      { file: '17-provider-interaction.mmd', title: 'Codex / OpenCode / Router / Context Builder',
        desc: 'Выбор эндпоинтов (selected_endpoints), состояние доступности (cooldown, групповые ' +
          'лимиты model=\'*\'), классификация исходов, fallback, парковка WAITING_QUOTA/WAITING_PROVIDER ' +
          'вместо FAILED. Риск: формат сообщений лимитов зависит от версии CLI — список ' +
          '_QUOTA_PATTERNS дополняется по живым данным.',
        basis: 'app/provider_router.py, app/provider_state.py, app/provider_errors.py' },
      { file: '18-job-states.mmd', title: 'Состояния исследовательского задания',
        desc: 'Машина состояний. Ключевые правила: ожидание квоты НЕ расходует бюджет технических ' +
          'повторов и НЕ ведёт к FAILED из-за длительности/числа циклов; счётчики quota_waits, ' +
          'attempt_count, technical_retries независимы; состояние переживает перезапуск ' +
          '(recover_interrupted: RUNNING → QUEUED); FAILED — только исчерпанный бюджет или ' +
          'неисправимый дефект. Проверено тестами test_quota_budget.',
        basis: 'app/job_states.py, app/research_runner.py' },
      { file: '19-queue-checkpoints-recovery.mmd', title: 'Очередь, контрольные точки и восстановление',
        desc: 'Backlog с дедупликацией, независимые счётчики, перезапуск, отмена/пауза.',
        basis: 'app/research_runner.py, app/backlog.py' },
      { file: '20-sequence-job-execution.mmd', title: 'Sequence: выполнение исследовательского задания',
        desc: 'Полный цикл от POST /api/search до COMPLETED: захват, контекст, вызов провайдера ' +
          '(ProviderCall — провенанс), импорт с партией/backlog, загрузка и идентификация ' +
          'источников, события, цитатная валидация, чекпоинты, континуант. Живой прогон — ' +
          'приёмка отложена.',
        basis: 'app/main.py, app/research_runner.py, app/provenance.py' },
      { file: '21-sequence-provider-fallback.mmd', title: 'Sequence: переключение провайдеров при исчерпании лимитов',
        desc: 'Квота → fallback → парковка WAITING_QUOTA → автоматическое возобновление. Правила: ' +
          'FAILED НЕ наступает из-за ожидания; backoff с потолком retry_max + Retry-After; ' +
          'состояние переживает перезапуск. Живая проверка — приёмка отложена.',
        basis: 'app/provider_router.py, app/provider_state.py, app/research_runner.py' },
      { file: '22-claims-evidence.mmd', title: 'Формирование и верификация Claims & Evidence',
        desc: 'Ворота цитатной валидации (4 условия): quotation ∈ текст документа; subject_anchor ' +
          '≥6 символов ∈ цитата И ∈ название учреждения; locality ∈ цитата; «концерт» ∈ цитата ' +
          'И ∈ формы состоявшегося мероприятия. Ручной путь, противоречия, рейтинги (WEIGHTS). ' +
          'Строгость ворот — предмет независимого ревью (REVIEW_CHECKLIST п.19).',
        basis: 'app/claims_service.py, app/source_verification.py, app/image_research.py' },
      { file: '23-manual-review.mmd', title: 'Ручная проверка источников',
        desc: 'Недоступные источники, решения, вложения, автозакрытие при альтернативном подтверждении (семантика — REVIEW_CHECKLIST п.20).',
        basis: 'app/source_issues.py, app/main.py' },
      { file: '24-windows-deployment.mmd', title: 'Развёртывание и управление процессами в Windows',
        desc: 'BAT → start.ps1 (проверки Python/Node, venv, зависимости по хешу requirements.txt/' +
          'package-lock.json; БД: create_all + upgrade; защита от дублей по PID + принадлежности; ' +
          'порт занят посторонним — ошибка БЕЗ завершения чужого процесса) → WMI-запуск ' +
          '(Win32_Process.Create, изоляция дескрипторов) → ожидание готовности (/api/health, ' +
          'корень frontend; PID-файлы) → браузер; журналы logs/ с ротацией 5 МБ; остановка: ' +
          'taskkill /T /F только своих деревьев. Проверено вручную на тестовых портах.',
        basis: 'start.ps1, stop.ps1, *.bat; ручные проверки ACCEPTANCE_REPORT' },
      { file: '25-trust-boundaries.mmd', title: 'Границы доверия, безопасность и изоляция',
        desc: 'Доверенная/недоверенная зоны и механизмы на границах: модель → БД (JSON-схема ' +
          'Pydantic extra=forbid, rejected → охлаждение эндпоинта); веб → реестр (точное ' +
          'совпадение с ТЕКСТОМ источника); веб → утверждения (цитатные ворота); URL → сеть ' +
          '(public_url, robots.txt, redirects off); вложения (белый список расширений, 10 МБ, ' +
          'генерируемые имена); CLI-изоляция (каталог, minimal_env, песочницы codex/opencode, ' +
          'SENSITIVE_READS). Секреты: токены CLI не хранятся приложением. Честная оценка: ' +
          'промпт/cwd — НЕ граница безопасности. Требования до публичной интеграции — REVIEW_CHECKLIST п.22.',
        basis: 'SECURITY.md, app/isolation.py, app/source_verification.py' },
      { file: '26-dfd.mmd', title: 'Схема потоков данных (DFD, уровень 1)',
        desc: 'Процессы: P0 конфигурация/настройки; P1 приём заданий и очередь; P2 маршрутизация ' +
          'и вызов провайдеров; P3 загрузка/верификация источников; P4 Claims & Evidence и ' +
          'рейтинг; P5 ручная верификация и вложения; P6 реестр/интерфейс/экспорт. Хранилища: ' +
          'D1 очередь (research_jobs, research_backlog, candidate_job_links); D2 реестр ' +
          '(institutions, contacts, sources, instruments); D3 кандидаты и доказательства ' +
          '(institution_candidates, source_documents, claims, evidence, claim_evidence, ' +
          'source_assessments/attempts); D4 провайдеры и провенанс (provider_states, ' +
          'provider_calls, result_provenance); D5 app_settings; D6 вложения (review_attachments ' +
          '+ uploads/); D7 журналы (logs/, run/).',
        basis: 'модули app/ и эндпоинты main.py' },
    ],
  },
];

// ---------------------------------------------------------------- utilities

function stripBom(s) { return s.charCodeAt(0) === 0xFEFF ? s.slice(1) : s; }
function readJson(p) { return JSON.parse(stripBom(fs.readFileSync(p, 'utf8'))); }
function esc(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
function stem(file) { return file.replace(/\.mmd$/, ''); }

function detectBrowser() {
  const fromEnv = process.env.CONCERT_SCOUT_ATLAS_BROWSER || process.env.PUPPETEER_EXECUTABLE_PATH;
  if (fromEnv && fs.existsSync(fromEnv)) return fromEnv;
  let cfg = {};
  try { cfg = readJson(PUP_CFG); } catch { /* конфиг опционален */ }
  if (cfg.executablePath && fs.existsSync(cfg.executablePath)) return cfg.executablePath;
  const la = process.env.LOCALAPPDATA || '';
  const candidates = [
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
    la && path.join(la, 'Google\\Chrome\\Application\\chrome.exe'),
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
    '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser',
  ].filter(Boolean);
  for (const c of candidates) if (fs.existsSync(c)) return c;
  return undefined;
}

function parseViewBox(svgText) {
  const m = svgText.match(/viewBox="([-\d.\s]+)"/);
  if (!m) return null;
  const parts = m[1].trim().split(/\s+/).map(Number);
  if (parts.length !== 4 || !isFinite(parts[2]) || !isFinite(parts[3]) || parts[2] <= 0 || parts[3] <= 0) return null;
  return { x: parts[0], y: parts[1], w: parts[2], h: parts[3] };
}

// ---------------------------------------------------------------- paper выбор

function scaleForPaper(key, vbW, vbH) {
  const p = PAPER[key];
  const availW = (p.w - 2 * PAD_SIDE) * PX_PER_MM;
  const availH = (p.h - PAD_TOP - PAD_BOTTOM - CHROME_MM) * PX_PER_MM;
  return Math.min(availW / vbW, availH / vbH);
}

function choosePaper(vbW, vbH) {
  const wantLandscape = vbW > vbH * 1.15;
  const order = wantLandscape
    ? ['A4L', 'A3L', 'A4P', 'A3P']
    : ['A4P', 'A3P', 'A4L', 'A3L'];
  for (const key of order) {
    const scale = scaleForPaper(key, vbW, vbH);
    if (scale >= MIN_SCALE) {
      return { key, ...PAPER[key], scale, fits: true };
    }
  }
  let bestKey = 'A3L', bestScale = -1;
  for (const key of Object.keys(PAPER)) {
    const s = scaleForPaper(key, vbW, vbH);
    if (s > bestScale) { bestScale = s; bestKey = key; }
  }
  return { key: bestKey, ...PAPER[bestKey], scale: bestScale, fits: false };
}

// ---------------------------------------------------------------- рендеринг

function renderAll() {
  if (!fs.existsSync(MMDC)) {
    throw new Error('mermaid-cli не установлен: ' + MMDC + '\nВыполните: cd tools/atlas && npm install');
  }
  const browser = detectBrowser();
  if (!browser) {
    console.warn('ПРЕДУПРЕЖДЕНИЕ: браузер не обнаружен. Установите CONCERT_SCOUT_ATLAS_BROWSER ' +
      'или установите Chrome/Edge. Попытка продолжить со стандартным путём puppeteer.');
  }
  // Рантайм-конфиг puppeteer для mmdc (executablePath детектируется; в репозитории
  // абсолютных путей нет — в puppeteer-config.json хранятся только args).
  const committedCfg = (() => { try { return readJson(PUP_CFG); } catch { return {}; } })();
  const runtimeCfg = { args: committedCfg.args || [] };
  if (browser) runtimeCfg.executablePath = browser;
  const runtimeCfgPath = path.join(os.tmpdir(), `atlas-puppeteer-${process.pid}.json`);
  fs.writeFileSync(runtimeCfgPath, JSON.stringify(runtimeCfg));

  const results = [];
  const warnings = [];
  try {
    for (const sec of SECTIONS) {
      const theme = path.join(TOOLS, sec.theme);
      if (!fs.existsSync(theme)) throw new Error('Нет файла темы: ' + theme);
      const themeMtime = fs.statSync(theme).mtimeMs;
      for (const it of sec.items) {
        const src = path.join(ATLAS, 'diagrams', sec.id, 'source', it.file);
        const svg = path.join(ATLAS, 'diagrams', sec.id, 'svg', stem(it.file) + '.svg');
        const png = path.join(ATLAS, 'diagrams', sec.id, 'png', stem(it.file) + '.png');
        if (!fs.existsSync(src)) throw new Error('Нет исходника: ' + src);
        const srcMtime = fs.statSync(src).mtimeMs;
        const fresh = !FORCE &&
          fs.existsSync(svg) && fs.existsSync(png) &&
          fs.statSync(svg).mtimeMs >= Math.max(srcMtime, themeMtime) &&
          fs.statSync(png).mtimeMs >= Math.max(srcMtime, themeMtime);
        if (!fresh) {
          fs.mkdirSync(path.dirname(svg), { recursive: true });
          fs.mkdirSync(path.dirname(png), { recursive: true });
          const common = ['-i', src, '-p', runtimeCfgPath, '-c', theme, '-b', 'white'];
          try {
            execFileSync(process.execPath, [MMDC, ...common, '-o', svg], { stdio: ['ignore', 'inherit', 'inherit'] });
            execFileSync(process.execPath, [MMDC, ...common, '-o', png, '-s', '2'], { stdio: ['ignore', 'inherit', 'inherit'] });
          } catch (e) {
            throw new Error(`Рендеринг не удался: ${sec.id}/${it.file}\n${e.message}`);
          }
        }
        const svgText = fs.readFileSync(svg, 'utf8');
        if (!svgText.includes('<svg') || svgText.includes('Syntax error in text')) {
          throw new Error('SVG некорректен (ошибка парсинга mermaid): ' + svg);
        }
        const vb = parseViewBox(svgText);
        if (!vb) throw new Error('Не удалось разобрать viewBox: ' + svg);
        const paper = choosePaper(vb.w, vb.h);
        if (!paper.fits && !it.interactive) {
          const pt = BASE_FONT_PX * PT_PER_PX * paper.scale;
          warnings.push(`${sec.id}/${it.file}: кегль ≈${pt.toFixed(1)} pt < ${MIN_TEXT_PT} pt даже на ${paper.label} — требуется декомпозиция диаграммы на логические части`);
        }
        results.push({ sec, it, src, svg, png, vb, paper });
      }
      // обрезка устаревших выходов
      for (const kind of ['svg', 'png']) {
        const dir = path.join(ATLAS, 'diagrams', sec.id, kind);
        if (!fs.existsSync(dir)) continue;
        const valid = new Set(sec.items.map(it => stem(it.file) + '.' + kind));
        for (const f of fs.readdirSync(dir)) {
          if (!valid.has(f)) { fs.rmSync(path.join(dir, f), { force: true }); console.log('pruned:', kind + '/' + f); }
        }
      }
    }
  } finally {
    fs.rmSync(runtimeCfgPath, { force: true });
  }
  return { results, warnings };
}

// ---------------------------------------------------------------- HTML части PDF

const FONT = "'Segoe UI',system-ui,-apple-system,Arial,sans-serif";

function partHtml(sec, it, n, vb, paper, globalPage, totalPages) {
  const svgB64 = fs.readFileSync(path.join(ATLAS, 'diagrams', sec.id, 'svg', stem(it.file) + '.svg')).toString('base64');
  return `<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><style>
@page { size: ${paper.w}mm ${paper.h}mm; margin: 0; }
html, body { margin:0; padding:0; }
body { font-family:${FONT}; color:#1f2937; }
.part {
  width:${paper.w}mm; height:${paper.h}mm; box-sizing:border-box;
  padding:${PAD_TOP}mm ${PAD_SIDE}mm ${PAD_BOTTOM}mm ${PAD_SIDE}mm;
  display:flex; flex-direction:column;
  break-inside:avoid; page-break-inside:avoid; overflow:hidden;
}
.runhdr { flex:0 0 auto; font-size:7.5pt; color:#94a3b8; text-align:right; margin:0 0 2mm; }
.hdr { flex:0 0 auto; font-size:14pt; font-weight:700; margin:0 0 1mm; }
.sub { flex:0 0 auto; font-size:9pt; color:#64748b; margin:0 0 2mm; }
.desc { flex:0 0 auto; font-size:10pt; color:#374151; margin:0 0 3mm; }
.fig { flex:1 1 auto; min-height:0; display:flex; align-items:center; justify-content:center; }
.fig img { max-width:100%; max-height:100%; object-fit:contain; }
.cap { flex:0 0 auto; font-size:8pt; color:#6b7280; margin:3mm 0 0; }
.foot { flex:0 0 auto; font-size:8pt; color:#64748b; text-align:center; margin:2mm 0 0; border-top:1px solid #e5e7eb; padding-top:1.5mm; }
code { font-family:Consolas,monospace; font-size:8pt; background:#f1f5f9; border-radius:3px; padding:0 3px; }
</style></head><body>
<div class="part">
  <p class="runhdr">Concert Scout — архитектурный альбом · AS-IS · ревизия 0.2 (публичная редакция)</p>
  <p class="hdr">${esc(sec.label)} · ${String(n).padStart(2, '0')} · ${esc(it.title)}</p>
  <p class="sub">${esc(sec.title)}</p>
  <p class="desc">${esc(it.desc)}</p>
  <div class="fig"><img src="data:image/svg+xml;base64,${svgB64}" alt="${esc(it.title)}"></div>
  <p class="cap">Основание: <code>${esc(it.basis)}</code> · исходник: <code>diagrams/${sec.id}/source/${esc(it.file)}</code> · рендеры: <code>diagrams/${sec.id}/{svg,png}/${esc(stem(it.file))}.*</code></p>
  <p class="foot">${esc(sec.label)} · ${esc(stem(it.file))} · стр. ${globalPage} из ${totalPages}</p>
</div>
</body></html>`;
}

function frontHtml(pass, P, total, meta) {
  const pages = [];
  // 1. Титульный лист
  pages.push(`<div class="page">
  <div class="title-block">
    <div class="sys">Concert Scout</div>
    <div class="subtitle">Архитектурный альбом информационной системы<br/>AS-IS — текущая архитектура</div>
    <table class="meta-table">
      <tr><td class="k">Версия документа</td><td>0.2 (ревизия по результатам визуальной приёмки)</td></tr>
      <tr><td class="k">Дата формирования</td><td>${esc(meta.date)}</td></tr>
      <tr><td class="k">Коммит исследуемого кода приложения</td><td>${esc(meta.appCommit)} (ветка main)</td></tr>
      <tr><td class="k">Коммит архитектурной документации</td><td>${esc(meta.docCommit)} (ветка public/as-is-0.2)</td></tr>
      <tr><td class="k">Статус документа</td><td>черновик: приёмка владельцем не проведена</td></tr>
      <tr><td class="k">Владелец проекта</td><td>Kristina Slashceva (Kiris)</td></tr>
      <tr><td class="k">Репозиторий</td><td>https://github.com/kkayrite/concert-scout</td></tr>
    </table>
    <p class="note">Коммит исследуемого исходного кода приложения и коммит архитектурной документации — разные коммиты: альбом описывает состояние кода на ${esc(meta.appCommit)}, а документация изменялась отдельно.</p>
  </div>
  <p class="foot">Титульный лист · стр. 1 из ${total}</p>
</div>`);
  // 2. Оглавление и реестр диаграмм
  const tocRows = [];
  let n = 0;
  let printable = 0;
  let interactive = 0;
  for (const sec of SECTIONS) {
    tocRows.push(`<tr class="sec"><td colspan="4">${esc(sec.title)}</td></tr>`);
    for (const it of sec.items) {
      n += 1;
      if (it.interactive) {
        interactive += 1;
        tocRows.push(`<tr><td>${n}</td><td><code>${esc(stem(it.file))}</code> · ${esc(it.title)}</td><td>—</td><td>HTML/SVG (интерактивно)</td></tr>`);
        continue;
      }
      printable += 1;
      const page = pass === 'final' ? String(P + printable) : '—';
      const paperKey = SEC_PAPER[sec.id + '/' + it.file] || 'A4P';
      tocRows.push(`<tr><td>${n}</td><td><code>${esc(stem(it.file))}</code> · ${esc(it.title)}</td><td>${page}</td><td>${esc(PAPER[paperKey].label)}</td></tr>`);
    }
  }
  pages.push(`<div class="page">
  <h2>Оглавление и реестр диаграмм</h2>
  <table class="toc">
    <tr><th>№</th><th>Диаграмма</th><th>Стр.</th><th>Формат</th></tr>
    ${tocRows.join('\n    ')}
  </table>
  <p class="note">Всего диаграмм: ${n} (печатных: ${printable}; интерактивных HTML/SVG: ${interactive}). Нумерация страниц — глобальная по альбому. Формат страницы каждой диаграммы выбран автоматически по её внутренним размерам и целевому минимальному кеглю ${MIN_TEXT_PT} pt (A4/A3, портрет/альбом). Полная ER-карта всех сущностей и интерактивный просмотр — в ARCHITECTURE_ATLAS.html.</p>
  <p class="foot">Оглавление и реестр диаграмм · стр. ${pass === 'final' ? 2 : 2} из ${total}</p>
</div>`);
  // 3. Легенда и сокращения
  const legendHtml = LEGEND.map(([label, fill, stroke]) =>
    `<span class="chip"><i style="background:${fill};border:2px solid ${stroke}"></i>${esc(label)}</span>`).join('');
  const lineHtml = LINE_STYLE.map(([a, b]) => `<li><b>${esc(a)}</b> — ${esc(b)}</li>`).join('');
  const abbrevHtml = ABBREV.map(([a, b]) => `<li><b>${esc(a)}</b> — ${esc(b)}</li>`).join('');
  pages.push(`<div class="page">
  <h2>Легенда обозначений</h2>
  <p>${legendHtml}</p>
  <p class="small"><b>Статус передаётся не только цветом</b> (альбом читаем при чёрно-белой печати): тип рамки узла и тип линии связи различаются по толщине и штриху, как указано ниже; у оранжевых узлов в подписях есть текстовые пометки («ожидает приёмки», «приёмка отложена»).</p>
  <ul>${lineHtml}</ul>
  <p class="small">Зелёный присваивается только компонентам, приёмка которых не зависит от живых провайдеров и подтверждена автотестами и/или ручными проверками. Компоненты исследовательского конвейера, требующие живой приёмки, помечены оранжевым, даже если их механика покрыта автотестами.</p>
  <p class="small">Ограничения типов диаграмм: в ER-диаграммах и sequence-диаграммах окраска задаётся темой раздела (AS-IS — синяя); индивидуальная раскраска узлов там не поддерживается mermaid, статус внешности участников sequence указан в подписях и описаниях.</p>
  <h2>Перечень сокращений</h2>
  <ul>${abbrevHtml}</ul>
  <p class="foot">Легенда и сокращения · стр. ${pass === 'final' ? 3 : 3} из ${total}</p>
</div>`);
  // 4. Назначение и ограничения
  pages.push(`<div class="page">
  <h2>Назначение системы</h2>
  <p>Concert Scout — локальное однопользовательское приложение поиска некоммерческих площадок для детско-юношеских академических концертов. Исследование ведут внешние CLI (Codex, OpenCode); приложение сохраняет результаты только после валидации: кандидаты → точное совпадение с загруженным источником → карточка реестра; утверждения подтверждаются точными цитатами из источников. Единая персистентная очередь переживает перезапуски и исчерпание лимитов провайдеров.</p>
  <h2>Известные ограничения</h2>
  <ul class="small">
    <li>Живая приёмка с провайдерами отложена (лимиты Codex/OpenCode): LIVE_ACCEPTANCE_PLAN.md, 10 сценариев.Mock-тесты не являются доказательством живой интеграции.</li>
    <li>API без аутентификации и rate-limiting — сознательно для локального режима; до публичной интеграции обязателен ревью (REVIEW_CHECKLIST пп.22, 10–11).</li>
    <li>DNS-rebinding-окно между проверкой public_url и запросом не закрыто (REVIEW_CHECKLIST п.11).</li>
    <li>Поведение песочниц CLI зависит от версии; живая проверка изоляции отложена (REVIEW_CHECKLIST пп.7–8).</li>
    <li>Внешние ключи SQLite не форсируются движком по умолчанию; целостность обеспечивается приложением.</li>
    <li>Строгость цитатной валидации может давать ложноотрицательные результаты — тестовые сценарии в REVIEW_CHECKLIST п.19.</li>
    <li>Бюджет ожидания лимита: счётчики независимы, семантика цикла восстановления требует живого подтверждения (REVIEW_CHECKLIST пп.6, 21).</li>
  </ul>
  <p class="foot">Назначение и ограничения · стр. ${pass === 'final' ? 4 : 4} из ${total}</p>
</div>`);
  // 5. История изменений
  pages.push(`<div class="page">
  <h2>История изменений документа</h2>
  <ul class="small">
    <li><b>0.2 (публичная редакция) — ${esc(meta.date)}</b>: ревизия по результатам визуальной приёмки PDF. Исправлено: пагинация (каждая диаграмма — неделимая одностраничная часть, пустые страницы исключены); автоматический выбор формата и ориентации страниц (A4/A3, портрет/альбом); декомпозиция ER-диаграмм (обзор + 7 контуров) и компонентной диаграммы (обзор + 4 контура); цветовое кодирование по легенде и различимость статусов при чёрно-белой печати; разделение HTML и PDF; титульная страница, оглавление с номерами страниц, сокращения, назначение, реестр, ограничения, история изменений; колонтитулы; воспроизводимая генерация. Перспективный раздел исключён из публичной редакции по решению владельца; полная внутренняя редакция хранится локально.</li>
    <li><b>0.1 — 2026-12-10</b>: первичный альбом (внутренняя редакция).</li>
  </ul>
  <p class="note">Публичная редакция описывает только фактическое состояние кода (AS-IS). Стратегические планы и перспективные интеграции в публичный репозиторий не входят (решение владельца).</p>
  <p class="foot">История изменений документа · стр. ${pass === 'final' ? 5 : 5} из ${total}</p>
</div>`);
  return `<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><style>
@page { size: 210mm 297mm; margin: 0; }
html, body { margin:0; padding:0; }
body { font-family:${FONT}; color:#1f2937; font-size:10.5pt; line-height:1.4; }
.page {
  width:210mm; height:297mm; box-sizing:border-box;
  padding:14mm 14mm 10mm 14mm;
  page-break-after:always; break-after:page;
  display:flex; flex-direction:column;
}
.page:last-child { page-break-after:auto; break-after:auto; }
h1 { font-size:24pt; margin:0 0 4mm; }
h2 { font-size:15pt; margin:0 0 4mm; border-bottom:2px solid #1d4ed8; padding-bottom:2mm; }
.title-block { text-align:center; padding-top:52mm; flex:1 1 auto; }
.title-block .sys { font-size:32pt; font-weight:800; letter-spacing:1px; }
.title-block .subtitle { font-size:15pt; color:#334155; margin:5mm 0 12mm; }
.meta-table { margin:0 auto; border-collapse:collapse; font-size:10pt; }
.meta-table td { border:1px solid #cbd5e1; padding:1.6mm 3.5mm; text-align:left; }
.meta-table td.k { background:#f1f5f9; font-weight:600; width:62mm; }
table.toc { width:100%; border-collapse:collapse; font-size:8pt; }
table.toc td, table.toc th { border:1px solid #cbd5e1; padding:0.7mm 1.6mm; text-align:left; }
table.toc th { background:#e2e8f0; }
table.toc tr.sec td { background:#e2e8f0; font-weight:700; }
ul { margin:0 0 4mm 6mm; padding:0; }
li { margin:1mm 0; }
.chip { display:inline-flex; align-items:center; gap:2mm; margin:1mm 3mm 1mm 0; font-size:9pt; border:1px solid #cbd5e1; border-radius:999px; padding:1mm 3mm; background:#fff; }
.chip i { width:4mm; height:4mm; border-radius:1mm; display:inline-block; }
.note { font-size:8.5pt; color:#64748b; }
.small { font-size:9pt; }
code { font-family:Consolas,monospace; font-size:8pt; background:#f1f5f9; border-radius:3px; padding:0 2px; }
.foot { flex:0 0 auto; font-size:8pt; color:#64748b; text-align:center; margin:3mm 0 0; border-top:1px solid #e5e7eb; padding-top:1.5mm; }
</style></head><body>
${pages.join('\n')}
</body></html>`;
}

// Карты выбранных бумаг для оглавления (заполняется после renderAll)
const SEC_PAPER = {};

// ---------------------------------------------------------------- PDF сборка

async function renderHtmlToPdf(browser, html) {
  const page = await browser.newPage();
  page.setDefaultTimeout(180000);
  try {
    await page.setContent(html, { waitUntil: 'load' });
    await page.emulateMediaType('print');
    return await page.pdf({
      preferCSSPageSize: true,
      printBackground: true,
      displayHeaderFooter: false,
      margin: { top: '0mm', right: '0mm', bottom: '0mm', left: '0mm' },
    });
  } finally {
    await page.close();
  }
}

async function buildPdf(results, meta) {
  const puppeteer = (await import('puppeteer')).default;
  const browserPath = detectBrowser();
  const browser = await puppeteer.launch({
    headless: 'shell',
    ...(browserPath ? { executablePath: browserPath } : {}),
    args: (() => { try { return readJson(PUP_CFG).args || []; } catch { return []; } })(),
  });
  try {
    // В PDF попадают только печатные диаграммы (interactive — артефакты
    // HTML/SVG для интерактивного просмотра, см. 08-er-overview).
    const printable = results.filter(r => !r.it.interactive);
    const N = printable.length;
    // Проход 1: подсчёт вводных страниц (номера диаграмм — заглушки).
    const skeletonBytes = await renderHtmlToPdf(browser, frontHtml('skeleton', 0, 0, meta));
    const skeletonDoc = await PDFDocument.load(skeletonBytes);
    const P = skeletonDoc.getPageCount();
    const total = P + N;
    // Проход 2: вводные страницы с реальными номерами.
    const frontBytes = await renderHtmlToPdf(browser, frontHtml('final', P, total, meta));
    const frontDoc = await PDFDocument.load(frontBytes);
    if (frontDoc.getPageCount() !== P) {
      console.warn(`ПРЕДУПРЕЖДЕНИЕ: число вводных страниц изменилось между проходами (${P} → ${frontDoc.getPageCount()}); номера в оглавлении могут сместиться.`);
    }
    // Части диаграмм: каждая — отдельный одностраничный PDF своего формата.
    const partBytesList = [];
    let n = 0;
    for (const r of printable) {
      n += 1;
      const html = partHtml(r.sec, r.it, n, r.vb, r.paper, P + n, total);
      partBytesList.push(await renderHtmlToPdf(browser, html));
    }
    // Сборка единого документа (размеры страниц сохраняются).
    const merged = await PDFDocument.create();
    for (const bytes of [frontBytes, ...partBytesList]) {
      const doc = await PDFDocument.load(bytes);
      const pages = await merged.copyPages(doc, doc.getPageIndices());
      pages.forEach(p => merged.addPage(p));
    }
    merged.setTitle('Concert Scout — Архитектурный альбом AS-IS (ревизия 0.2, публичная редакция)');
    merged.setAuthor('Kristina Slashceva (Kiris)');
    merged.setSubject('Архитектурный альбом информационной системы Concert Scout');
    merged.setCreator('tools/atlas/generate.mjs');
    return { bytes: await merged.save(), P, total };
  } finally {
    await browser.close();
  }
}

// ---------------------------------------------------------------- HTML альбом

function buildHtml(results, meta) {
  const byId = {};
  for (const r of results) (byId[r.sec.id] ||= []).push(r);
  const partsHtml = [];
  const tocHtml = [];
  for (const sec of SECTIONS) {
    const items = byId[sec.id] || [];
    tocHtml.push(`<div class="toc-group"><strong>${esc(sec.title)}</strong><ul>` +
      items.map(r => `<li><a href="#${sec.id}-${stem(r.it.file)}">${esc(stem(r.it.file))} · ${esc(r.it.title)}</a></li>`).join('') +
      '</ul></div>');
    const figs = items.map(r => {
      const svgB64 = fs.readFileSync(r.svg).toString('base64');
      const anchor = `${sec.id}-${stem(r.it.file)}`;
      return `<figure class="diagram" id="${anchor}">
  <h3>${esc(stem(r.it.file))} · ${esc(r.it.title)}</h3>
  <p class="desc">${esc(r.it.desc)}</p>
  <div class="imgwrap"><img src="data:image/svg+xml;base64,${svgB64}" alt="${esc(r.it.title)}"></div>
  <p class="meta">Основание: <code>${esc(r.it.basis)}</code> · исходник: <code>diagrams/${sec.id}/source/${esc(r.it.file)}</code> · рендеры: <code>diagrams/${sec.id}/{svg,png}/${esc(stem(r.it.file))}.*</code> · ${r.it.interactive ? 'интерактивный артефакт HTML/SVG (в PDF не входит — см. примечание)' : 'формат печати: ' + esc(r.paper.label)}</p>
</figure>`;
    }).join('\n');
    partsHtml.push(`<section class="part" id="${sec.id}"><h2>${esc(sec.title)}</h2><p class="intro">${esc(sec.intro)}</p>${figs}</section>`);
  }
  const legendHtml = LEGEND.map(([label, fill, stroke]) =>
    `<span class="chip"><i style="background:${fill};border:2px solid ${stroke}"></i>${esc(label)}</span>`).join('');
  const lineHtml = LINE_STYLE.map(([a, b]) => `<li><b>${esc(a)}</b> — ${esc(b)}</li>`).join('');
  const abbrevHtml = ABBREV.map(([a, b]) => `<li><b>${esc(a)}</b> — ${esc(b)}</li>`).join('');
  const html = `<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Concert Scout — Архитектурный альбом AS-IS (публичная редакция)</title>
<style>
:root { --ink:#1f2937; --muted:#6b7280; --line:#e5e7eb; --bg:#f8fafc; --card:#ffffff; --accent:#1d4ed8; }
* { box-sizing:border-box; }
body { margin:0; font-family:"Segoe UI",system-ui,-apple-system,Arial,sans-serif; color:var(--ink); background:var(--bg); line-height:1.45; }
header { background:#0f172a; color:#f8fafc; padding:24px 32px; }
header h1 { margin:0 0 6px; font-size:24px; }
header p { margin:0 0 12px; color:#cbd5e1; font-size:13px; }
.legend { display:flex; flex-wrap:wrap; gap:6px; }
.chip { display:inline-flex; align-items:center; gap:6px; font-size:12px; background:#1e293b; border:1px solid #334155; border-radius:999px; padding:3px 9px; color:#e2e8f0; }
.chip i { width:12px; height:12px; border-radius:3px; border:2px solid; display:inline-block; }
nav.toc { position:sticky; top:0; z-index:50; background:var(--card); border-bottom:1px solid var(--line); padding:8px 32px; display:flex; gap:24px; flex-wrap:wrap; }
.toc-group ul { margin:4px 0 0; padding-left:16px; columns:2; column-gap:32px; }
.toc-group li { font-size:12px; margin:2px 0; break-inside:avoid; }
.toc a { color:var(--accent); text-decoration:none; }
main { padding:20px 32px 56px; max-width:1500px; margin:0 auto; }
.part > h2 { font-size:20px; border-bottom:2px solid var(--accent); padding-bottom:6px; margin-top:32px; }
.intro { color:var(--muted); font-size:13px; max-width:1100px; }
figure.diagram { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px 18px; margin:20px 0; }
figure.diagram h3 { margin:0 0 6px; font-size:15px; }
figure.diagram .desc { margin:0 0 10px; color:var(--muted); font-size:12.5px; max-width:1100px; }
.imgwrap { display:flex; justify-content:center; overflow:auto; border:1px solid var(--line); border-radius:8px; background:#fff; cursor:zoom-in; }
.imgwrap img { display:block; max-width:100%; height:auto; margin:0 auto; }
figure.diagram .meta { margin:8px 0 0; color:var(--muted); font-size:11.5px; }
code { background:#f1f5f9; border-radius:4px; padding:1px 5px; font-size:11.5px; }
.hint { font-size:12px; color:var(--muted); margin:6px 0 0; }
.info { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 18px; margin:18px 0; }
.info h2 { margin:0 0 8px; font-size:16px; border:none; }
.info ul { margin:0 0 8px 6mm; padding:0; font-size:12.5px; }
#lightbox { position:fixed; inset:0; background:rgba(15,23,42,.92); display:none; z-index:100; }
#lightbox.open { display:flex; flex-direction:column; }
#lb-bar { display:flex; gap:8px; align-items:center; padding:10px 16px; color:#e2e8f0; font-size:13px; }
#lb-bar button { background:#1e293b; color:#e2e8f0; border:1px solid #475569; border-radius:6px; padding:4px 12px; cursor:pointer; font-size:13px; }
#lb-title { margin-right:auto; }
#lb-stage { flex:1; overflow:auto; display:flex; }
#lb-stage img { margin:auto; transform-origin:top center; }
@media print {
  nav.toc, #lightbox, .hint, .screen-only { display:none !important; }
  header { background:#0f172a !important; -webkit-print-color-adjust:exact; print-color-adjust:exact; }
  .chip, figure.diagram, .info { -webkit-print-color-adjust:exact; print-color-adjust:exact; }
  @page { margin: 12mm 10mm; }
  section.part { page-break-before: always; }
  section.part:first-of-type { page-break-before: avoid; }
  figure.diagram { page-break-before: always; page-break-inside: avoid; border:none; margin:0; padding:6px 0; }
  .imgwrap { overflow:hidden; border:none; }
  .imgwrap img { max-width:100%; max-height:230mm; width:auto; height:auto; }
  body { background:#fff; }
}
</style>
</head>
<body>
<header>
  <h1>Concert Scout — Архитектурный альбом</h1>
  <p>AS-IS — фактическая архитектура по исходному коду (коммит ${esc(meta.appCommit)}). Публичная редакция: AS-IS только; перспективные материалы исключены по решению владельца (внутренняя редакция хранится локально). Версия 0.2 · ${esc(meta.date)} · владелец: Kristina Slashceva (Kiris) · репозиторий: https://github.com/kkayrite/concert-scout</p>
  <div class="legend">${legendHtml}</div>
  <p class="hint screen-only">Стили линий: ${LINE_STYLE.map(([a]) => a).join('; ')}. Клик по диаграмме — увеличенный просмотр (Esc — закрыть). Печатная версия: ARCHITECTURE_ATLAS.pdf — самостоятельный документ (форматы страниц A4/A3 подбираются автоматически, номера страниц и названия разделов в колонтитулах).</p>
</header>
<nav class="toc">${tocHtml.join('')}</nav>
<main>
<div class="info screen-only">
  <h2>Сокращения</h2>
  <ul>${abbrevHtml}</ul>
</div>
${partsHtml.join('\n')}
<p class="hint">Актуализация: исходники — <code>docs/architecture/diagrams/*/source/*.mmd</code>; перендреринг — <code>node tools/atlas/generate.mjs</code> (полная перегенерация — <code>--force</code>). Печатная версия собирается тем же скриптом.</p>
</main>
<div id="lightbox">
  <div id="lb-bar">
    <span id="lb-title"></span>
    <button id="lb-out" title="Уменьшить">−</button>
    <button id="lb-in" title="Увеличить">+</button>
    <button id="lb-reset">1:1</button>
    <button id="lb-fit">По ширине</button>
    <button id="lb-close">Закрыть (Esc)</button>
  </div>
  <div id="lb-stage"><img id="lb-img" alt=""></div>
</div>
<script>
(function(){
  var lb=document.getElementById('lightbox'),img=document.getElementById('lb-img'),
      title=document.getElementById('lb-title'),scale=1;
  function apply(){img.style.transform='scale('+scale+')';}
  document.querySelectorAll('.imgwrap').forEach(function(w){
    w.addEventListener('click',function(){
      var im=w.querySelector('img');
      img.src=im.src;title.textContent=im.alt||'Диаграмма';scale=1;lb.classList.add('open');apply();
    });
  });
  document.getElementById('lb-close').onclick=function(){lb.classList.remove('open');};
  lb.addEventListener('click',function(e){if(e.target===lb||e.target.id==='lb-stage')lb.classList.remove('open');});
  document.getElementById('lb-in').onclick=function(){scale=Math.min(8,scale*1.25);apply();};
  document.getElementById('lb-out').onclick=function(){scale=Math.max(0.2,scale/1.25);apply();};
  document.getElementById('lb-reset').onclick=function(){scale=1;apply();};
  document.getElementById('lb-fit').onclick=function(){
    var stage=document.getElementById('lb-stage');
    var nat=img.naturalWidth||1200;
    scale=(stage.clientWidth*0.98)/nat;apply();
  };
  document.addEventListener('keydown',function(e){if(e.key==='Escape')lb.classList.remove('open');});
})();
</script>
</body>
</html>
`;
  const out = path.join(ATLAS, 'ARCHITECTURE_ATLAS.html');
  fs.writeFileSync(out, html, 'utf8');
  return out;
}

// ---------------------------------------------------------------- main

const META = {
  date: new Date().toISOString().slice(0, 10),
  appCommit: '473c563',
  docCommit: (() => {
    try {
      return execFileSync('git', ['-C', ROOT, 'rev-parse', '--short', 'HEAD'], { stdio: ['ignore', 'pipe', 'ignore'] })
        .toString().trim();
    } catch { return 'unknown'; }
  })(),
};

try {
  const { results, warnings } = renderAll();
  if (warnings.length) {
    console.warn('ПРЕДУПРЕЖДЕНИЯ (кегль ниже целевого — требуется декомпозиция):\n' + warnings.join('\n'));
  }
  for (const r of results) SEC_PAPER[r.sec.id + '/' + r.it.file] = r.paper.key;

  const pdfPath = path.join(ATLAS, 'ARCHITECTURE_ATLAS.pdf');
  const { bytes, P, total } = await buildPdf(results, META);
  fs.writeFileSync(pdfPath, bytes);
  // Валидация PDF
  const check = await PDFDocument.load(fs.readFileSync(pdfPath));
  if (check.getPageCount() !== total) {
    throw new Error(`Несовпадение числа страниц PDF: ${check.getPageCount()} != ${total}`);
  }
  const head = fs.readFileSync(pdfPath).subarray(0, 5).toString('latin1');
  if (head !== '%PDF-') throw new Error('Файл PDF не начинается с магии %PDF-');

  const htmlPath = buildHtml(results, META);
  // Валидация HTML
  const htmlText = fs.readFileSync(htmlPath, 'utf8');
  const figCount = (htmlText.match(/<figure class="diagram"/g) || []).length;
  if (figCount !== results.length) {
    throw new Error(`Несовпадение числа figure в HTML: ${figCount} != ${results.length}`);
  }
  if (htmlText.includes('Syntax error in text')) throw new Error('В HTML попал маркер ошибки mermaid');

  const printable = results.filter(r => !r.it.interactive);
  const fmts = {};
  for (const r of printable) fmts[r.paper.label] = (fmts[r.paper.label] || 0) + 1;
  console.log(`Диаграмм всего: ${results.length} (печатных: ${printable.length}) · вводных страниц: ${P} · итого страниц PDF: ${total}`);
  console.log(`Форматы страниц: ${Object.entries(fmts).map(([k, v]) => `${k} — ${v}`).join('; ')}`);
  console.log(`PDF: ${pdfPath} (${(fs.statSync(pdfPath).size / 1024).toFixed(0)} КБ)`);
  console.log(`HTML: ${htmlPath} (${(fs.statSync(htmlPath).size / 1024 / 1024).toFixed(2)} МБ)`);
  console.log('Альбом собран успешно.');
} catch (err) {
  console.error('ОШИБКА генерации альбома: ' + (err && err.message ? err.message : err));
  process.exit(1);
}
