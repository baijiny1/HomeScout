"""Imported workspace adapters over the existing evaluator and map services."""
from __future__ import annotations

import re
import time
from dataclasses import replace

from rent_agent.models.dynamic import SourcePassage
from rent_agent.models.evidence import AttributeEvidence
from rent_agent.models.imported import CandidateView
from rent_agent.rental.dynamic import apply_assessments, assessment_actions, evidence_bundle
from rent_agent.rental.commute_batch import physical_slots, query_routes
from rent_agent.rental.dual_commute import forget_origin, run_dual_routes
from rent_agent.rental.evaluate import commute_inputs, evaluate_task, valid_route
from rent_agent.rental.frontier import action_frontier
from rent_agent.rental.intent import (
    IntentRejected,
    station_only_address,
    validate_intent_patch,
    validate_partial_conditions,
)
from rent_agent.rental.service import RentalTaskService


def permits_search_switch(user_text):
    return any(re.search(r'重新搜索|搜索新房源|开始搜索|自动找房|另外找房|找新房源', clause)
        and not re.search(r'不要|别(?!的)|先不|暂不|不用|不想|不需要|不必|不能|不允许|禁止|拒绝|无需|不是|不搜索|不找|假如|如果|假设|[?？]',
                          re.sub(r'(?:不能|不要|不)(?:超过|高于|多于)', '至多', clause))
        for clause in re.split(r'[，,。；;\n]', user_text))


def requests_supplied_comparison(user_text):
    """Check authorization for the comparison workspace before first import."""
    supplied = r'我(?:提供|上传|发|收集)|这(?:些|[一二三四五六七八九十几\d]+套|几份|几张)|[A-Za-z0-9]+房'
    return any(re.search(rf'(?:比较|对比|评估).{{0,16}}(?:{supplied})|(?:{supplied}).{{0,24}}(?:比较|对比|评估)', clause)
               and not re.search(r'不要|不比较|别(?:比较|对比|评估)|不需要|不必|不想|不能|暂不|先不|无需|不用|假如|如果|假设|[?？]', clause)
               for clause in re.split(r'[，,。；;\n]', user_text))


class ImportedMapAdapter:
    """Reuse POI discovery when geocoding a community only yields a district."""
    def __init__(self, client):
        self.client = client

    def __getattr__(self, name):
        return getattr(self.client, name)

    def geocode(self, address, city, control):
        options = self.client.geocode(address, city, control)
        if options and any(option.precision != 'district' for option in options):
            return options
        return self.client.find(address, city, control)


def active_context(snapshot):
    comparison = snapshot.comparison
    if snapshot.active_mode != 'user_comparison' or comparison is None:
        return snapshot
    task = comparison.task.model_copy(deep=True)
    candidates = [_candidate_view(item, comparison.sources)
                  for item in comparison.candidates.values() if item.active]
    # Bridge current user-stated attributes into the existing map prerequisite API.
    # This is not a fresh online check: source and original capture time stay visible.
    for index, item in enumerate(candidates):
        original = comparison.candidates[item.listing_id]
        facts = {key: evidence.value for key, evidence in original.fields.items()
                 if evidence.status in ('stated', 'corrected') and key in AttributeEvidence.model_fields}
        if item.address and station_only_address(item.address):
            # Old snapshots may already have mapped a station tag as a property.
            candidates[index] = item.model_copy(update={'address': None})
            facts.pop('address', None)
            for evidence in (task.locations, task.location_options, task.routes, task.transit):
                evidence.pop(item.listing_id, None)
        task.attributes[item.listing_id] = AttributeEvidence(candidate_id=item.listing_id,
            source='用户资料声明，非实地核实', source_url=item.source_url,
            checked_at=max((fact.captured_at for fact in original.fields.values()), default=0),
            expires_at=time.time() + 3600, status='ok',
            conflicts=[key for key, fact in original.fields.items() if fact.status == 'conflict'],
            queried_fields=list(facts)[:5], **facts)
    return snapshot.model_copy(update={'task': task, 'candidates': candidates})


def _candidate_view(item, sources):
    from rent_agent.rental.importing import imported_candidate_id

    known = {passage.source_ref for passage in item.passages}
    recovered = []
    for ref in item.source_refs:
        source = sources.get(ref, {})
        if ref in known or source.get('kind') != 'text' or source.get('status') != 'complete':
            continue
        for excerpt in source.get('excerpts', []):
            # Old snapshots recorded source-wide excerpts. Recover only when
            # the candidate's deterministic ID proves the exact association.
            if excerpt and imported_candidate_id(ref, excerpt) == item.candidate_id:
                recovered.append(SourcePassage(source_ref=ref, text=excerpt))
                break
    if recovered:
        item = item.model_copy(update={'passages': [*recovered, *item.passages]})
    return CandidateView.from_imported(item)


def route_gap(task, candidate_id):
    route = task.routes.get(candidate_id)
    if route and route.status != 'ok' and commute_inputs(task, candidate_id) == (
        route.candidate_id, route.origin_ref, route.destination_ref, route.mode, route.departure
    ):
        return route
    return None


def comparison_result(snapshot, *, can_query_route=None, can_retry_source=None):
    context = active_context(snapshot)
    task = context.task
    decisions = evaluate_task(task, context.candidates)
    evaluation = {entry.candidate_id: entry for entry in decisions}
    items = []
    for item in context.candidates:
        row = item.model_dump()
        row.pop('passages', None)
        row.pop('evidence_version', None)
        if task.intent.unsupported:
            row['dynamic_evidence'] = evidence_bundle(task, item)
        route = valid_route(task, item.listing_id)
        row.update(evaluation=evaluation[item.listing_id].model_dump(),
            evidence={key: value.model_dump() for key, value in snapshot.comparison.candidates[item.listing_id].fields.items()},
            location=task.locations[item.listing_id].model_dump() if item.listing_id in task.locations else None,
            route=route.model_dump() if route else None,
            transit=task.transit[item.listing_id].model_dump() if item.listing_id in task.transit else None)
        gap = route_gap(task, item.listing_id)
        if gap:
            row['route_gap'] = {'status': gap.attempt or gap.status, 'message': gap.message}
        items.append(row)
    actions = [action for action in action_frontier(task, context.candidates, decisions, can_query_route=can_query_route, commute_limit=10)
               if action['tool'] not in ('rent_search', 'rent_details')]
    actions = assessment_actions(task, context.candidates) + actions
    imports = []
    for ref, source in snapshot.comparison.sources.items():
        status = source.get('status')
        if status not in ('pending', 'failed'):
            continue
        ready = status == 'pending' or (can_retry_source is not None and can_retry_source(ref))
        imports.append({'tool': 'rent_import', 'args': {'action': 'extract', 'source_refs': [ref]},
                        'reason': '继续处理同批资料' if ready else '请明确授权重试失败来源',
                        'status': 'ready' if ready else 'needs_user'})
    actions = [action for action in imports if action['status'] == 'ready'] + actions + [
        action for action in imports if action['status'] == 'needs_user']
    for item in context.candidates:
        if (task.intent.get('commute_seconds') or task.intent.get('near_metro')
                or task.intent.get('metro_walk_seconds') or task.intent.get('metro_walk_meters')) and not item.address:
            actions.append({'tool': 'rent_import', 'args': {'candidate_id': item.listing_id},
                            'reason': '请补充该房源地址，才能定位或查询地图', 'status': 'needs_user'})
    result = {'status': 'ok' if items else 'needs_import', 'revision': snapshot.revision,
        'message': '；'.join(snapshot.comparison.notes[-5:]),
        'requirements': task.intent.model_dump(), 'items': items, 'missing_fields': [],
        'task': {'intent': task.intent.model_dump(), 'counts': {group: sum(row.group == group for row in decisions)
            for group in ('matched', 'pending', 'rejected')}, 'next_actions': actions[:10],
            'destination': task.destination.model_dump() if task.destination else None,
            'location_options': {key: [option.model_dump() for option in options[:5]]
                                 for key, options in task.location_options.items()},
            'progress': task.progress[-6:], 'counters': task.counters,
            'import_sources': {ref: {'status': source.get('status'), 'filename': source.get('filename', ''),
                                     'message': source.get('message', '')}
                               for ref, source in snapshot.comparison.sources.items()}},
        'limitations': ['仅比较用户提供的房源；资料声明及地图估算不等于实地核验。']}
    if snapshot.comparison.dual_commute:
        from rent_agent.rental.dual_dialog import project_dual
        project_dual(result, snapshot.comparison, can_query_route)
    return result


class ComparisonTaskService(RentalTaskService):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        factory = self.maps_factory
        self.maps_factory = lambda: ImportedMapAdapter(factory())

    def execute(self, name, payload, scope, user_text, control, *, can_query_route=None, charge_route=None):
        revision = payload.get('expected_revision', self.store.load(scope).revision)
        if name == 'rent_refine':
            if 'intent' not in payload:
                raise IntentRejected('用户比较需求请通过intent修改，不能忽略旧式参数')
            return self.update_intent(scope, payload.get('intent', {}), expected_revision=revision,
                                      user_text=user_text, control=control)
        if name == 'rent_location':
            return self.locate(scope, payload['target'], expected_revision=revision, user_text=user_text,
                control=control, query=payload.get('query'), select_ref=payload.get('select_ref'))
        if name == 'rent_commute':
            return self.commute(scope, payload['candidate_ids'], expected_revision=revision, control=control,
                                can_query_route=can_query_route, charge_route=charge_route, people=payload.get('people'))
        if name == 'rent_transit_access':
            return self.transit_access(scope, payload['candidate_ids'], expected_revision=revision, control=control)
        if name in ('rent_search', 'rent_details'):
            raise IntentRejected('当前只比较用户房源，不能自动搜索或读取网页详情')
        snapshot = self._load(scope, revision, control)
        if name == 'rent_compare':
            import re
            selected = self._items(snapshot, payload['candidate_ids'], limit=10)
            action = payload.get('action', 'compare')
            if action == 'inspect':
                result = comparison_result(snapshot)
                result['items'] = [row for row in result['items'] if row['listing_id'] in payload['candidate_ids']]
                return result
            if action == 'assess':
                if 'expected_revision' not in payload or not payload.get('assessments'):
                    raise IntentRejected('提交判定必须提供当前expected_revision和assessments')
                if any(row.get('candidate_id') not in payload['candidate_ids'] for row in payload['assessments']):
                    raise IntentRejected('判定超出本批candidate_ids')
                task = snapshot.task.model_copy(deep=True)
                apply_assessments(task, snapshot.candidates, payload['assessments'])
                return self._save(scope, snapshot, task, control)
            if len(selected) < 2:
                raise IntentRejected('比较至少需要2套；单套资料核验请用inspect/assess')
            if len(selected) < len(snapshot.candidates):
                from rent_agent.rental.intent import number
                ordinal = re.search(r'前([一二三四五六七八九十\d]+)套', user_text)
                ordinal_match = bool(ordinal and number(ordinal.group(1)) == len(selected)
                    and [row.listing_id for row in snapshot.candidates[:len(selected)]] == payload['candidate_ids'])
                if not ordinal_match and not all(row.title in user_text or row.listing_id in user_text for row in selected):
                    raise IntentRejected('用户未明确缩小比较范围，不能遗漏其他候选')
            comparison = snapshot.comparison.model_copy(deep=True)
            if 'assessments' in payload:
                if 'expected_revision' not in payload:
                    raise IntentRejected('提交判定必须提供当前expected_revision')
                apply_assessments(comparison.task, snapshot.candidates, payload['assessments'])
            comparison.selected_ids = [row.listing_id for row in selected] if len(selected) < len(snapshot.candidates) else []
            with control.write_guard():
                saved = self.store.save_comparison(scope, revision, comparison)
            return comparison_result(saved)
        return comparison_result(snapshot)

    def _load(self, scope, revision, control):
        snapshot = super()._load(scope, revision, control)
        if snapshot.active_mode != 'user_comparison' or snapshot.comparison is None:
            raise IntentRejected('当前不是用户候选比较任务')
        return active_context(snapshot)

    def _save(self, scope, snapshot, task, control, candidates=None):
        comparison = snapshot.comparison.model_copy(deep=True)
        if comparison.dual_commute:
            for cid, origin in comparison.task.locations.items():
                updated = task.locations.get(cid)
                if not updated or updated.ref != origin.ref:
                    forget_origin(comparison, cid)
        comparison.task = task
        with control.write_guard():
            saved = self.store.save_comparison(scope, snapshot.revision, comparison)
        return comparison_result(saved)

    def update_intent(self, scope, patch, *, expected_revision, user_text, control, start_comparison=False, pending_sources=()):
        from rent_agent.rental.importing import ImportService, normal, register_pending_sources
        if start_comparison:
            original, comparison = ImportService(self.store)._load(scope, expected_revision, control)
            snapshot = active_context(original.model_copy(update={'comparison': comparison, 'active_mode': 'user_comparison'}))
        else:
            snapshot = self._load(scope, expected_revision, control)
        task = self._task(snapshot)
        before = task.intent
        register_pending_sources(snapshot.comparison, pending_sources)
        user_text = normal(user_text)
        for source in snapshot.comparison.sources.values():
            for excerpt in source.get('excerpts', []):
                user_text = user_text.replace(normal(excerpt), '')
        # A user's named-property correction is a fact, not a new global
        # budget/preference. Keep explicit requests and workplace clauses.
        labels = [item.label for item in snapshot.comparison.candidates.values() if item.active and len(item.label) >= 2]
        parts = re.split(r'([，,。；;\n])', user_text)
        for index in range(0, len(parts), 2):
            clause = parts[index]
            if (any(label in clause for label in labels)
                and re.search(r'月租|房租|租金|价格|押金|押.{1,4}付|电梯|独卫|卫浴|卫生间|整租|合租|面积', clause)
                and not re.search(r'预算|希望|期望|要求|必须|最好|不超过|以内|上限|最多|至多|优先|公司|工作|上班|通勤', clause)):
                parts[index] = ''
        user_text = ''.join(parts)
        # A place mentioned by a listing is not a user filter. In an imported
        # comparison, ignore ungrounded area guesses without losing a grounded budget.
        patch = dict(patch)
        for key in ('city', 'districts'):
            if key in patch:
                try:
                    validate_intent_patch(before, {key: patch[key]}, user_text)
                except IntentRejected:
                    patch.pop(key)
        task.intent, rejected = validate_partial_conditions(before, patch, user_text)
        after = task.intent
        task.departure = after.departure or ''
        if before.anchor_text != after.anchor_text or before.city != after.city:
            task.destination = None
            task.routes = {}
            task.location_options.pop('destination', None)
        if before.get('commute_mode') != after.get('commute_mode') or before.departure != after.departure:
            task.routes = {}
        result = self._save(scope, snapshot, task, control)
        if rejected:
            result.update(status='needs_clarification', message='已保留有依据的需求；以下条件的值、强度或原文引用需要澄清：' + '、'.join(rejected))
        return result

    def search(self, *args, **kwargs):
        raise IntentRejected('当前仅比较用户房源；新增搜索需要用户明确切换任务')

    def details(self, *args, **kwargs):
        raise IntentRejected('用户房源缺少的属性请补充资料，不自动访问网页')

    def commute(self, scope, ids, *, expected_revision, control, can_query_route=None, charge_route=None, people=None):
        # An expired request can still return cached facts and identify unsent candidates.
        snapshot = self._load(scope, expected_revision, replace(control, deadline=None))
        items = self._items(snapshot, ids, limit=10)
        if snapshot.comparison.dual_commute is not None:
            from rent_agent.rental.dual_render import dual_rows

            snapshot = run_dual_routes(self, scope, snapshot, ids, control, can_query_route, charge_route, people)
            if snapshot.active_mode != 'user_comparison' or not snapshot.comparison.dual_commute:
                raise IntentRejected('通勤任务已变更，请读取当前状态')
            active_ids = [cid for cid in ids if cid in snapshot.comparison.candidates
                          and snapshot.comparison.candidates[cid].active]
            result = self._map_result(snapshot, active_ids)
            result['commute_results'] = dual_rows(snapshot.comparison, active_ids)
            return result
        task = self._task(snapshot)
        if not task.intent.get('commute_mode') or not task.destination or not task.destination.confirmed or not task.destination.valid():
            raise IntentRejected('请先明确交通方式并确认有效目的地')
        pending = []
        cached = set()
        for item in items:
            key = commute_inputs(task, item.listing_id)
            if valid_route(task, item.listing_id):
                cached.add(item.listing_id)
            elif key and (can_query_route is None or can_query_route(key, task.routes.get(item.listing_id))):
                pending.append(key)

        def checkpoint(outcomes):
            nonlocal snapshot
            for route, count in outcomes:
                task.routes[route.candidate_id] = route
                task.counters['map_http'] = task.counters.get('map_http', 0) + count
            # Advance only our own revision; a concurrent replacement must win.
            with control.write_guard():
                comparison = snapshot.comparison.model_copy(update={'task': task})
                snapshot = self.store.save_comparison(scope, snapshot.revision, comparison)

        if pending:
            slots = physical_slots((self.store.path, scope.owner, scope.thread_id))
            query_routes(self.maps_factory(), task, pending, control, charge_route, checkpoint, slots=slots)
        result = self._map_result(snapshot, ids)
        summaries = []
        for item in items:
            candidate = item.listing_id
            route = valid_route(task, candidate)
            summary = {'candidate_id': candidate}
            if route:
                summary.update(status='cached' if candidate in cached else 'ok',
                               duration_seconds=route.duration_seconds, includes_taxi=route.includes_taxi)
            elif gap := route_gap(task, candidate):
                summary.update(status=gap.attempt or gap.status, message=gap.message)
            elif commute_inputs(task, candidate) is None:
                summary.update(status='needs_location', message='缺少有效起点')
            else:
                summary.update(status='pending', message='尚无有效路线')
            summaries.append(summary)
        result['commute_results'] = summaries
        return result

    def transit_access(self, scope, ids, *, expected_revision, control):
        super().transit_access(scope, ids, expected_revision=expected_revision, control=control)
        return self._map_result(self.store.load(scope), ids)

    def _map_result(self, snapshot, ids):
        result = comparison_result(snapshot)
        locations = self._task(active_context(snapshot)).locations
        missing = []
        for candidate_id in ids:
            origin = locations.get(candidate_id)
            if not origin or not origin.confirmed or not origin.valid():
                missing.append(candidate_id)
        if missing:
            message = '部分房源缺少有效起点，请先定位或确认地址。'
            result.update(status='needs_location', missing_location_ids=missing,
                          message=' '.join(filter(None, (result['message'], message))))
        return result
