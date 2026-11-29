"""Versioned task facts and coverage, without a workflow DSL or framework import."""
from __future__ import annotations

from pydantic import BaseModel, Field

from rent_agent.models.dynamic import StoredDynamicAssessment
from rent_agent.models.evidence import (
    AttributeEvidence,
    LocationEvidence,
    RouteEvidence,
    TransitEvidence,
)
from rent_agent.models.search_intent import SearchIntent


class ScopeQuery(BaseModel):
    city: str
    district: str
    reason: str
    model_config = {'extra': 'forbid'}


class SearchScopePlan(BaseModel):
    ref: str
    anchor_ref: str | None = None
    queries: list[ScopeQuery] = Field(default_factory=list, max_length=3)
    coverage_note: str = '仅覆盖列明区域与本次采样，不是完整通勤圈'
    model_config = {'extra': 'forbid'}


class QueryCoverage(BaseModel):
    city: str
    district: str
    stop_reason: str
    captured_at: str
    sample_query: dict = Field(default_factory=dict, max_length=8)
    sources: list[dict] = Field(default_factory=list, max_length=4)
    candidate_ids: list[str] = Field(default_factory=list, max_length=300)
    model_config = {'extra': 'forbid'}


class RentalTaskState(BaseModel):
    dynamic_assessments: list[StoredDynamicAssessment] = Field(default_factory=list, max_length=3000)
    intent: SearchIntent = Field(default_factory=SearchIntent)
    scope_plan: SearchScopePlan | None = None
    coverage: list[QueryCoverage] = Field(default_factory=list, max_length=12)
    destination: LocationEvidence | None = None
    location_options: dict[str, list[LocationEvidence]] = Field(default_factory=dict, max_length=301)
    locations: dict[str, LocationEvidence] = Field(default_factory=dict, max_length=300)
    attributes: dict[str, AttributeEvidence] = Field(default_factory=dict, max_length=300)
    routes: dict[str, RouteEvidence] = Field(default_factory=dict, max_length=300)
    transit: dict[str, TransitEvidence] = Field(default_factory=dict, max_length=300)
    departure: str = ''
    progress: list[str] = Field(default_factory=list, max_length=12)
    counters: dict[str, int] = Field(default_factory=dict, max_length=8)
    model_config = {'extra': 'forbid'}
