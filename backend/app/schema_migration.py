"""Small forward-only SQLite schema upgrades.

``create_all`` creates new tables but never adds columns to existing ones. The
project keeps a live SQLite database, so additive columns are applied here
before the application serves requests.
"""
from .database import engine

_ADDITIVE = {
    'research_jobs': {
        'model': 'VARCHAR(200)',
        'kind': "VARCHAR(40) DEFAULT 'discovery'",
        'parent_job_id': 'INTEGER',
        'attempt_count': 'INTEGER DEFAULT 0',
        'next_attempt_at': 'DATETIME',
        'total_discovered': 'INTEGER DEFAULT 0',
        'processed_count': 'INTEGER DEFAULT 0',
        'technical_retries': 'INTEGER DEFAULT 0',
        'quota_waits': 'INTEGER DEFAULT 0',
        'provider_switches': 'INTEGER DEFAULT 0',
        'query_limit': 'INTEGER',
    },
    'manual_review_tasks': {
        'claim_subject': 'VARCHAR(60)',
        'questions': 'TEXT',
    },
    'source_documents': {
        'content_type': 'VARCHAR(40)',
        'page_count': 'INTEGER',
    },
    'contacts': {
        'affiliation': "VARCHAR(40) DEFAULT 'не установлено'",
        'confirmed_at': 'DATETIME',
    },
    'institution_candidates': {
        'processing_status': "VARCHAR(40) DEFAULT 'ожидает обработки'",
        'processed_at': 'DATETIME',
        'source_job_id': 'INTEGER',
    },
    'evidence': {
        'page_number': 'INTEGER',
        'job_id': 'INTEGER',
        'call_id': 'INTEGER',
        'provider': 'VARCHAR(60)',
        'prompt_version': 'VARCHAR(60)',
        'schema_version': 'VARCHAR(60)',
        'validation_result': 'VARCHAR(60)',
    },
    'claims': {
        'job_id': 'INTEGER',
        'call_id': 'INTEGER',
        'provider': 'VARCHAR(60)',
        'model': 'VARCHAR(200)',
        'prompt_version': 'VARCHAR(60)',
        'schema_version': 'VARCHAR(60)',
        'validation_result': 'VARCHAR(60)',
    },
    'provider_calls': {
        'followup_provider': 'VARCHAR(60)',
    },
}


def upgrade() -> list[str]:
    if engine.dialect.name != 'sqlite':
        return []
    applied = []
    with engine.begin() as connection:
        for table, columns in _ADDITIVE.items():
            existing = {row[1] for row in connection.exec_driver_sql(
                f'PRAGMA table_info("{table}")')}
            if not existing:
                continue
            for name, ddl in columns.items():
                if name in existing:
                    continue
                connection.exec_driver_sql(
                    f'ALTER TABLE "{table}" ADD COLUMN "{name}" {ddl}')
                applied.append(f'{table}.{name}')
    # Самодостаточность миграции: новые таблицы создаются и миграцией
    # (checkfirst), а не только create_all при старте приложения.
    from .research_models import ResearchBudget, ResearchOperationKey
    ResearchBudget.__table__.create(bind=engine, checkfirst=True)
    ResearchOperationKey.__table__.create(bind=engine, checkfirst=True)
    applied += _migrate_operation_keys()
    return applied


def _migrate_operation_keys() -> list[str]:
    """Перенос ранее сохранённых ``result.operation_id`` в таблицу ключей
    операции (идемпотентно; повторные запуски не создают дубликатов)."""
    import json
    from datetime import datetime, timezone
    from sqlalchemy import inspect, text
    applied = []
    if 'research_jobs' not in set(inspect(engine).get_table_names()):
        return applied
    with engine.begin() as connection:
        existing = {row[0] for row in connection.execute(
            text('SELECT operation_key FROM research_operation_keys'))}
        rows = connection.execute(
            text('SELECT id, result FROM research_jobs WHERE result IS NOT NULL')).all()
    for job_id, result in rows:
        try:
            data = json.loads(result) if isinstance(result, str) else result
        except (TypeError, ValueError):
            continue
        key = (data or {}).get('operation_id') if isinstance(data, dict) else None
        if not key or key in existing:
            continue
        with engine.begin() as connection:
            connection.execute(
                text('INSERT INTO research_operation_keys '
                     '(operation_key, job_id, created_at) '
                     'VALUES (:key, :job_id, :created)'),
                {'key': str(key)[:200], 'job_id': job_id,
                 'created': datetime.now(timezone.utc).isoformat(sep=' ')})
        existing.add(key)
        applied.append(f'operation_key:{job_id}')
    return applied
