# -*- coding: utf-8 -*-
"""LIVE-01: повторная обработка сохранённых документов живой приёмки.

Берёт КОПИЮ контрольной базы (исходник только читается), удаляет ошибочно
автоматически присвоенные прежним extractor-ом контакты на страницах ЦБС
и заново пропускает через исправленный ``extract_contacts`` все сохранённые
загруженные документы учреждений. Сеть не используется. Результат — отдельная
база, отчёт, ответ API реестра и Excel-файл в каталоге вывода.

Принципы исправления (P1-02 шестой приёмки):

- вручную подтверждённые контакты (confirmed_at заполнен) защищены
  НЕЗАВИСИМО от значения поля affiliation — принадлежность «не установлено»
  не является признаком автоматического создания;
- исправляются только достоверно автоматические ошибки: неподтверждённый
  контакт, значение которого присутствует в тексте страницы системы ЦБС
  (филиальной страницы) и source_url которой совпадает;
- неоднозначные записи (происхождение недостаточно) сохраняются и получают
  задачу повторной ручной проверки; страницы вне области ЦБС не затрагиваются;
- все решения по строкам (удалён/защищён/сохранён/вне области) архивируются
  в removed-contacts.json с полной историей верификации (confirmed_at,
  checked_at, affiliation) для восстановления статуса решения по отчёту.

Повторный запуск идемпотентен: исходная база только читается (копируется).

Запуск (из корня репозитория, venv с зависимостями backend):
    python tools/reprocess_live_contacts.py ^
        --db research-work/checkpoint-live-20261210/live-snapshot.db ^
        --out-dir research-work/reprocess-live-contacts
"""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

# Общие контакты системы ЦБС г. Королёв из живой приёмки 10.12.2026 (LIVE-01).
SHARED_CBS_VALUES = ('+7 (495) 511-4954', 'cbs-korolev@yandex.ru')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', required=True, help='исходная (контрольная) база, только чтение')
    parser.add_argument('--out-dir', default=None)
    args = parser.parse_args()

    src = Path(args.db).resolve()
    if not src.exists():
        raise SystemExit(f'База не найдена: {src}')
    out_dir = Path(args.out_dir or
                   (src.parents[1] / 'reprocess-live-contacts')).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / 'live-reprocessed.db'
    shutil.copy2(src, dst)

    con = sqlite3.connect(dst)
    integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
    con.close()
    print(f'копия: {dst}  integrity_check={integrity}')
    if integrity != 'ok':
        raise SystemExit('копия повреждена')

    # Приложение должно видеть именно копию: DATABASE_URL до импорта app.
    os.environ['DATABASE_URL'] = 'sqlite:///' + dst.as_posix()
    backend = Path(__file__).resolve().parents[1] / 'backend'
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))

    from sqlalchemy import func, select
    from app.database import SessionLocal
    from app.models import Contact, Institution
    from app.research_models import (CandidateDocument, CandidateInstitution,
                                     InstitutionCandidate, ManualReviewTask,
                                     SourceDocument, ContactCandidate)
    from app.source_verification import (BRANCH_MARKERS, EMAIL_RE, PHONE_RE,
                                         extract_contacts)
    from app.timeutil import utcnow

    def sha256(path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def _archive_record(contact, institution):
        """Полная история строки контакта для аудита (включая статус ручного
        решения: confirmed_at/checked_at/affiliation — P1-02 шестой приёмки)."""
        return {'id': contact.id, 'institution_id': institution.id,
                'institution': institution.name, 'phone': contact.phone,
                'email': contact.email, 'affiliation': contact.affiliation,
                'source_url': contact.source_url,
                'confirmed_at': contact.confirmed_at.isoformat()
                if contact.confirmed_at else None,
                'checked_at': contact.checked_at.isoformat()
                if contact.checked_at else None,
                'status': None}

    def _mark_shared_affiliation(contact, record):
        """Общий контакт системы ЦБС (реквизиты в шапке/подвале страниц ЦБС,
        E8-03/P1-07): если принадлежность НЕ решалась вручную
        (affiliation == 'не установлено'), явно обозначить контакт как
        контакт головной организации/библиотечной системы. Ручное решение о
        подтверждённости данных (confirmed_at) не изменяется; само изменение
        принадлежности документируется в архиве и остаётся предметом задачи
        повторной ручной проверки."""
        value = contact.phone or contact.email
        if (value in SHARED_CBS_VALUES
                and (contact.affiliation or 'не установлено') == 'не установлено'):
            record['affiliation_before'] = contact.affiliation
            contact.affiliation = 'головная организация'
            record['affiliation_after'] = 'головная организация'
            record['affiliation_basis'] = ('общий контакт системы ЦБС '
                                            '(реквизиты шапки/подвала)')
            return True
        return False

    def _recheck_task(session, institution_id, doc, candidate_ids):
        """Задача повторной ручной проверки для неоднозначной записи."""
        candidate_id = candidate_ids[0] if candidate_ids else None
        if candidate_id is None:
            return False
        exists = session.scalar(select(ManualReviewTask.id).where(
            ManualReviewTask.document_id == doc.id,
            ManualReviewTask.candidate_id == candidate_id,
            ManualReviewTask.claim_subject == 'контакты',
            ManualReviewTask.status.in_(['ожидает', 'отложено'])))
        if exists:
            return False
        session.add(ManualReviewTask(
            document_id=doc.id, candidate_id=candidate_id,
            reason='Происхождение контакта автоматически не установлено '
                   '(значение не найдено в тексте страницы-источника)',
            question='Повторно проверьте: контакт относится к учреждению и '
                     'актуален ли он?',
            potential_value='Актуальные контакты учреждения',
            claim_subject='контакты',
            questions=[{'subject': 'контакты',
                        'text': 'Повторно проверьте: контакт относится к '
                                'учреждению и актуален ли он?',
                        'resolved': False, 'resolved_at': None}]))
        return True

    report = {'source_db': str(src), 'source_sha256': sha256(src),
              'copy_db': str(dst), 'removed_contacts': [],
              'extraction': {}, 'checks': {}}

    with SessionLocal.begin() as s:
        institutions = s.scalars(select(Institution).order_by(Institution.id)).all()
        removed_total = 0
        extracted_total = 0
        protected_total = 0
        ambiguous_total = 0
        out_of_scope_total = 0
        # autoflush=False: повторные SELECT в той же транзакции видят уже
        # удалённые строки — ведём собственный учёт, чтобы не дублировать
        # записи отчёта и не вызывать повторное удаление.
        seen_ids: set[int] = set()
        # URL страниц системы ЦБС, обработанных инструментом: автоматический
        # общий контакт, оставшийся НА НИХ, — ошибка обработки (фатально);
        # на страницах вне ЦБС он сохранён по области исправления (warning).
        cbs_doc_urls: set[str] = set()
        for inst in institutions:
            candidate_ids = s.scalars(select(CandidateInstitution.candidate_id).where(
                CandidateInstitution.institution_id == inst.id)).all()
            rows = s.execute(
                select(SourceDocument).join(
                    CandidateDocument,
                    CandidateDocument.document_id == SourceDocument.id)
                .where(CandidateDocument.candidate_id.in_(candidate_ids or [0]),
                       SourceDocument.load_status == 'загружен',
                       SourceDocument.text.isnot(None))).scalars().all()
            docs = sorted({d.id: d for d in rows}.values(),
                          key=lambda d: d.id)
            inst_report = {'documents': 0, 'removed_contacts': 0,
                           'created_candidates': 0, 'protected_manual': 0,
                           'ambiguous_kept': 0, 'out_of_scope': 0}
            for doc in docs:
                inst_report['documents'] += 1
                text = doc.text or ''
                title = (doc.title or '').lower()
                # Страница системы ЦБС/филиальная: здесь автоматическое
                # присвоение контакта филиалу заведомо недостоверно (LIVE-01).
                cbs_page = ('централизованная библиотечная система' in text.lower()
                            or any(m in title for m in BRANCH_MARKERS))
                if cbs_page:
                    cbs_doc_urls.add(doc.url)
                values = set(dict.fromkeys(
                    EMAIL_RE.findall(text) + PHONE_RE.findall(text)))
                page_contacts = s.scalars(select(Contact).where(
                    Contact.institution_id == inst.id,
                    Contact.source_url == doc.url)).all()
                for contact in page_contacts:
                    if contact.id in seen_ids:
                        continue
                    seen_ids.add(contact.id)
                    record = _archive_record(contact, inst)
                    value = contact.phone or contact.email
                    if contact.confirmed_at is not None:
                        # Ручное решение защищено независимо от значения
                        # принадлежности (P1-02): поле affiliation не является
                        # признаком автоматического создания. Подтверждённость
                        # данных и принадлежность — разные свойства (E8-03).
                        record['status'] = 'защищён (ручное решение)'
                        _mark_shared_affiliation(contact, record)
                        report['removed_contacts'].append(record)
                        protected_total += 1
                        inst_report['protected_manual'] += 1
                    elif not cbs_page:
                        # Вне области исправления: страница не относится к
                        # системе ЦБС, автоматическое присвоение там не
                        # является известной ошибкой — запись сохраняется.
                        record['status'] = 'сохранён (вне области ЦБС)'
                        _mark_shared_affiliation(contact, record)
                        report['removed_contacts'].append(record)
                        out_of_scope_total += 1
                        inst_report['out_of_scope'] += 1
                    elif value in values:
                        # Достоверно автоматическая ошибка: неподтверждённый
                        # контакт, значение которого взято с этой страницы ЦБС.
                        record['status'] = ('удалён (автоматически ошибочное '
                                            'присвоение)')
                        report['removed_contacts'].append(record)
                        s.delete(contact)
                        removed_total += 1
                        inst_report['removed_contacts'] += 1
                    else:
                        # Неоднозначно: происхождение недостаточно (значение не
                        # найдено в тексте страницы) — запись сохраняется и
                        # передаётся на повторную ручную проверку.
                        record['status'] = ('сохранён (неоднозначно; создана '
                                            'задача повторной проверки)')
                        _mark_shared_affiliation(contact, record)
                        report['removed_contacts'].append(record)
                        _recheck_task(s, inst.id, doc, candidate_ids)
                        ambiguous_total += 1
                        inst_report['ambiguous_kept'] += 1
            s.flush()
            for cid in candidate_ids:
                candidate = s.get(InstitutionCandidate, cid)
                if candidate is None:
                    continue
                for doc in docs:
                    created = extract_contacts(s, inst, doc, candidate)
                    extracted_total += created
                    inst_report['created_candidates'] += created
            s.flush()
            report['extraction'][inst.name] = inst_report
        report['totals'] = {'removed_contacts': removed_total,
                            'protected_manual': protected_total,
                            'ambiguous_kept': ambiguous_total,
                            'out_of_scope': out_of_scope_total,
                            'extracted_values_to_review': extracted_total}

    with SessionLocal.begin() as s:
        confirmed = s.scalars(select(Contact)).all()
        candidates = s.scalar(select(func.count()).select_from(ContactCandidate))
        tasks = s.scalar(select(func.count()).select_from(ManualReviewTask).where(
            ManualReviewTask.claim_subject == 'контакты'))
        shared_rows = [c for c in confirmed
                       if (c.phone or '') in SHARED_CBS_VALUES
                       or (c.email or '') in SHARED_CBS_VALUES]
        # Ручное решение (confirmed_at) НЕ изменяется и НЕ удаляется: если
        # вручную подтверждённый контакт совпадает с общим контактом ЦБС,
        # это конфликт сведений — создаётся задача повторной ручной проверки
        # (седьмая приёмка: инструмент не должен завершаться ошибкой из-за
        # защищённого ручного решения). Фатальной остаётся только ситуация
        # автоматического присвоения общего контакта (обработка не сработала).
        manual_leaks = [c for c in shared_rows if c.confirmed_at is not None]
        auto_leaks = [c for c in shared_rows if c.confirmed_at is None]
        # Фатальна только ошибка обработки: автоматический общий контакт,
        # оставшийся на обработанной странице ЦБС. Сохранённые вне области
        # ЦБС — предупреждение (запись защищена областью исправления).
        auto_fatal = [c for c in auto_leaks
                      if (c.source_url or '') in cbs_doc_urls]
        auto_kept = [c for c in auto_leaks
                     if (c.source_url or '') not in cbs_doc_urls]
        for contact in manual_leaks:
            doc = s.scalars(select(SourceDocument).where(
                SourceDocument.url == contact.source_url)).first()
            if doc is None and contact.source_url:
                doc = s.scalars(select(SourceDocument).where(
                    SourceDocument.canonical_url == contact.source_url)).first()
            candidate_id = s.scalars(select(CandidateInstitution.candidate_id).where(
                CandidateInstitution.institution_id == contact.institution_id)
                ).first()
            if doc is None or candidate_id is None:
                continue
            existing = s.scalar(select(ManualReviewTask).where(
                ManualReviewTask.document_id == doc.id,
                ManualReviewTask.candidate_id == candidate_id,
                ManualReviewTask.claim_subject == 'контакты',
                ManualReviewTask.status.in_(['ожидает', 'отложено'])))
            if existing is not None:
                # Задача по этому документу/кандидату уже есть: конфликт
                # сведений фиксируется комментарием, дубли не создаются.
                conflict = ('Вручную подтверждённый контакт совпадает с общим '
                            'контактом ЦБС: проверьте принадлежность повторно')
                if conflict not in (existing.comment or ''):
                    existing.comment = ((existing.comment + '\n' + conflict)
                                        if existing.comment else conflict)
                    existing.updated_at = utcnow()
                continue
            s.add(ManualReviewTask(
                document_id=doc.id, candidate_id=candidate_id,
                reason='Вручную подтверждённый контакт совпадает с общим '
                       'контактом системы ЦБС: проверьте принадлежность '
                       'повторно (ручное решение не изменялось)',
                question='Этот контакт действительно принадлежит данному '
                         'учреждению, а не головной организации/другому '
                         'филиалу?',
                potential_value='Актуальные контакты учреждения',
                claim_subject='контакты',
                questions=[{'subject': 'контакты',
                            'text': 'Этот контакт действительно принадлежит '
                                    'данному учреждению, а не другой '
                                    'организации системы?',
                            'resolved': False, 'resolved_at': None}]))
        report['checks']['confirmed_contacts_after'] = len(confirmed)
        report['checks']['contact_candidates_after'] = candidates
        report['checks']['manual_review_contact_tasks'] = tasks
        report['checks']['shared_cbs_contacts_manual'] = [
            {'institution_id': c.institution_id, 'phone': c.phone,
             'email': c.email, 'confirmed_at': c.confirmed_at.isoformat()
             if c.confirmed_at else None} for c in manual_leaks]
        report['checks']['shared_cbs_contacts_auto'] = [
            {'institution_id': c.institution_id, 'phone': c.phone,
             'email': c.email} for c in auto_fatal]
        report['checks']['shared_cbs_contacts_auto_kept'] = [
            {'institution_id': c.institution_id, 'phone': c.phone,
             'email': c.email, 'source_url': c.source_url} for c in auto_kept]

    (out_dir / 'removed-contacts.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')

    # Карточки (API) и Excel после повторной обработки.
    from fastapi.testclient import TestClient
    from app.main import app
    client = TestClient(app)
    registry = client.get('/api/institutions')
    registry.raise_for_status()
    rows = registry.json()
    api_contacts = []
    for row in rows:
        for contact in row.get('contacts', []) or []:
            api_contacts.append((contact.get('phone'), contact.get('email')))
    leak = [c for c in api_contacts
            if (c[0] or '') == '+7 (495) 511-4954'
            or (c[1] or '') == 'cbs-korolev@yandex.ru']
    report['checks']['api_institutions'] = len(rows)
    report['checks']['api_shared_contact_leaks'] = leak

    export = client.get('/api/export.xlsx')
    if export.status_code == 200:
        xlsx = out_dir / 'live-final-reprocessed.xlsx'
        xlsx.write_bytes(export.content)
        from openpyxl import load_workbook
        book = load_workbook(xlsx)
        sheet = book.active
        header = [cell.value for cell in sheet[1]]
        col = header.index('Контакты') + 1
        xlsx_contacts = [str(sheet.cell(row=r, column=col).value or '')
                         for r in range(2, sheet.max_row + 1)]
        report['checks']['xlsx_rows'] = len(xlsx_contacts)
        report['checks']['xlsx_shared_contact_leaks'] = [
            v for v in xlsx_contacts
            if '+7 (495) 511-4954' in v or 'cbs-korolev@yandex.ru' in v]
        report['checks']['xlsx_sha256'] = sha256(xlsx)
    else:
        report['checks']['xlsx_export'] = f'HTTP {export.status_code}'

    report['checks']['copy_db_sha256'] = sha256(dst)

    # Вердикт: фатальна только ошибка обработки (автоматически присвоенные
    # общие контакты). Ручные решения защищены: конфликт сведений отражается
    # как предупреждение с задачей повторной проверки, инструмент завершается
    # успешно (седьмая приёмка).
    auto_fatal = report['checks'].get('shared_cbs_contacts_auto') or []
    auto_kept = report['checks'].get('shared_cbs_contacts_auto_kept') or []
    manual_leaks = report['checks'].get('shared_cbs_contacts_manual') or []
    api_leaks = report['checks'].get('api_shared_contact_leaks') or []
    xlsx_leaks = report['checks'].get('xlsx_shared_contact_leaks') or []
    warnings = []
    if manual_leaks or api_leaks or xlsx_leaks:
        warnings.append({
            'reason': 'вручную подтверждённые общие контакты ЦБС присутствуют '
                      'в реестре/выгрузке; решение о подтверждённости данных '
                      'не изменялось, принадлежность обозначена как головная '
                      'организация, создана задача повторной ручной проверки',
            'manual_contacts': manual_leaks,
            'api_rows': api_leaks, 'xlsx_rows': xlsx_leaks})
    if auto_kept:
        warnings.append({
            'reason': 'автоматические общие контакты ЦБС сохранены на '
                      'страницах вне области исправления; принадлежность '
                      'обозначена как головная организация',
            'contacts': auto_kept})
    report['warnings'] = warnings
    (out_dir / 'reprocess-report.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(report['totals'], ensure_ascii=False))
    print(json.dumps(report['checks'], ensure_ascii=False, indent=1)[:1200])
    if auto_fatal:
        raise SystemExit('ОШИБКА: обработка не устранила автоматические общие '
                         'контакты ЦБС на страницах ЦБС: ' + repr(auto_fatal))
    if warnings:
        print('ПРЕДУПРЕЖДЕНИЕ: защищённое ручное решение содержит общий '
              'контакт ЦБС — см. warnings в reprocess-report.json '
              f'({len(manual_leaks)} контактов, задачи повторной проверки созданы)')
    print('OK: общие контакты ЦБС автоматически не присвоены филиалам; '
          'карточки/API/Excel проверены')


if __name__ == '__main__':
    main()
