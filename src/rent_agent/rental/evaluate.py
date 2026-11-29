"""Deterministic per-condition evaluation. No network, weights or model facts."""
from __future__ import annotations

import time
from typing import Literal

from pydantic import BaseModel, Field

from rent_agent.models.listing import Listing
from rent_agent.models.rental_task import RentalTaskState
from rent_agent.region import district_matches


class ConditionDecision(BaseModel):
    key: str
    strength: str
    state: Literal['satisfied', 'not_satisfied', 'not_evaluated']
    expected: int | str | None = None
    actual: int | str | None = None
    reason: str = ''


class CandidateEvaluation(BaseModel):
    candidate_id: str
    group: Literal['matched', 'pending', 'rejected']
    decisions: list[ConditionDecision] = Field(default_factory=list)


def commute_inputs(task, candidate_id, now=None):
    origin, destination = task.locations.get(candidate_id), task.destination
    mode = task.intent.get('commute_mode')
    if (origin is None or destination is None or not mode or not origin.confirmed or not destination.confirmed
            or not origin.valid(now) or not destination.valid(now)):
        return None
    return (candidate_id, origin.ref, destination.ref, mode.value, task.departure)


def valid_route(task: RentalTaskState, candidate_id: str, now: float | None = None):
    now = time.time() if now is None else now
    route = task.routes.get(candidate_id)
    if (route is None or not route.valid(now) or route.duration_seconds is None
            or (route.candidate_id, route.origin_ref, route.destination_ref, route.mode, route.departure)
            != commute_inputs(task, candidate_id, now)):
        return None
    return route


def evaluate_task(task: RentalTaskState, candidates: list[Listing], now: float | None = None) -> list[CandidateEvaluation]:
    now = time.time() if now is None else now
    result = []
    for item in candidates:
        decisions = []
        if task.intent.districts:
            matches = any(district_matches(item.district, district) for district in task.intent.districts)
            decisions.append(ConditionDecision(key='districts', strength='hard',
                state='not_evaluated' if item.district in (None, 'unknown', '') else 'satisfied' if matches else 'not_satisfied', expected='/'.join(task.intent.districts), actual=item.district))
        details = task.attributes.get(item.listing_id)
        valid_details = details if details and details.valid(now) else None
        route = valid_route(task, item.listing_id, now)
        for condition in task.intent.conditions:
            key = condition.key
            actual, reason = None, '所需证据缺失、过期或尚未核验'
            if key == 'max_rent':
                if item.monthly_rent is not None and item.monthly_rent >= 100:
                    actual = item.monthly_rent
            elif key == 'has_elevator':
                actual = getattr(item, 'elevator', None)
            elif key == 'has_private_bathroom':
                actual = getattr(item, 'private_bathroom', None)
            elif key in ('room', 'deposit_months', 'deposit_amount', 'payment_months'):
                attr = 'room_type' if key == 'room' else key
                if valid_details and attr in valid_details.conflicts:
                    reason = '来源条款存在冲突'
                elif valid_details and getattr(valid_details, attr) is not None:
                    actual = getattr(valid_details, attr)
                elif key == 'room' and item.room_type in ('整租', '合租'):
                    actual = item.room_type
            elif key in ('commute_seconds', 'commute_mode'):
                if route is not None:
                    if condition.value == 'transit' and route.includes_taxi or key == 'commute_seconds' and route.mode == 'transit' and route.includes_taxi:
                        reason = '提供路线含打车段，不能证明纯公共交通满足'
                    else:
                        actual = route.duration_seconds if key == 'commute_seconds' else route.mode
            elif key in ('near_metro', 'metro_walk_meters', 'metro_walk_seconds'):
                transit = task.transit.get(item.listing_id)
                origin = task.locations.get(item.listing_id)
                if key == 'near_metro':
                    reason = '近地铁没有明确阈值，可展示实际步行信息或补充标准'
                elif (transit and transit.valid(now) and origin and origin.valid(now)
                      and transit.origin_ref == origin.ref and transit.station and transit.station.valid(now)):
                    if transit.station.precision != 'entrance':
                        reason = '仅有站点参考中心，不能证明步行到可用地铁入口'
                    else:
                        actual = transit.walking_meters if key == 'metro_walk_meters' else transit.walking_seconds
            state = 'not_evaluated'
            if actual is not None:
                passes = actual <= condition.value if condition.operator == 'lte' else actual == condition.value
                state = 'satisfied' if passes else 'not_satisfied'
                reason = '按当前来源证据判定，仍需向来源核实'
            decisions.append(ConditionDecision(key=key, strength=condition.strength, state=state,
                                              expected=condition.value, actual=actual, reason=reason))
        for unsupported in task.intent.unsupported:
            from rent_agent.rental.dynamic import dynamic_decision
            decisions.append(dynamic_decision(task, item, unsupported))
        generic = next((entry for entry in decisions if entry.key == 'near_metro'), None)
        if generic:
            bounds = [entry for entry in decisions if entry.key in ('metro_walk_seconds', 'metro_walk_meters')
                      and (entry.strength == generic.strength
                           or generic.strength != 'hard' and entry.strength == 'hard')]
            if bounds:
                generic.state = ('not_satisfied' if any(entry.state == 'not_satisfied' for entry in bounds)
                    else 'not_evaluated' if any(entry.state == 'not_evaluated' for entry in bounds) else 'satisfied')
                generic.actual = '按已明确步行阈值核验' if generic.state != 'not_evaluated' else None
                generic.reason = '具体步行条件定义近地铁；不把软偏好升级为硬约束'
        hard = [entry for entry in decisions if entry.strength == 'hard']
        group = ('rejected' if any(entry.state == 'not_satisfied' for entry in hard)
                 else 'pending' if any(entry.state == 'not_evaluated' for entry in hard)
                 else 'matched')
        result.append(CandidateEvaluation(candidate_id=item.listing_id, group=group, decisions=decisions))
    ordering = {'matched': 0, 'pending': 1, 'rejected': 2}
    rents = {item.listing_id: item.monthly_rent if item.monthly_rent is not None else float('inf') for item in candidates}
    def preference_order(row):
        # No inferred weights or relative priority: count verified requested preferences equally.
        return -sum(entry.strength == 'preference' and entry.state == 'satisfied' for entry in row.decisions)
    return sorted(result, key=lambda row: (ordering[row.group], preference_order(row), rents[row.candidate_id], row.candidate_id))
