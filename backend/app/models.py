from datetime import datetime
from sqlalchemy import String, Text, Integer, Float, Boolean, DateTime, ForeignKey, JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship
from .database import Base
from .timeutil import utcnow

class Institution(Base):
    __tablename__ = "institutions"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(400), index=True)
    legal_name: Mapped[str | None] = mapped_column(String(500))
    category: Mapped[str] = mapped_column(String(120), index=True)
    category_priority: Mapped[int] = mapped_column(Integer, default=1)
    locality: Mapped[str | None] = mapped_column(String(160), index=True)
    address: Mapped[str | None] = mapped_column(String(500))
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    website: Mapped[str | None] = mapped_column(String(1000))
    description: Mapped[str | None] = mapped_column(Text)
    distance_km: Mapped[float | None] = mapped_column(Float)
    discovered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    freshness_status: Mapped[str] = mapped_column(String(40), default="не установлено")
    research_status: Mapped[str] = mapped_column(String(60), default="ожидает исследования")
    crm_status: Mapped[str] = mapped_column(String(60), default="обнаружено")
    score: Mapped[int] = mapped_column(Integer, default=0)
    completeness: Mapped[int] = mapped_column(Integer, default=0)
    user_notes: Mapped[str | None] = mapped_column(Text)
    contacts = relationship("Contact", back_populates="institution", cascade="all, delete-orphan")
    sources = relationship("Source", back_populates="institution", cascade="all, delete-orphan")
    instruments = relationship("Instrument", back_populates="institution", cascade="all, delete-orphan")
class Contact(Base):
    __tablename__ = "contacts"
    id: Mapped[int] = mapped_column(primary_key=True); institution_id: Mapped[int] = mapped_column(ForeignKey("institutions.id"))
    full_name: Mapped[str | None] = mapped_column(String(250)); role: Mapped[str | None] = mapped_column(String(250)); phone: Mapped[str | None] = mapped_column(String(100)); email: Mapped[str | None] = mapped_column(String(250)); source_url: Mapped[str | None] = mapped_column(String(1000)); checked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow); is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    # Принадлежность и степень подтверждения: запись в Contact создаётся
    # только после ручной проверки кандидата (ContactCandidate); извлечение
    # regex'ом само по себе не подтверждает принадлежность учреждению.
    affiliation: Mapped[str] = mapped_column(String(40), default="не установлено")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    institution = relationship("Institution", back_populates="contacts")
class Source(Base):
    __tablename__ = "sources"
    id: Mapped[int] = mapped_column(primary_key=True); institution_id: Mapped[int] = mapped_column(ForeignKey("institutions.id")); url: Mapped[str] = mapped_column(String(1000)); source_type: Mapped[str] = mapped_column(String(60)); title: Mapped[str | None] = mapped_column(String(500)); published_at: Mapped[datetime | None] = mapped_column(DateTime); fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow); extracted_text: Mapped[str | None] = mapped_column(Text); availability: Mapped[str] = mapped_column(String(40), default="доступен")
    institution = relationship("Institution", back_populates="sources")
class Instrument(Base):
    __tablename__ = "instruments"
    id: Mapped[int] = mapped_column(primary_key=True); institution_id: Mapped[int] = mapped_column(ForeignKey("institutions.id")); kind: Mapped[str] = mapped_column(String(80)); maker: Mapped[str | None] = mapped_column(String(100)); model: Mapped[str | None] = mapped_column(String(120)); condition: Mapped[str] = mapped_column(String(60), default="не установлено"); owned_by_institution: Mapped[str] = mapped_column(String(30), default="не установлено"); available_for_performance: Mapped[str] = mapped_column(String(30), default="не установлено"); confidence: Mapped[float] = mapped_column(Float, default=0); evidence_url: Mapped[str | None] = mapped_column(String(1000)); confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    institution = relationship("Institution", back_populates="instruments")
class SearchRun(Base):
    __tablename__ = "search_runs"
    id: Mapped[int] = mapped_column(primary_key=True); parameters: Mapped[dict] = mapped_column(JSON); started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow); finished_at: Mapped[datetime | None] = mapped_column(DateTime); status: Mapped[str] = mapped_column(String(30), default="running"); found_count: Mapped[int] = mapped_column(Integer, default=0); updated_count: Mapped[int] = mapped_column(Integer, default=0); processed_sources: Mapped[int] = mapped_column(Integer, default=0); errors: Mapped[int] = mapped_column(Integer, default=0); log: Mapped[str] = mapped_column(Text, default="")
