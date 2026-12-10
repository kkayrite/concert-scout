from pydantic import BaseModel, Field
from typing import Literal
class SearchRequest(BaseModel):
    localities: list[str] = Field(min_length=1)
    categories: list[str] = Field(min_length=1)
    excluded_terms: list[str] = []
    query_limit: int = Field(default=20, ge=1, le=100)
class InstitutionUpdate(BaseModel):
    research_status: str | None = None; crm_status: str | None = None; user_notes: str | None = None
class ContactDecision(BaseModel):
    """Ручное решение по контакту-кандидату: подтверждение принадлежности."""
    decision: Literal['подтвердить', 'опровергнуть']
    affiliation: str | None = None
class QuestionDecision(BaseModel):
    """Ручное разрешение обязательного вопроса составной задачи."""
    decision: Literal['resolved', 'open']
    comment: str | None = None
    evidence_id: int | None = None
class Settings(BaseModel):
    categories: list[dict]; exclusions: list[str]; weights: dict[str, int]
