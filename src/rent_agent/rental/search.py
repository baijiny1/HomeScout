"""Executable, bounded source queries and honest coverage for company anchors."""
from __future__ import annotations

import hashlib
import time

from rent_agent.models.constraints import UserConstraints
from rent_agent.models.execution import SearchBudgetExceeded, SearchDeadlineExceeded
from rent_agent.models.rental_task import QueryCoverage, ScopeQuery, SearchScopePlan
from rent_agent.rental.intent import IntentRejected
from rent_agent.rental.maps import MapUnavailable


def collect_task(task, candidates, *, settings, collector, maps, control, expand_scope=False,
                 candidate_target=30, scheduling_policy=None):
    intent = task.intent
    rent = intent.get('max_rent')
    if not rent:
        raise IntentRejected('请先明确最高月租预算')
    city = intent.city
    districts = list(intent.districts)
    anchor_ref = None
    if expand_scope and districts:
        raise IntentRejected('不能扩展用户明确限定的行政区')
    if not city or not districts:
        anchor = task.destination
        if not anchor or not anchor.confirmed or not anchor.valid() or not anchor.city or not anchor.district:
            raise IntentRejected('未指定完整区域时，需要先解析并确认位置锚点')
        city = city or anchor.city.removesuffix('市')
        districts = districts or [anchor.district]
        anchor_ref = anchor.ref
        if expand_scope:
            try:
                districts = list(dict.fromkeys([*districts, *maps.regions(anchor, control)]))[:3]
            except MapUnavailable:
                task.progress = [*task.progress[-10:], '邻近区域证据不可用，仅采集已确认锚点所在区域']
    queries = [ScopeQuery(city=city, district=area,
                          reason='用户明确区域' if intent.districts else '已确认位置与周边POI派生范围') for area in districts]
    signature = str([(row.city, row.district) for row in queries]) + str(anchor_ref)
    task.scope_plan = SearchScopePlan(ref=hashlib.sha256(signature.encode()).hexdigest()[:24], anchor_ref=anchor_ref, queries=queries)
    control = control.child(time.monotonic() + 25)
    pool = {item.listing_id: item for item in candidates}
    fingerprints = {item.fingerprint for item in candidates}
    room = intent.get('room')
    for index, query_scope in enumerate(queries):
        try:
            control.check()
        except SearchDeadlineExceeded:
            task.progress = [*task.progress[-10:], '采集总预算耗尽，后续区域未执行']
            break
        query = UserConstraints(city=query_scope.city, district=query_scope.district,
                                max_rent=rent.value if rent.strength == 'hard' else 99999,
                                room=room.value if room and room.strength == 'hard' else None,
                                top_k=intent.top_k)
        # Fair slices across regions, preserving existing per-source policy within each query.
        remaining = max(0.001, control.deadline - time.monotonic())
        child = control.child(time.monotonic() + remaining / (len(queries) - index))
        try:
            control.charge_request('source_queries')
            batch = collector(query, settings=settings, control=child, candidate_target=candidate_target,
                              scheduling_policy=scheduling_policy)
        except (SearchDeadlineExceeded, SearchBudgetExceeded):
            task.progress = [*task.progress[-10:], '采集请求预算耗尽，保留已完成区域，后续区域未执行']
            break
        if batch.stop_reason == 'cancelled':
            from rent_agent.models.execution import SearchCancelled
            raise SearchCancelled('Cancelled collection cannot be committed')
        task.coverage = [*task.coverage[-11:], QueryCoverage(
            city=query.city, district=query.district, captured_at=batch.captured_at, stop_reason=batch.stop_reason,
            sample_query={**query.model_dump(exclude={'deposit'}), 'candidate_target': candidate_target},
            sources=[item.model_dump() for item in batch.sources],
            candidate_ids=[item.listing_id for item in batch.listings][:300],
        )]
        for item in batch.listings:
            if item.listing_id not in pool and item.fingerprint in fingerprints:
                continue
            if len(pool) >= 300:
                break
            pool[item.listing_id] = item
            fingerprints.add(item.fingerprint)
        task.counters['source_queries'] = task.counters.get('source_queries', 0) + 1
    return task, list(pool.values())
