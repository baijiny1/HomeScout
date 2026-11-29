"""Source-bound facts. These are produced by adapters, never model arguments."""
from __future__ import annotations

import math
import time
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class Evidence(BaseModel):
    status: Literal['ok', 'missing', 'conflict', 'failed', 'expired', 'unavailable'] = 'missing'
    source: str = Field(default='', max_length=100)
    source_url: str = Field(default='', max_length=2048)
    raw: str = Field(default='', max_length=1200)
    checked_at: float = Field(default_factory=time.time)
    expires_at: float = 0
    message: str = Field(default='', max_length=300)
    model_config = {'extra': 'forbid', 'allow_inf_nan': False}

    def valid(self, now: float | None = None) -> bool:
        return self.status == 'ok' and self.expires_at > (time.time() if now is None else now)


class LocationEvidence(Evidence):
    ref: str = Field(min_length=1, max_length=100)
    query: str = Field(default='', max_length=200)
    name: str = Field(min_length=1, max_length=200)
    city: str = Field(default='', max_length=30)
    district: str = Field(default='', max_length=30)
    citycode: str = Field(default='', max_length=10)
    adcode: str = Field(default='', max_length=10)
    longitude: float
    latitude: float
    coordinate_system: Literal['GCJ-02'] = 'GCJ-02'
    precision: Literal['entrance', 'poi', 'community', 'address', 'district'] = 'poi'
    confirmed: bool = False

    @field_validator('longitude', 'latitude')
    @classmethod
    def finite_coordinate(cls, value, info):
        limit = 180 if info.field_name == 'longitude' else 90
        if not math.isfinite(value) or not -limit <= value <= limit:
            raise ValueError('Invalid coordinate')
        return value


class AttributeEvidence(Evidence):
    candidate_id: str
    room_type: Literal['整租', '合租'] | None = None
    deposit_months: int | None = Field(default=None, ge=0, le=24)
    deposit_amount: int | None = Field(default=None, ge=0, le=999999)
    payment_months: int | None = Field(default=None, ge=1, le=24)
    address: str | None = Field(default=None, max_length=200)
    conflicts: list[str] = Field(default_factory=list, max_length=8)
    queried_fields: list[str] = Field(default_factory=list, max_length=5)


class RouteEvidence(Evidence):
    attempt: Literal['not_started', 'timed_out', 'failed'] | None = None
    candidate_id: str
    origin_ref: str
    destination_ref: str
    mode: Literal['transit', 'walking', 'bicycling']
    departure: str = ''
    duration_seconds: int | None = Field(default=None, ge=0, le=864000)
    distance_meters: int | None = Field(default=None, ge=0)
    includes_taxi: bool = False
    summary: str = Field(default='', max_length=300)


class TransitEvidence(Evidence):
    candidate_id: str
    origin_ref: str
    station: LocationEvidence | None = None
    walking_seconds: int | None = Field(default=None, ge=0, le=864000)
    walking_meters: int | None = Field(default=None, ge=0)
    coverage: str = '周边有限候选站点，非最近入口穷尽证明'
