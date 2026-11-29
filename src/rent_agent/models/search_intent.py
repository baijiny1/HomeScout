"""Closed, typed rental requirements; understanding is not verification."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

ConditionKey = Literal['max_rent', 'room', 'deposit_months', 'deposit_amount', 'payment_months',
                       'commute_seconds', 'commute_mode', 'near_metro',
                       'metro_walk_meters', 'metro_walk_seconds', 'has_elevator', 'has_private_bathroom']
Strength = Literal['hard', 'preference', 'unspecified']


class Condition(BaseModel):
    key: ConditionKey
    value: int | str = Field(description='按key给值：commute_mode为transit/walking/bicycling；room为整租/合租；near_metro为requested；has_elevator、has_private_bathroom为yes/no；其余为整数，金额元、周期月、时间秒、距离米。')
    strength: Strength = 'hard'
    operator: Literal['eq', 'lte'] = 'eq'
    quote: str = Field(min_length=1, max_length=500)
    model_config = {'extra': 'forbid'}

    @field_validator('value', mode='before')
    @classmethod
    def exact_scalar(cls, value):
        if type(value) not in (int, str):
            raise ValueError('Requirement value must be a typed integer or string')
        return value

    @model_validator(mode='after')
    def valid_value(self):
        import re

        enums = {'room': {'整租', '合租'}, 'commute_mode': {'transit', 'walking', 'bicycling'},
                 'near_metro': {'requested'}, 'has_elevator': {'yes', 'no'},
                 'has_private_bathroom': {'yes', 'no'}}
        if self.key in enums:
            if self.value not in enums[self.key]:
                raise ValueError('Unsupported requirement enum')
        else:
            limits = {'max_rent': (1, 99999), 'deposit_amount': (0, 999999),
                      'deposit_months': (0, 24), 'payment_months': (1, 24),
                      'commute_seconds': (1, 86400), 'metro_walk_seconds': (1, 86400),
                      'metro_walk_meters': (1, 50000)}
            low, high = limits[self.key]
            if type(self.value) is not int or not low <= self.value <= high:
                raise ValueError('Requirement number outside supported range')
        # Operators are semantic, not arbitrary model-written expressions.
        self.operator = 'lte' if self.key in ('max_rent', 'commute_seconds', 'metro_walk_seconds', 'metro_walk_meters') or (
            self.key in ('deposit_months', 'deposit_amount', 'payment_months')
            and re.search(r'最多|不超过|至多|上限|以内', self.quote)
        ) else 'eq'
        return self


class UnsupportedRequirement(BaseModel):
    text: str = Field(min_length=1, max_length=300)
    strength: Strength = 'unspecified'
    model_config = {'extra': 'forbid'}


class SearchIntent(BaseModel):
    city: str | None = Field(default=None, min_length=2, max_length=20)
    districts: list[str] = Field(default_factory=list, max_length=3)
    anchor_text: str | None = Field(default=None, min_length=2, max_length=200)
    departure: str | None = Field(default=None, max_length=30, description='可选明确出发时点，格式2026-10-25T09:00，按Asia/Shanghai解释；仅相对时间或无日期时需澄清，不臆造日期。')
    departure_quote: str | None = Field(default=None, max_length=200)
    conditions: list[Condition] = Field(default_factory=list, max_length=10)
    unsupported: list[UnsupportedRequirement] = Field(default_factory=list, max_length=10)
    top_k: int = Field(default=10, ge=1, le=10)
    model_config = {'extra': 'forbid'}

    @model_validator(mode='after')
    def unique_conditions(self):
        from rent_agent.region import is_unknown_district
        keys = [item.key for item in self.conditions]
        if len(keys) != len(set(keys)):
            raise ValueError('One active condition per key')
        if len(self.districts) != len(set(self.districts)) or any(
            not 2 <= len(name) <= 30 or is_unknown_district(name) for name in self.districts
        ):
            raise ValueError('Use real, distinct districts')
        return self

    def get(self, key: str) -> Condition | None:
        return next((item for item in self.conditions if item.key == key), None)
