"""Persisted research layers; search output is never an institution."""
from datetime import datetime
from sqlalchemy import String, Text, Integer, Float, Boolean, DateTime, ForeignKey, JSON, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from .database import Base

class RawSearchResult(Base):
    __tablename__ = 'raw_search_results'
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey('search_runs.id'))
    provider: Mapped[str] = mapped_column(String(100))
    query: Mapped[str] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    snippet: Mapped[str] = mapped_column(Text, default='')
    provider_response: Mapped[dict] = mapped_column(JSON)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    status: Mapped[str] = mapped_column(String(40), default='получен')

class SourceDocument(Base):
    __tablename__ = 'source_documents'
    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    canonical_url: Mapped[str] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    source_type: Mapped[str] = mapped_column(String(100), default='не установлено')
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    text: Mapped[str | None] = mapped_column(Text)
    image_urls: Mapped[list] = mapped_column(JSON, default=list)
    checksum: Mapped[str | None] = mapped_column(String(64))
    load_status: Mapped[str] = mapped_column(String(50))
    analysis_status: Mapped[str] = mapped_column(String(50), default='ожидает анализа')
    reliability: Mapped[str] = mapped_column(String(50), default='не установлено')

class DocumentSearchLink(Base):
    __tablename__ = 'document_search_links'
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'), primary_key=True)
    result_id: Mapped[int] = mapped_column(ForeignKey('raw_search_results.id'), primary_key=True)

class InstitutionCandidate(Base):
    __tablename__ = 'institution_candidates'
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(Text)
    alternative_names: Mapped[list] = mapped_column(JSON, default=list)
    category: Mapped[str | None] = mapped_column(Text)
    address: Mapped[str | None] = mapped_column(Text)
    locality: Mapped[str | None] = mapped_column(Text)
    website: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float, default=0)
    possible_duplicates: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(60), default='требует ручной проверки')
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    discovered_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    researched_at: Mapped[datetime | None] = mapped_column(DateTime)
    legacy_id: Mapped[int | None] = mapped_column(Integer, unique=True)
    legacy_payload: Mapped[dict | None] = mapped_column(JSON)

class CandidateDocument(Base):
    __tablename__ = 'candidate_documents'
    candidate_id: Mapped[int] = mapped_column(ForeignKey('institution_candidates.id'), primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'), primary_key=True)

class CandidateInstitution(Base):
    __tablename__ = 'candidate_institutions'
    candidate_id: Mapped[int] = mapped_column(ForeignKey('institution_candidates.id'), primary_key=True)
    institution_id: Mapped[int] = mapped_column(ForeignKey('institutions.id'))

class InstitutionDuplicate(Base):
    __tablename__ = 'institution_duplicates'
    duplicate_id: Mapped[int] = mapped_column(ForeignKey('institutions.id'), primary_key=True)
    canonical_id: Mapped[int] = mapped_column(ForeignKey('institutions.id'))
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class Claim(Base):
    __tablename__ = 'claims'
    id: Mapped[int] = mapped_column(primary_key=True)
    institution_id: Mapped[int] = mapped_column(ForeignKey('institutions.id'))
    kind: Mapped[str] = mapped_column(String(120))
    value: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(60), default='не установлено')
    confidence: Mapped[float] = mapped_column(Float, default=0)
    valid_at: Mapped[datetime | None] = mapped_column(DateTime)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    method: Mapped[str | None] = mapped_column(String(100))
    comment: Mapped[str | None] = mapped_column(Text)
    manually_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)

class Evidence(Base):
    __tablename__ = 'evidence'
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'))
    kind: Mapped[str] = mapped_column(String(60))
    quotation: Mapped[str | None] = mapped_column(Text)
    image_url: Mapped[str | None] = mapped_column(Text)
    visual_description: Mapped[str | None] = mapped_column(Text)
    event_at: Mapped[datetime | None] = mapped_column(DateTime)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    extraction_method: Mapped[str | None] = mapped_column(String(80))
    model: Mapped[str | None] = mapped_column(String(100))
    confidence: Mapped[float] = mapped_column(Float, default=0)
    comment: Mapped[str | None] = mapped_column(Text)

class ClaimEvidence(Base):
    __tablename__ = 'claim_evidence'
    claim_id: Mapped[int] = mapped_column(ForeignKey('claims.id'), primary_key=True)
    evidence_id: Mapped[int] = mapped_column(ForeignKey('evidence.id'), primary_key=True)
    relation: Mapped[str] = mapped_column(String(60))

class ResearchJob(Base):
    __tablename__ = 'research_jobs'
    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(60))
    task: Mapped[str] = mapped_column(Text)
    requested_locality: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(60), default='ожидает')
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    result: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)

class CandidateJobLink(Base):
    __tablename__ = 'candidate_job_links'
    candidate_id: Mapped[int] = mapped_column(ForeignKey('institution_candidates.id'), primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey('research_jobs.id'), primary_key=True)

class SourceAssessment(Base):
    __tablename__ = 'source_assessments'
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'), primary_key=True)
    availability: Mapped[str] = mapped_column(String(60), default='не установлено')
    loading: Mapped[str] = mapped_column(String(60), default='не загружен')
    extraction: Mapped[str] = mapped_column(String(60), default='не выполнялось')
    analysis: Mapped[str] = mapped_column(String(60), default='не выполнялся')
    credibility: Mapped[str] = mapped_column(String(60), default='не установлено')
    manual_review: Mapped[str] = mapped_column(String(60), default='не проводилась')
    last_attempt: Mapped[datetime | None] = mapped_column(DateTime)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    error_code: Mapped[str | None] = mapped_column(String(100))

class SourceAttempt(Base):
    __tablename__ = 'source_attempts'
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'))
    candidate_id: Mapped[int | None] = mapped_column(ForeignKey('institution_candidates.id'))
    job_id: Mapped[int | None] = mapped_column(ForeignKey('research_jobs.id'))
    attempted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    status: Mapped[str] = mapped_column(String(60))
    error_code: Mapped[str | None] = mapped_column(String(100))
    message: Mapped[str | None] = mapped_column(Text)

class ManualReviewTask(Base):
    __tablename__ = 'manual_review_tasks'
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey('source_documents.id'))
    candidate_id: Mapped[int] = mapped_column(ForeignKey('institution_candidates.id'))
    reason: Mapped[str] = mapped_column(Text)
    question: Mapped[str] = mapped_column(Text)
    potential_value: Mapped[str] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(String(30), default='обычный')
    status: Mapped[str] = mapped_column(String(40), default='ожидает')
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    comment: Mapped[str | None] = mapped_column(Text)

class ManualReviewAction(Base):
    __tablename__ = 'manual_review_actions'
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey('manual_review_tasks.id'))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    status: Mapped[str] = mapped_column(String(50))
    decision: Mapped[str | None] = mapped_column(String(60))
    criterion: Mapped[str | None] = mapped_column(String(100))
    comment: Mapped[str | None] = mapped_column(Text)
    claim_id: Mapped[int | None] = mapped_column(ForeignKey('claims.id'))
