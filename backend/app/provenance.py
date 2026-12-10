"""Provenance for model-produced results.

Every external call stores provider, model, prompt/schema versions, the raw
answer and the validation outcome. A ``ResultProvenance`` row links a stored
candidate, evidence item or claim to that call. A model name is never treated
as proof of correctness: source and claim verification stays mandatory.
"""
import hashlib
import json
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import select

from .database import Base, engine
from .research_models import ProviderCall, ResultProvenance
from .timeutil import utcnow


def ensure_tables() -> None:
    Base.metadata.create_all(bind=engine, tables=[
        ProviderCall.__table__, ResultProvenance.__table__])


def schema_version(response_model) -> str:
    """Stable short hash of the JSON Schema a provider was asked to follow."""
    payload = json.dumps(response_model.model_json_schema(), ensure_ascii=False,
                         sort_keys=True, separators=(',', ':'))
    return 'schema-' + hashlib.sha256(payload.encode('utf-8')).hexdigest()[:12]


# Diagnostic ceiling for a stored raw answer. Raw answers are kept verbatim
# (before normalization/transformation) so rejected outputs stay diagnosable;
# the ceiling only guards the local database against pathological payloads.
# Truncation is always declared in ``validation_error`` — never silent.
RAW_RESPONSE_LIMIT = 4_000_000


def create_call(session, *, job_id: int | None, kind: str, provider: str,
                model: str, prompt_version: str, schema: str | None,
                raw_response: str | None, validated: bool,
                validation_result: str | None = None,
                validation_error: str | None = None,
                status: str = 'success', error_reason: str | None = None,
                retry_after_seconds: float | None = None,
                started_at: datetime | None = None,
                followup_provider: str | None = None) -> ProviderCall:
    ensure_tables()
    if raw_response is not None and len(raw_response) > RAW_RESPONSE_LIMIT:
        raw_response = raw_response[:RAW_RESPONSE_LIMIT]
        marker = f' [raw_response усечён до {RAW_RESPONSE_LIMIT} символов]'
        validation_error = (validation_error or '') + marker
    call = ProviderCall(
        job_id=job_id, kind=kind, provider=provider, model=model,
        started_at=started_at or utcnow(), finished_at=utcnow(),
        prompt_version=prompt_version, schema_version=schema,
        raw_response=raw_response if raw_response is not None else None,
        validated=bool(validated),
        validation_result=validation_result or ('validated' if validated else 'rejected'),
        validation_error=validation_error, status=status,
        error_reason=error_reason, retry_after_seconds=retry_after_seconds,
        followup_provider=followup_provider,
    )
    session.add(call)
    session.flush()
    return call


def call_view(call: ProviderCall | None):
    """Detached, immutable view safe to pass outside a SQLAlchemy session.

    Содержит все поля, которые downstream-проверки читают из записи вызова
    (включая провенанс утверждений и доказательств): усечённый вид ломал
    этап Claims & Evidence при реальном вызове провайдера."""
    if call is None:
        return None
    return SimpleNamespace(
        id=call.id, job_id=call.job_id, provider=call.provider, model=call.model,
        prompt_version=call.prompt_version, schema_version=call.schema_version,
        validation_result=call.validation_result, validated=call.validated,
        finished_at=call.finished_at)


def record_result(session, call: ProviderCall | None, entity_type: str,
                  entity_id: int, *, job_id: int | None = None,
                  validated: bool | None = None,
                  validation_result: str | None = None) -> None:
    """Attach provenance to one stored result, idempotently."""
    ensure_tables()
    if call is None:
        return
    existing = session.scalar(select(ResultProvenance).where(
        ResultProvenance.call_id == call.id,
        ResultProvenance.entity_type == entity_type,
        ResultProvenance.entity_id == entity_id))
    if existing:
        return
    session.add(ResultProvenance(
        call_id=call.id,
        job_id=job_id if job_id is not None else call.job_id,
        entity_type=entity_type,
        entity_id=entity_id,
        provider=call.provider,
        model=call.model,
        executed_at=call.finished_at or utcnow(),
        prompt_version=call.prompt_version,
        schema_version=call.schema_version,
        validated=call.validated if validated is None else bool(validated),
        validation_result=validation_result or call.validation_result,
    ))
    session.flush()


def for_entity(session, entity_type: str, entity_id: int) -> list[dict]:
    rows = session.scalars(select(ResultProvenance).where(
        ResultProvenance.entity_type == entity_type,
        ResultProvenance.entity_id == entity_id)).all()
    return [{
        'call_id': row.call_id,
        'job_id': row.job_id,
        'provider': row.provider,
        'model': row.model,
        'executed_at': row.executed_at.isoformat() if row.executed_at else None,
        'prompt_version': row.prompt_version,
        'schema_version': row.schema_version,
        'validated': row.validated,
        'validation_result': row.validation_result,
    } for row in rows]
