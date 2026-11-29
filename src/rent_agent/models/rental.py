"""Candidate snapshots shared by the CLI and optional Agent extension."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from rent_agent.models.constraints import UserConstraints
from rent_agent.models.imported import ImportedComparison
from rent_agent.models.listing import Listing
from rent_agent.models.rental_task import RentalTaskState
from rent_agent.models.result import SourceStatus


class CandidateBatch(BaseModel):
    query: UserConstraints
    listings: list[Listing] = Field(default_factory=list)
    sources: list[SourceStatus] = Field(default_factory=list)
    stop_reason: str
    captured_at: str
    model_config = {"extra": "forbid"}


class RentalSnapshot(BaseModel):
    revision: int = Field(default=0, ge=0)
    requirements: UserConstraints | None = None
    pending: dict = Field(default_factory=dict, max_length=5)
    candidates: list[Listing] = Field(default_factory=list, max_length=300)
    batch: CandidateBatch | None = None
    task: RentalTaskState | None = None
    comparison: ImportedComparison | None = None
    active_mode: Literal['search', 'user_comparison'] = 'search'
    model_config = {"extra": "forbid"}
