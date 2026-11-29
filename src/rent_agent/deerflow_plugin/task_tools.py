"""Native schemas and dispatch for typed tasks; no additional Agent loop."""
from __future__ import annotations

from rent_agent.models.search_intent import SearchIntent
from rent_agent.rental.intent import IntentRejected, validate_intent_patch
from rent_agent.rental.maps import MapUnavailable
from rent_agent.rental.projection import task_result

NEW_TOOLS = {'rent_location', 'rent_details', 'rent_commute', 'rent_transit_access'}


def intent_schema():
    schema = SearchIntent.model_json_schema()
    definitions = schema.pop('$defs', {})
    schema['properties']['remove'] = {'type': 'array', 'maxItems': 10,
        'items': {'enum': definitions['Condition']['properties']['key']['enum']}, 'uniqueItems': True}
    schema['minProperties'] = 1
    schema['properties']['remove_unsupported'] = {'type': 'array', 'maxItems': 10,
        'items': {'type': 'string', 'minLength': 1, 'maxLength': 300},
        'description': '撤回已记录的未支持要求，值为原要求全文；本轮用户必须明确取消该要求。'}
    def inline(value, seen=()):
        if isinstance(value, list):
            return [inline(item, seen) for item in value]
        if not isinstance(value, dict):
            return value
        if '$ref' in value:
            ref = value['$ref']
            if not ref.startswith('#/$defs/') or ref in seen:
                raise ValueError('Only non-recursive local typed schemas may be inlined')
            return inline({**definitions[ref.removeprefix('#/$defs/')],
                           **{key: child for key, child in value.items() if key != '$ref'}}, (*seen, ref))
        return {key: inline(child, seen) for key, child in value.items()}
    return inline(schema)


def declarations(schema, revision):
    ids = {'type': 'array', 'items': {'type': 'string', 'minLength': 1, 'maxLength': 64},
           'minItems': 1, 'maxItems': 2, 'uniqueItems': True}
    return (
        ('rent_location', '解析或确认目的地/房源位置。target为destination或当前候选ID。先检索返回位置选项，再依据用户明确选择select_ref确认；不接受坐标。房源查询词仅用已核实地址或用户原文。',
         schema({'expected_revision': revision, 'target': {'type': 'string', 'minLength': 1, 'maxLength': 64},
                 'query': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                 'select_ref': {'type': 'string', 'minLength': 1, 'maxLength': 100}}, ['expected_revision', 'target'])),
        ('rent_details', '按需补查当前候选的房源级租住类型、押金、支付周期或地址。只接受候选ID，不接受URL；已有有效证据直接复用。缺失/冲突不等于满足。',
         schema({'expected_revision': revision, 'candidate_ids': {**ids, 'maxItems': 4},
                 'fields': {'type': 'array', 'items': {'enum': ['room_type', 'deposit_months', 'deposit_amount', 'payment_months', 'address']},
                            'minItems': 1, 'maxItems': 5, 'uniqueItems': True}}, ['expected_revision', 'candidate_ids', 'fields'])),
        ('rent_commute', '导入房源每批最多10套，自动找房最多2套。双人比较传本轮查询人员及其已确认方式modes。限时变更复用原耗时。',
         schema({'expected_revision': revision, 'candidate_ids': {**ids, 'maxItems': 10},
                 'modes': {**schema({who: {'enum': ['transit', 'walking', 'bicycling']}
                                     for who in ('甲', '乙')}, []), 'minProperties': 1}},
                ['expected_revision', 'candidate_ids'])),
        ('rent_transit_access', '仅在有地铁要求时核验最多2套候选的站点/入口步行信息。直线距离和广告不能替代步行路线；无阈值不擅自认定近地铁。',
         schema({'expected_revision': revision, 'candidate_ids': ids}, ['expected_revision', 'candidate_ids'])),
    )


class TaskToolAdapter:
    def __init__(self, service):
        self.service = service

    @staticmethod
    def handles(name, payload, snapshot):
        return snapshot.task is not None or 'intent' in payload or name in NEW_TOOLS

    def execute(self, name, payload, scope, user_text, control):
        revision = payload.get('expected_revision')
        snapshot = self.service.store.load(scope)
        if revision is None and name == 'rent_compare':
            revision = snapshot.revision
        try:
            return self._execute(name, payload, scope, user_text, control, revision)
        except MapUnavailable as exc:
            current = self.service.store.load(scope)
            if current.task is not None and current.revision == revision:
                task = current.task.model_copy(deep=True)
                task.progress = [*task.progress[-10:], str(exc)]
                with control.write_guard():
                    self.service.store.save_task(scope, revision, task)
            raise

    def _execute(self, name, payload, scope, user_text, control, revision):
        if name == 'rent_search':
            result = None
            if 'intent' not in payload and any(key in payload for key in ('city', 'district', 'max_rent', 'room', 'top_k')):
                raise IntentRejected('多条件任务的需求变化请通过intent提交，不能忽略旧式参数')
            if 'intent' in payload:
                if any(key in payload for key in ('city', 'district', 'max_rent', 'room', 'top_k')):
                    snapshot = self.service._load(scope, revision, control)
                    proposed = validate_intent_patch(self.service._task(snapshot).intent, payload['intent'], user_text)
                    equivalents = {'city': proposed.city, 'district': proposed.districts[0] if len(proposed.districts) == 1 else None,
                        'max_rent': proposed.get('max_rent').value if proposed.get('max_rent') else None,
                        'room': proposed.get('room').value if proposed.get('room') else None, 'top_k': proposed.top_k}
                    for key, expected in equivalents.items():
                        if key in payload and payload[key] != expected and not (
                            key == 'city' and isinstance(payload[key], str) and isinstance(expected, str)
                            and payload[key].removesuffix('市') == expected.removesuffix('市')):
                            raise IntentRejected('旧参数与intent存在冲突，请只保留同一套明确需求')
                result = self.service.update_intent(scope, payload['intent'], expected_revision=revision,
                                                    user_text=user_text, control=control)
                revision = result['revision']
                if result.get('status') == 'needs_clarification':
                    return result
            snapshot = self.service.store.load(scope)
            task = snapshot.task
            if task is None:
                raise IntentRejected('请先提交明确的结构化需求')
            if payload.get('scope_ref') and (not task.scope_plan or payload['scope_ref'] != task.scope_plan.ref):
                raise IntentRejected('搜索范围引用已失效或不属于当前任务')
            enough = bool(task.intent.get('max_rent') and ((task.intent.city and task.intent.districts)
                          or (task.destination and task.destination.confirmed)))
            if not payload.get('collect', True) or not enough:
                return result or task_result(snapshot)
            return self.service.search(scope, expected_revision=revision, control=control,
                                       expand_scope=payload.get('expand_scope', False))
        if name == 'rent_refine':
            if 'intent' not in payload:
                raise IntentRejected('多条件任务请通过intent更新需求；不得绕过当前权威状态')
            return self.service.update_intent(scope, payload['intent'], expected_revision=revision,
                                              user_text=user_text, control=control)
        if name == 'rent_location':
            return self.service.locate(scope, payload['target'], expected_revision=revision, user_text=user_text,
                                       control=control, query=payload.get('query'), select_ref=payload.get('select_ref'))
        if name == 'rent_details':
            return self.service.details(scope, payload['candidate_ids'], payload['fields'], expected_revision=revision, control=control)
        if name == 'rent_commute':
            return self.service.commute(scope, payload['candidate_ids'], expected_revision=revision, control=control)
        if name == 'rent_transit_access':
            return self.service.transit_access(scope, payload['candidate_ids'], expected_revision=revision, control=control)
        snapshot = self.service._load(scope, revision, control)
        if snapshot.task is None:
            raise IntentRejected('当前没有多条件任务')
        if name == 'rent_compare':
            selected = self.service._items(snapshot, payload['candidate_ids'], limit=5)
            action = payload.get('action', 'compare')
            if action == 'assess' or 'assessments' in payload:
                from rent_agent.rental.dynamic import apply_assessments
                if 'expected_revision' not in payload or not payload.get('assessments'):
                    raise IntentRejected('提交判定必须提供当前expected_revision和assessments')
                if any(row.get('candidate_id') not in payload['candidate_ids'] for row in payload['assessments']):
                    raise IntentRejected('判定超出本批candidate_ids')
                task = snapshot.task.model_copy(deep=True)
                apply_assessments(task, snapshot.candidates, payload['assessments'])
                return self.service._save(scope, snapshot, task, control)
            if action != 'inspect' and len(selected) < 2:
                raise IntentRejected('比较至少需要2套；单套核验请用inspect/assess')
            projected = task_result(snapshot.model_copy(update={'candidates': selected}), display_limit=5)
            rows = {row['listing_id']: row for key in ('recommendations', 'pending_candidates', 'rejected_candidates') for row in projected[key]}
            return {'status': 'ok', 'revision': snapshot.revision, 'items': [rows[key] for key in payload['candidate_ids']]}
        return task_result(snapshot)
