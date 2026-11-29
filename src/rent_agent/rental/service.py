"""Multi-condition actions; native DeerFlow retains all planning/loop ownership."""
from __future__ import annotations

import os
import re
import time

from rent_agent.application import collect_candidates
from rent_agent.deerflow_plugin.state import CandidateUnavailable, RevisionConflict
from rent_agent.models.evidence import AttributeEvidence, RouteEvidence, TransitEvidence
from rent_agent.models.execution import SearchBudgetExceeded, SearchDeadlineExceeded
from rent_agent.models.rental_task import RentalTaskState
from rent_agent.models.search_intent import Condition, SearchIntent
from rent_agent.rental.details import DetailsClient
from rent_agent.rental.evaluate import commute_inputs, valid_route
from rent_agent.rental.intent import (
    IntentRejected,
    affirmative_mentions,
    number,
    validate_partial_conditions,
)
from rent_agent.rental.maps import AMapClient, MapUnavailable
from rent_agent.rental.projection import task_result
from rent_agent.rental.search import collect_task


class RentalTaskService:
    def __init__(self, store, settings, *, maps_factory=None, details_factory=None, collector=None,
                 scheduling_policy=None):
        self.store, self.settings = store, settings
        self.maps_factory = maps_factory or (lambda: AMapClient(os.getenv('AMAP_API_KEY', '')))
        self.details_factory = details_factory or (lambda: DetailsClient(respect_robots=settings.respect_robots_txt))
        self.collector = collector or collect_candidates
        self.scheduling_policy = scheduling_policy

    def _load(self, scope, revision, control):
        control.check()
        snapshot = self.store.load(scope)
        if snapshot.revision != revision:
            raise RevisionConflict('需求或证据已更新，请读取最新状态')
        return snapshot

    @staticmethod
    def _task(snapshot):
        if snapshot.task:
            return snapshot.task.model_copy(deep=True)
        intent = SearchIntent()
        if snapshot.requirements:
            query = snapshot.requirements
            intent = SearchIntent(city=query.city, districts=[query.district], top_k=query.top_k,
                                  conditions=[Condition(key='max_rent', value=query.max_rent, quote='先前已确认月租')])
            if query.room:
                intent.conditions.append(Condition(key='room', value=query.room, quote='先前已确认租住类型'))
        elif snapshot.pending:
            pending = snapshot.pending
            intent = SearchIntent(city=pending.get('city'), districts=[pending['district']] if pending.get('district') else [],
                                  top_k=pending.get('top_k', 10))
            for field, key in [('max_rent', 'max_rent'), ('room', 'room')]:
                if pending.get(field) is not None:
                    intent.conditions.append(Condition(key=key, value=pending[field], quote='先前已确认的部分需求'))
        return RentalTaskState(intent=intent)

    def _save(self, scope, snapshot, task, control, candidates=None):
        with control.write_guard():
            saved = self.store.save_task(scope, snapshot.revision, task, candidates)
        return task_result(saved)

    @staticmethod
    def _items(snapshot, ids, limit=4):
        available = {item.listing_id: item for item in snapshot.candidates}
        if not ids or len(ids) > limit or len(set(ids)) != len(ids) or any(key not in available for key in ids):
            raise CandidateUnavailable('请选择当前会话的不同候选，遵守分批数量限制')
        return [available[key] for key in ids]

    def update_intent(self, scope, patch, *, expected_revision, user_text, control):
        snapshot = self._load(scope, expected_revision, control)
        task = self._task(snapshot)
        before = task.intent
        after, rejected = validate_partial_conditions(before, patch, user_text)
        task.intent = after
        task.departure = after.departure or ''
        candidates = None
        if (before.city != after.city or before.districts != after.districts
                or before.anchor_text != after.anchor_text and (not after.city or not after.districts)):
            candidates = []
            task.scope_plan, task.coverage = None, []
            task.locations, task.attributes, task.routes, task.transit = {}, {}, {}, {}
            task.location_options = {}
        if before.anchor_text != after.anchor_text or before.city != after.city:
            task.destination, task.scope_plan, task.routes = None, None, {}
            task.location_options.pop('destination', None)
        if before.get('commute_mode') != after.get('commute_mode') or before.departure != after.departure:
            task.routes = {}
        task.progress = [*task.progress[-10:], '已保存本轮明确需求，逐项核验尚未完成']
        result = self._save(scope, snapshot, task, control, candidates)
        if rejected:
            result.update(status='needs_clarification', message='已保留有依据的需求；以下条件的值、强度或原文引用需要澄清：' + '、'.join(rejected))
        return result

    def locate(self, scope, target, *, expected_revision, user_text, control, query=None, select_ref=None):
        snapshot = self._load(scope, expected_revision, control)
        task = self._task(snapshot)
        item = None if target == 'destination' else self._items(snapshot, [target])[0]
        if select_ref:
            options = task.location_options.get(target, [])
            chosen = next((place for place in options if place.ref == select_ref and place.valid()), None)
            names = sorted({place.name for place in options}, key=len, reverse=True)
            mentions = set(re.findall('|'.join(map(re.escape, names)), user_text)) if names else set()
            named = [place for place in options if place.name in mentions]
            ordinal = re.search(r'(?:选|选择|第)\s*([一二三四五1-5])\s*(?:个|项|处|园区)?', user_text)
            single_group = sum(bool(rows) for rows in task.location_options.values()) == 1
            allowed = chosen is not None and (
                (named == [chosen] and affirmative_mentions(user_text, chosen.name))
                or (not named and single_group and len(options) == 1
                    and re.search(r'确认|是的|就这|选择', user_text) and affirmative_mentions(user_text, user_text))
                or (not named and single_group and ordinal and number(ordinal.group(1)) <= len(options)
                    and affirmative_mentions(user_text, ordinal.group(0))
                    and options[number(ordinal.group(1)) - 1].ref == select_ref))
            if not allowed:
                raise IntentRejected('请明确选择哪个地点，不能自动确认第一项')
            chosen = chosen.model_copy(update={'confirmed': True})
            if target == 'destination':
                if task.intent.city and chosen.city and task.intent.city.removesuffix('市') != chosen.city.removesuffix('市'):
                    raise IntentRejected('地点城市与用户明确城市不一致')
                task.destination, task.routes, task.scope_plan = chosen, {}, None
            else:
                task.locations[target] = chosen
                task.routes.pop(target, None)
                task.transit.pop(target, None)
            task.location_options.pop(target, None)
        else:
            sourced_query = False
            if target == 'destination':
                query = task.intent.anchor_text
                if not query:
                    raise IntentRejected('请明确目的地或位置锚点')
            elif query:
                details = task.attributes.get(item.listing_id)
                sourced_query = bool(details and details.valid() and details.source_url == item.source_url
                                     and 'address' not in details.conflicts and details.address == query)
                if not sourced_query and query not in user_text:
                    raise IntentRejected('房源地址查询词需来自用户原文或已核实房源属性')
            else:
                details = task.attributes.get(item.listing_id)
                query = details.address if details and details.valid() and 'address' not in details.conflicts else None
                if not query:
                    raise IntentRejected('房源缺少有来源的地址，请补查详情或补充地址')
                sourced_query = True
            maps = self.maps_factory()
            start = maps.calls
            options = maps.find(query, task.intent.city, control) if target == 'destination' else maps.geocode(query, task.intent.city, control)
            task.location_options[target] = options
            if (sourced_query and len(options) == 1 and options[0].valid()
                    and options[0].precision in ('address', 'community') and query in options[0].name
                    and task.intent.city and options[0].city.removesuffix('市') == task.intent.city.removesuffix('市')):
                task.locations[target] = options[0].model_copy(update={'confirmed': True,
                    'message': '有来源房源地址的唯一精确匹配，仍需留意来源地址精度'})
                task.location_options.pop(target, None)
                task.routes.pop(target, None)
                task.transit.pop(target, None)
            task.counters['map_http'] = task.counters.get('map_http', 0) + maps.calls - start
        return self._save(scope, snapshot, task, control)

    def search(self, scope, *, expected_revision, control, expand_scope=False):
        snapshot = self._load(scope, expected_revision, control)
        task, maps = self._task(snapshot), self.maps_factory()
        start = maps.calls
        task, candidates = collect_task(task, snapshot.candidates, settings=self.settings, collector=self.collector,
                                       maps=maps, control=control, expand_scope=expand_scope,
                                       scheduling_policy=self.scheduling_policy)
        task.counters['map_http'] = task.counters.get('map_http', 0) + maps.calls - start
        for item in candidates:
            if item.listing_id not in task.attributes and item.room_type in ('整租', '合租'):
                task.attributes[item.listing_id] = AttributeEvidence(candidate_id=item.listing_id,
                    room_type=item.room_type, status='ok', source=item.source_platform,
                    source_url=item.source_url, raw='采集来源的租住类型', expires_at=time.time() + 3600,
                    queried_fields=['room_type'])
        return self._save(scope, snapshot, task, control, candidates)

    def details(self, scope, ids, fields, *, expected_revision, control):
        allowed = {'room_type', 'deposit_months', 'deposit_amount', 'payment_months', 'address'}
        if not fields or set(fields) - allowed:
            raise IntentRejected('该属性尚未接入核验，不会静默执行')
        snapshot = self._load(scope, expected_revision, control)
        task, client = self._task(snapshot), self.details_factory()
        start, changed = client.calls, False
        for item in self._items(snapshot, ids):
            cached = task.attributes.get(item.listing_id)
            if cached and cached.expires_at > time.time() and (
                cached.status != 'ok' or all(getattr(cached, field) is not None or field in cached.conflicts or field in cached.queried_fields for field in fields)
            ):
                continue
            try:
                evidence = client.fetch(item, control)
            except (SearchDeadlineExceeded, SearchBudgetExceeded):
                task.progress = [*task.progress[-10:], '详情预算已用尽，部分属性待核验']
                break
            if cached and cached.address and (cached.address != evidence.address or 'address' in evidence.conflicts
                                              or not evidence.valid() or evidence.source_url != cached.source_url):
                task.locations.pop(item.listing_id, None)
                task.location_options.pop(item.listing_id, None)
                task.routes.pop(item.listing_id, None)
                task.transit.pop(item.listing_id, None)
            task.attributes[item.listing_id] = evidence
            changed = True
        task.counters['detail_http'] = task.counters.get('detail_http', 0) + client.calls - start
        return self._save(scope, snapshot, task, control) if changed or task.progress != self._task(snapshot).progress else task_result(snapshot)

    def commute(self, scope, ids, *, expected_revision, control, checkpoint_each=False, allow_route=None):
        snapshot = self._load(scope, expected_revision, control)
        task, maps = self._task(snapshot), self.maps_factory()
        mode = task.intent.get('commute_mode')
        if not mode or not task.destination or not task.destination.confirmed or not task.destination.valid():
            raise IntentRejected('请先明确交通方式并确认有效目的地')
        start, changed = maps.calls, False
        initial_progress = task.progress.copy()
        saved_result = None
        for item in self._items(snapshot, ids, limit=2):
            if valid_route(task, item.listing_id):
                continue
            origin = task.locations.get(item.listing_id)
            if not origin or not origin.confirmed or not origin.valid():
                task.progress = [*task.progress[-10:], f'候选{item.listing_id}缺少有效起点，未计算通勤']
                continue
            key = commute_inputs(task, item.listing_id)
            if key is None or (allow_route is not None and not allow_route(key, task.routes.get(item.listing_id))):
                continue
            try:
                route = maps.route(item.listing_id, origin, task.destination, mode.value, task.departure, control)
            except MapUnavailable as exc:
                route = RouteEvidence(candidate_id=item.listing_id, origin_ref=origin.ref,
                    destination_ref=task.destination.ref, mode=mode.value, departure=task.departure,
                    status='unavailable', message=str(exc), expires_at=time.time() + 60)
            except (SearchDeadlineExceeded, SearchBudgetExceeded):
                task.progress = [*task.progress[-10:], '路线预算已用尽，部分候选待核验']
                break
            task.routes[item.listing_id] = route
            changed = True
            if checkpoint_each:
                task.counters['map_http'] = task.counters.get('map_http', 0) + maps.calls - start
                saved_result = self._save(scope, snapshot, task, control)
                # Carry forward our own revision. Reloading here could adopt a
                # concurrent revision and pair it with stale route inputs.
                snapshot = snapshot.model_copy(update={'revision': saved_result['revision']})
                start, changed = maps.calls, False
                initial_progress = task.progress.copy()
        if changed or task.progress != initial_progress:
            task.counters['map_http'] = task.counters.get('map_http', 0) + maps.calls - start
            return self._save(scope, snapshot, task, control)
        return saved_result if saved_result is not None else task_result(snapshot)

    def transit_access(self, scope, ids, *, expected_revision, control):
        snapshot = self._load(scope, expected_revision, control)
        task, maps = self._task(snapshot), self.maps_factory()
        if not any(task.intent.get(key) for key in ('near_metro', 'metro_walk_seconds', 'metro_walk_meters')):
            raise IntentRejected('用户未提出地铁要求，无需核验')
        start, changed = maps.calls, False
        for item in self._items(snapshot, ids, limit=2):
            origin = task.locations.get(item.listing_id)
            if not origin or not origin.confirmed or not origin.valid():
                continue
            cached = task.transit.get(item.listing_id)
            if cached and cached.valid() and cached.origin_ref == origin.ref:
                continue
            evidence = TransitEvidence(candidate_id=item.listing_id, origin_ref=origin.ref,
                                       expires_at=time.time() + 1800, source='amap')
            choices, stopped = [], False
            try:
                for station in maps.stations(origin, control)[:2]:
                    route = maps.route(item.listing_id, origin, station, 'walking', '', control)
                    if route.valid() and route.duration_seconds is not None:
                        choices.append((station, route))
            except MapUnavailable as exc:
                evidence.message = str(exc)
                evidence.status = 'unavailable'
            except (SearchDeadlineExceeded, SearchBudgetExceeded):
                task.progress = [*task.progress[-10:], '地铁核验预算已用尽，部分候选待核验']
                stopped = True
            if choices:
                station, route = min(choices, key=lambda pair: (pair[0].precision != 'entrance', pair[1].duration_seconds))
                evidence = evidence.model_copy(update={'status': 'ok', 'station': station,
                    'walking_seconds': route.duration_seconds, 'walking_meters': route.distance_meters,
                    'source_url': route.source_url})
            elif stopped:
                break
            task.transit[item.listing_id] = evidence
            changed = True
            if stopped:
                break
        task.counters['map_http'] = task.counters.get('map_http', 0) + maps.calls - start
        return self._save(scope, snapshot, task, control) if changed or task.progress != self._task(snapshot).progress else task_result(snapshot)
