"""Expose ready capabilities and blocked prerequisites, without executing a plan."""
from __future__ import annotations

import time

from rent_agent.rental.evaluate import commute_inputs, valid_route


def action_frontier(task, candidates, evaluations, *, can_query_route=None, commute_limit=2):
    actions = []
    def add(tool, args, reason, status='ready'):
        actions.append({'tool': tool, 'args': args, 'reason': reason, 'status': status})
    if task.intent.anchor_text and (
        not task.destination or not task.destination.confirmed or not task.destination.valid()
    ):
        options = task.location_options.get('destination', [])
        add('rent_location', {'target': 'destination'}, '需要确认位置锚点',
            'needs_user' if any(option.valid() for option in options) else 'ready')
    if not task.intent.get('max_rent'):
        add('rent_refine', {}, '请明确最高月租预算', 'needs_user')
    elif not candidates and ((task.intent.city and task.intent.districts) or task.destination):
        add('rent_search', {}, '可按已明确条件采集候选')
    relevant = {row.candidate_id for row in evaluations if row.group != 'rejected'}
    commuting = bool(task.intent.get('commute_seconds') or task.intent.get('commute_mode'))
    metro = any(task.intent.get(key) for key in ('near_metro', 'metro_walk_seconds', 'metro_walk_meters'))
    requested = {key for key in ('deposit_months', 'deposit_amount', 'payment_months') if task.intent.get(key)}
    if task.intent.get('room'):
        requested.add('room_type')
    detail_ids, detail_fields, commute_ids, metro_ids = [], set(), [], []
    locations = []
    for item in candidates:
        if item.listing_id not in relevant:
            continue
        evidence = task.attributes.get(item.listing_id)
        location = task.locations.get(item.listing_id)
        fields = set(requested)
        if commuting or metro:
            if not location or not location.confirmed or not location.valid():
                fields.add('address')
        missing = [field for field in fields if not (field == 'room_type' and item.room_type in ('整租', '合租'))
                   and not (evidence and evidence.expires_at > time.time() and (
                       evidence.status != 'ok' or field in evidence.queried_fields or field in evidence.conflicts
                       or getattr(evidence, field) is not None))]
        if missing:
            detail_ids.append(item.listing_id)
            detail_fields.update(missing)
        if 'address' in fields and evidence and evidence.valid() and evidence.address and 'address' not in evidence.conflicts:
            if item.listing_id not in task.location_options:
                locations.append(item.listing_id)
            elif task.location_options[item.listing_id]:
                add('rent_location', {'target': item.listing_id}, '房源位置需要消歧或确认精度', 'needs_user')
        if location and location.confirmed and location.valid():
            route = task.routes.get(item.listing_id)
            key = commute_inputs(task, item.listing_id) if commuting else None
            if key and not valid_route(task, item.listing_id):
                if can_query_route is not None:
                    ready = can_query_route(key, route)
                else:
                    ready = not (route and route.status != 'ok' and route.expires_at > time.time())
                if ready:
                    commute_ids.append(item.listing_id)
            transit = task.transit.get(item.listing_id)
            if metro and not (transit and transit.expires_at > time.time() and transit.origin_ref == location.ref):
                metro_ids.append(item.listing_id)
    if detail_ids:
        add('rent_details', {'candidate_ids': detail_ids[:4], 'fields': sorted(detail_fields)}, '候选还有可补查的属性或地址')
    for candidate_id in locations[:5]:
        add('rent_location', {'target': candidate_id}, '可使用房源已核实地址定位，无需编造查询词')
    if commute_ids:
        add('rent_commute', {'candidate_ids': commute_ids[:commute_limit]}, '已满足前置条件，通勤待核验')
    if metro_ids:
        add('rent_transit_access', {'candidate_ids': metro_ids[:2]}, '已满足前置条件，地铁步行待核验')
    if commuting and not task.intent.get('commute_mode'):
        add('rent_refine', {}, '请选择公共交通、骑行或步行', 'needs_user')
    return actions[:10]
