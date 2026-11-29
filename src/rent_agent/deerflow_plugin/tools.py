"""Native rental capabilities, with host-bound identity and bounded execution."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from dataclasses import replace

from deerflow_extension_api import ModelTool, ToolContext
from jsonschema import Draft202012Validator

from rent_agent.deerflow_plugin.config import RentalPluginConfig
from rent_agent.deerflow_plugin.grounding import NeedsClarification
from rent_agent.deerflow_plugin.import_tools import declaration as import_declaration
from rent_agent.deerflow_plugin.import_tools import execute_import
from rent_agent.deerflow_plugin.output import build_result
from rent_agent.deerflow_plugin.run_context import RunLimitExceeded, current_binding
from rent_agent.deerflow_plugin.service import RentalService
from rent_agent.deerflow_plugin.state import CandidateUnavailable, RevisionConflict
from rent_agent.deerflow_plugin.task_tools import TaskToolAdapter, declarations, intent_schema
from rent_agent.models.dynamic import DynamicAssessment
from rent_agent.models.execution import SearchCancelled, SearchControl
from rent_agent.rental.comparison import (
    ComparisonTaskService,
    permits_search_switch,
    requests_supplied_comparison,
)
from rent_agent.rental.intent import IntentRejected
from rent_agent.rental.dual_dialog import PEOPLE, locate_person, names_both, questions, without_personal_conditions
from rent_agent.rental.maps import MapUnavailable
from rent_agent.rental.service import RentalTaskService
from rent_agent.scraper.scheduling import SchedulingPolicy

FIELDS = {
    "city": {"type": "string", "minLength": 2, "maxLength": 20},
    "district": {"type": "string", "minLength": 2, "maxLength": 30},
    "max_rent": {"type": "integer", "minimum": 1, "maximum": 99999},
    "room": {"type": ["string", "null"], "enum": ["整租", "合租", None]},
    "top_k": {"type": "integer", "minimum": 1, "maximum": 10},
}
REVISION = {"type": "integer", "minimum": 0, "maximum": 2147483647}


def _schema(properties, required):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def build_tools(service: RentalService, config: RentalPluginConfig | None = None, *, task_service=None, extraction_factory=None) -> tuple[ModelTool, ...]:
    cfg = config or RentalPluginConfig(enabled=True, storage_path=service.store.path)
    intent = intent_schema()
    task_adapter = TaskToolAdapter(task_service or RentalTaskService(service.store, service.settings,
                                   scheduling_policy=SchedulingPolicy(cfg.source_scheduling)))
    tools_decl = (
        ("rent_search", "普通区域预算查询兼容原参数。多条件任务通过intent提交本轮明确条件及原文quote，collect=false只保存；公司驱动可先保存再定位。已有多条件状态可空参数搜索；expand_scope仅补充未明确限定的区域。",
         _schema({**FIELDS, 'intent': intent, 'collect': {'type': 'boolean'},
                  'scope_ref': {'type': 'string', 'maxLength': 100}, 'expand_scope': {'type': 'boolean'},
                  "expected_revision": REVISION, "platforms": {
             "type": "array", "items": {"enum": ["lianjia", "58", "5i5j", "anjuke"]},
             "minItems": 1, "maxItems": 4, "uniqueItems": True}}, ["expected_revision"])),
        ("rent_refine", "只修改用户本轮明确提出的条件，并复用已有候选；需要换区域采集时返回 needs_search。",
         {**_schema({"expected_revision": REVISION, 'intent': intent, "patch": {
             **_schema(FIELDS, []), "minProperties": 1}}, ["expected_revision"]),
          'oneOf': [{'required': ['patch']}, {'required': ['intent']}]}),
        ("rent_compare", "比较候选，不联网。action=inspect按candidate_ids读取扩展要求的完整dynamic_evidence，不缩小最终比较范围；"
         "action=assess提交assessments，必须引用当前digest和该房源evidence_refs。语义判定来自资料，缺失/歧义/附加条件/冲突用not_evaluated及issue。"
         "未指定action则比较，用户房源2至10套，搜索候选2至5套。",
         _schema({"candidate_ids": {"type": "array", "items": {"type": "string", "maxLength": 64},
                                     "minItems": 1, "maxItems": 10, "uniqueItems": True},
                  'action': {'enum': ['compare', 'inspect', 'assess']},
                  'assessments': {'type': 'array', 'minItems': 1, 'maxItems': 100,
                                  'items': DynamicAssessment.model_json_schema()},
                  'expected_revision': REVISION}, ["candidate_ids"])),
        ("rent_analyze", "分析当前采样的来源、停止原因与约束影响，提出建议但不改变条件。",
         _schema({"expected_revision": REVISION}, ["expected_revision"])),
    ) + declarations(_schema, REVISION) + (import_declaration(_schema, REVISION),)

    def handler(name, schema):
        validator = Draft202012Validator(schema)

        async def execute(payload: Mapping, context: ToolContext):
            if not isinstance(payload, Mapping) or not validator.is_valid(dict(payload)):
                return build_result({"status": "invalid_input", "message": "工具参数不符合契约"})
            binding = current_binding()
            if (binding is None or binding.scope is None
                or context.principal.user_id != binding.scope.owner
                or context.thread_id != binding.scope.thread_id
                or context.settings.get("enabled") is not True):
                return build_result({"status": "invalid_context", "message": "缺少有效的宿主任务身份"})
            cancel = binding.worker_event()
            try:
                scope = binding.scope
                snapshot = await asyncio.to_thread(service.store.load, scope)
                supplied_comparison = snapshot.active_mode == 'user_comparison' or requests_supplied_comparison(binding.user_text)
                dual = snapshot.comparison.dual_commute if snapshot.active_mode == 'user_comparison' and snapshot.comparison else None
                if 'modes' in payload and not dual:
                    raise IntentRejected('请先在导入房源比较中说明甲乙各自的通勤条件')
                if supplied_comparison and 'intent' in payload and (dual or names_both(binding.user_text)):
                    payload = {**payload, 'intent': without_personal_conditions(payload['intent'])}
                if snapshot.task is not None or supplied_comparison or name == 'rent_import':
                    with binding.lock:
                        binding.max_tool_calls, binding.max_searches = cfg.max_complex_tool_calls, cfg.max_complex_searches
                binding.charge(search=name == "rent_search" and payload.get('collect', True))
                binding.max_extraction_requests = cfg.max_extraction_requests
                if name == 'rent_search' and supplied_comparison:
                    if not payload.get('collect', True):
                        adapter = ComparisonTaskService(service.store, service.settings)
                        result = await asyncio.to_thread(adapter.update_intent, scope, payload.get('intent', {}),
                            expected_revision=payload['expected_revision'], user_text=binding.user_text,
                            start_comparison=snapshot.active_mode != 'user_comparison',
                            pending_sources=tuple(source for source in binding.import_sources.values()
                                if source.ref in binding.pending_text_source_refs
                                or (source.kind == 'image' and source.message_id == binding.latest_user_message_id)),
                            control=SearchControl(cancel_event=cancel, commit_lock=binding.lock))
                        return build_result(result)
                    if not permits_search_switch(binding.user_text):
                        raise IntentRejected('当前只比较用户房源，新增搜索需要明确切换任务')
                    if snapshot.active_mode == 'user_comparison':
                        with SearchControl(cancel_event=cancel, commit_lock=binding.lock).write_guard():
                            snapshot = service.store.activate_search(scope, payload['expected_revision'])
                        payload = {**payload, 'expected_revision': snapshot.revision}
                if name == 'rent_import' or snapshot.active_mode == 'user_comparison':
                    binding.max_map_requests = cfg.max_map_requests
                    deadline = time.monotonic() + 24
                    if name == 'rent_commute' and binding.deadline is not None:
                        deadline = min(deadline, binding.deadline)
                    cancel_control = SearchControl(deadline=deadline, cancel_event=cancel,
                        commit_lock=binding.lock, request_guard=binding.charge_request)
                    async with asyncio.timeout(25):
                        if name == 'rent_import':
                            result = await execute_import(service, payload, binding, cancel_control, cfg, extraction_factory)
                        else:
                            adapter = ComparisonTaskService(service.store, service.settings,
                                maps_factory=task_adapter.service.maps_factory)
                            if dual and name in ('rent_location', 'rent_commute'):
                                missing = questions(snapshot.comparison)
                                if missing:
                                    raise IntentRejected(' '.join(missing))
                                allowed = binding.dual_route_people
                                if allowed == () or binding.evidence_only:
                                    raise IntentRejected('本轮使用已有路线，未发送地图请求')
                                if name == 'rent_location':
                                    target = payload['target']
                                    if target == 'destination':
                                        raise IntentRejected('请指定destination:甲或destination:乙')
                                    if target.startswith('destination:'):
                                        who = target.split(':', 1)[1]
                                        if allowed is not None and who not in allowed:
                                            raise IntentRejected('本轮未变更该人员的工作地点')
                                        result = await asyncio.to_thread(locate_person, adapter, scope, who,
                                            revision=payload['expected_revision'], user_text=binding.user_text,
                                            control=cancel_control, select_ref=payload.get('select_ref'))
                                        return build_result(result)
                                else:
                                    people = PEOPLE if allowed is None else allowed
                                    expected = {who: dual.people[who].mode for who in people}
                                    if payload.get('modes') != expected:
                                        raise IntentRejected(f'请按本轮人员和交通方式调用：{expected}')
                                    payload = {**payload, 'people': people}
                            result = await asyncio.to_thread(adapter.execute, name, dict(payload), scope,
                                                             binding.user_text, cancel_control,
                                                             can_query_route=binding.can_query_route,
                                                             charge_route=binding.charge_route)
                    return build_result(result)
                if task_adapter.handles(name, payload, snapshot):
                    binding.max_map_requests, binding.max_detail_requests = cfg.max_map_requests, cfg.max_detail_requests
                    binding.max_source_queries = cfg.max_source_queries
                    selected = payload.get('platforms')
                    if selected and not set(selected) <= set(cfg.sources.split(',')):
                        return build_result({'status': 'invalid_input', 'message': '该平台未由部署配置启用'})
                    if selected:
                        # Source selection is deployment-limited, never silently ignored.
                        adapter = TaskToolAdapter(RentalTaskService(service.store, replace(service.settings, sources=','.join(selected)),
                                         scheduling_policy=SchedulingPolicy(cfg.source_scheduling),
                                         maps_factory=task_adapter.service.maps_factory,
                                         details_factory=task_adapter.service.details_factory,
                                         collector=task_adapter.service.collector))
                    else:
                        adapter = task_adapter
                    deadline = time.monotonic() + max(cfg.search_budget_sec * .9, cfg.search_budget_sec - 1)
                    if binding.deadline is not None:
                        deadline = min(deadline, binding.deadline)
                    control = SearchControl(deadline=deadline, cancel_event=cancel, commit_lock=binding.lock,
                                            request_guard=binding.charge_request)
                    async with asyncio.timeout(cfg.search_budget_sec):
                        result = await asyncio.to_thread(adapter.execute, name, dict(payload), scope, binding.user_text, control)
                    current = await asyncio.to_thread(service.store.load, scope)
                    if current.task is not None:
                        with binding.lock:
                            binding.max_tool_calls, binding.max_searches = cfg.max_complex_tool_calls, cfg.max_complex_searches
                    return build_result(result)
                if name == "rent_search":
                    patch = {key: value for key, value in payload.items() if key in FIELDS}
                    query = await asyncio.to_thread(service.prepare_query, scope, patch,
                        expected_revision=payload['expected_revision'], user_text=binding.user_text,
                        control=SearchControl(cancel_event=cancel, commit_lock=binding.lock))
                    selected = payload.get("platforms")
                    if selected:
                        if not set(selected) <= set(cfg.sources.split(",")):
                            return build_result({"status": "invalid_input", "message": "该平台未由部署配置启用"})
                    search_service = RentalService(service.store,
                        replace(service.settings, sources=','.join(selected) if selected else cfg.sources),
                        scheduling_policy=SchedulingPolicy(cfg.source_scheduling))
                    # Leave a small response/commit margin before the host-facing timeout.
                    deadline = time.monotonic() + max(cfg.search_budget_sec * 0.9, cfg.search_budget_sec - 1)
                    if binding.deadline is not None:
                        deadline = min(deadline, binding.deadline)
                    control = SearchControl(deadline=deadline, cancel_event=cancel, commit_lock=binding.lock)
                    async with asyncio.timeout(cfg.search_budget_sec):
                        result = await asyncio.to_thread(
                            search_service.search, scope, query, expected_revision=payload["expected_revision"],
                            user_text=binding.user_text, control=control,
                        )
                elif name == "rent_refine":
                    result = await asyncio.to_thread(service.refine, scope, dict(payload["patch"]),
                                                     expected_revision=payload["expected_revision"], user_text=binding.user_text,
                                                     control=SearchControl(cancel_event=cancel, commit_lock=binding.lock))
                elif name == "rent_compare":
                    result = await asyncio.to_thread(service.compare, scope, list(payload["candidate_ids"]))
                else:
                    result = await asyncio.to_thread(service.analyze, scope, expected_revision=payload["expected_revision"])
                return build_result(result)
            except asyncio.CancelledError:
                binding.cancel()
                raise
            except TimeoutError:
                with binding.lock:
                    cancel.set()
                return build_result({"status": "time_budget", "message": "搜索预算已用尽，后续采集已请求停止"})
            except NeedsClarification as exc:
                return build_result({"status": "needs_clarification", "missing_fields": exc.fields, "message": exc.reason})
            except IntentRejected as exc:
                return build_result({'status': 'needs_clarification', 'message': str(exc)})
            except MapUnavailable as exc:
                return build_result({'status': 'unavailable', 'message': str(exc)})
            except RevisionConflict:
                return build_result({"status": "stale", "message": "条件版本已更新，请使用当前上下文重新决定下一步"})
            except CandidateUnavailable:
                return build_result({"status": "unavailable_candidate", "message": "候选不属于当前会话或已经失效"})
            except RunLimitExceeded as exc:
                return build_result({"status": "limit_reached", "message": str(exc)})
            except SearchCancelled:
                return build_result({"status": "cancelled", "message": "搜索已取消"})
            except Exception:
                return build_result({"status": "failed", "message": "租房工具执行失败；不能据此判断没有房源"})
            finally:
                binding.release_worker(cancel)

        return execute

    result = []
    for name, description, schema in tools_decl:
        # The pinned host requires fully inline object schemas, without references.
        result.append(ModelTool(name, description, schema, handler(name, schema),
                                group='rent-chat', response_format='content_and_artifact'))
    return tuple(result)
