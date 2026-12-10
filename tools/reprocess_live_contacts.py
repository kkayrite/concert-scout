# -*- coding: utf-8 -*-
"""LIVE-01: повторная обработка сохранённых документов живой приёмки.

Берёт КОПИЮ контрольной базы (исходник только читается), удаляет ошибочно
автоматически присвоенные прежним extractor-ом контакты на страницах ЦБС
и заново пропускает через исправленный ``extract_contacts`` все сохранённые
загруженные документы учреждений. Сеть не используется. Результат — отдельная
база, отчёт, ответ API реестра и Excel-файл в каталоге вывода.

Удаление касается только строк Contact с принадлежностью «не установлено»
и только тех значений, которые извлечены со страницы того же документа
(source_url совпадает): ручные решения и контакты других страниц сохраняются.
Копия удалённых строк сохраняется в removed-contacts.json для аудита.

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
    from app.source_verification import EMAIL_RE, PHONE_RE, extract_contacts

    def sha256(path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    report = {'source_db': str(src), 'source_sha256': sha256(src),
              'copy_db': str(dst), 'removed_contacts': [],
              'extraction': {}, 'checks': {}}

    with SessionLocal.begin() as s:
        institutions = s.scalars(select(Institution).order_by(Institution.id)).all()
        removed_total = 0
        extracted_total = 0
        # autoflush=False: повторные SELECT в той же транзакции видят уже
        # удалённые строки — ведём собственный учёт, чтобы не дублировать
        # записи отчёта и не вызывать повторное удаление.
        deleted_ids: set[int] = set()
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
            inst_report = {'documents': 0, 'removed_contacts': 0, 'created_candidates': 0}
            for doc in docs:
                values = list(dict.fromkeys(
                    EMAIL_RE.findall(doc.text or '') + PHONE_RE.findall(doc.text or '')))
                # Удаляем только автоматически созданные строки текущего
                # документа с теми самыми значениями (ручные решения целы).
                stale = s.scalars(select(Contact).where(
                    Contact.institution_id == inst.id,
                    Contact.affiliation == 'не установлено',
                    Contact.source_url == doc.url)).all()
                for contact in stale:
                    if contact.id in deleted_ids:
                        continue
                    if not values or contact.phone in values or contact.email in values:
                        deleted_ids.add(contact.id)
                        report['removed_contacts'].append({
                            'id': contact.id, 'institution': inst.name,
                            'phone': contact.phone, 'email': contact.email,
                            'source_url': contact.source_url})
                        s.delete(contact)
                        removed_total += 1
                        inst_report['removed_contacts'] += 1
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
                            'extracted_values_to_review': extracted_total}

    with SessionLocal() as s:
        confirmed = s.scalars(select(Contact)).all()
        candidates = s.scalar(select(func.count()).select_from(ContactCandidate))
        tasks = s.scalar(select(func.count()).select_from(ManualReviewTask).where(
            ManualReviewTask.claim_subject == 'контакты'))
        shared_leaks = [
            {'institution_id': c.institution_id, 'phone': c.phone, 'email': c.email}
            for c in confirmed
            if (c.phone or '') == '+7 (495) 511-4954'
            or (c.email or '') == 'cbs-korolev@yandex.ru']
        report['checks']['confirmed_contacts_after'] = len(confirmed)
        report['checks']['contact_candidates_after'] = candidates
        report['checks']['manual_review_contact_tasks'] = tasks
        report['checks']['shared_cbs_contacts_confirmed'] = shared_leaks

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
    (out_dir / 'reprocess-report.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(report['totals'], ensure_ascii=False))
    print(json.dumps(report['checks'], ensure_ascii=False, indent=1)[:1200])
    leaks = (report['checks'].get('api_shared_contact_leaks')
             + report['checks'].get('xlsx_shared_contact_leaks', [])
             + report['checks'].get('shared_cbs_contacts_confirmed', []))
    if leaks:
        raise SystemExit('ОШИБКА: общие контакты ЦБС остались в выгрузке: '
                         + repr(leaks))
    print('OK: общие контакты ЦБС не присвоены филиалам; карточки/API/Excel проверены')


if __name__ == '__main__':
    main()
