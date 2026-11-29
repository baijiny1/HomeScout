"""User supplied candidates and source-bound facts, without Agent dependencies."""
from __future__ import annotations

import time
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from rent_agent.models.evidence import LocationEvidence, RouteEvidence
from rent_agent.models.dynamic import SourcePassage
from rent_agent.models.rental_task import RentalTaskState

AttributeKey = Literal['monthly_rent', 'area_sqm', 'room_type', 'address', 'district',
                       'deposit_months', 'deposit_amount', 'payment_months', 'elevator', 'private_bathroom']


class ImportedFieldEvidence(BaseModel):
    field: AttributeKey
    value: int | str | None = None
    source_ref: str = Field(min_length=1, max_length=100)
    quote: str = Field(min_length=1, max_length=1200)
    status: Literal['stated', 'unclear', 'conflict', 'corrected'] = 'stated'
    captured_at: float = Field(default_factory=time.time)
    model_config = {'extra': 'forbid'}

    @model_validator(mode='after')
    def typed_value(self):
        if self.value is None:
            return self
        enums = {'room_type': {'整租', '合租'}, 'elevator': {'yes', 'no'}, 'private_bathroom': {'yes', 'no'}}
        limits = {'monthly_rent': (1, 99999), 'area_sqm': (1, 100000),
                  'deposit_months': (0, 24), 'deposit_amount': (0, 999999), 'payment_months': (1, 24)}
        if self.field in enums and self.value not in enums[self.field]:
            raise ValueError('Unsupported attribute value')
        if self.field in limits:
            lo, hi = limits[self.field]
            if type(self.value) is not int or not lo <= self.value <= hi:
                raise ValueError('Invalid numeric attribute')
        if self.field in ('address', 'district') and (not isinstance(self.value, str) or not self.value.strip()):
            raise ValueError('Use an explicit location string')
        return self


class ImportedCandidate(BaseModel):
    passages: list[SourcePassage] = Field(default_factory=list, max_length=30)
    candidate_id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=150)
    fields: dict[str, ImportedFieldEvidence] = Field(default_factory=dict, max_length=10)
    history: list[ImportedFieldEvidence] = Field(default_factory=list, max_length=100)
    source_refs: list[str] = Field(default_factory=list, max_length=30)
    source_url: str = Field(default='', max_length=2048)
    active: bool = True
    model_config = {'extra': 'forbid'}

    @model_validator(mode='after')
    def matching_keys(self):
        if any(key != value.field for key, value in self.fields.items()):
            raise ValueError('Attribute keys must match their evidence')
        return self


PersonId = Literal['甲', '乙']


class CommutePerson(BaseModel):
    anchor_text: str = ''
    location_error: str = ''
    destination: LocationEvidence | None = None
    location_options: list[LocationEvidence] = Field(default_factory=list, max_length=5)
    mode: Literal['transit', 'walking', 'bicycling'] | None = None
    unsupported_mode: str = ''
    departure: str = ''
    limit_seconds: int | None = Field(default=None, ge=0)
    revision: int = Field(default=0, ge=0)
    routes: dict[str, RouteEvidence] = Field(default_factory=dict, max_length=10)
    attempts: dict[str, str] = Field(default_factory=dict, max_length=10)
    model_config = {'extra': 'forbid'}


class DualCommute(BaseModel):
    people: dict[PersonId, CommutePerson] = Field(
        default_factory=lambda: {'甲': CommutePerson(), '乙': CommutePerson()})
    pending_move_owner: bool = False
    pending_legacy_owner: bool = False
    model_config = {'extra': 'forbid'}

    @model_validator(mode='after')
    def both_people(self):
        if set(self.people) != {'甲', '乙'}:
            raise ValueError('双人通勤必须保留甲乙两份条件')
        return self


class ImportedComparison(BaseModel):
    dual_commute: DualCommute | None = None
    candidates: dict[str, ImportedCandidate] = Field(default_factory=dict, max_length=100)
    sources: dict[str, dict] = Field(default_factory=dict, max_length=200)
    task: RentalTaskState = Field(default_factory=RentalTaskState)
    selected_ids: list[str] = Field(default_factory=list, max_length=10)
    notes: list[str] = Field(default_factory=list, max_length=10)
    model_config = {'extra': 'forbid'}

    @model_validator(mode='after')
    def bounded_active(self):
        if sum(item.active for item in self.candidates.values()) > 10:
            raise ValueError('最多10套活跃候选，请分批比较')
        if any(key != value.candidate_id for key, value in self.candidates.items()):
            raise ValueError('Candidate identity mismatch')
        return self


class CandidateView(BaseModel):
    passages: list[SourcePassage] = Field(default_factory=list, max_length=30)
    evidence_version: str = ''
    listing_id: str
    title: str
    monthly_rent: int | None = None
    area_sqm: int | None = None
    room_type: str | None = None
    district: str | None = None
    plate: str | None = None
    address: str | None = None
    elevator: str | None = None
    private_bathroom: str | None = None
    source_platform: str = '用户资料'
    source_url: str = ''
    origin: Literal['collected', 'imported'] = 'imported'
    model_config = {'extra': 'forbid'}

    @classmethod
    def from_listing(cls, item):
        data = item.model_dump()
        data = {key: None if value == 'unknown' else value for key, value in data.items()}
        return cls(**data, origin='collected')

    @classmethod
    def from_imported(cls, item):
        from rent_agent.rental.dynamic import digest
        fields = {key: evidence.value for key, evidence in item.fields.items()
                  if evidence.status in ('stated', 'corrected')}
        return cls(listing_id=item.candidate_id, title=item.label, source_url=item.source_url,
                   passages=item.passages, evidence_version=digest(item.model_dump()),
                   **{key: value for key, value in fields.items() if key in cls.model_fields
                      and key not in ('source_url', 'source_platform', 'origin')})
