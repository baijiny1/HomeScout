"""Bounded facts in both the model content and native structured artifact."""
from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from rent_agent.application import evaluate_candidates
from rent_agent.assistant.service import LIMITATIONS, sample_analysis
from rent_agent.models.rental import RentalSnapshot


class AnswerDraft(BaseModel):
    summary: str = Field(default='', max_length=600)
    candidate_ids: list[str] = Field(default_factory=list, max_length=10)
    reason_codes: dict[str, list[str]] = Field(default_factory=dict)
    model_config = {'extra': 'forbid'}


REASON_CODES = {'under_budget', 'known_room', 'unknown_room', 'known_area', 'lowest_in_sample'}


def validate_answer(text: str, snapshot: RentalSnapshot) -> list[str]:
    try:
        draft = AnswerDraft.model_validate_json(text.strip().removeprefix('```json').removesuffix('```').strip())
    except Exception:
        return ['expected_answer_draft']
    valid = ({key for key, item in snapshot.comparison.candidates.items() if item.active}
             if snapshot.active_mode == 'user_comparison' and snapshot.comparison is not None else
             {item.listing_id for item in snapshot.candidates} if snapshot.task is not None else
             {item.listing_id for item in evaluate_candidates(snapshot.candidates, snapshot.requirements)} if snapshot.requirements else set())
    errors = []
    if len(set(draft.candidate_ids)) != len(draft.candidate_ids) or not set(draft.candidate_ids) <= valid:
        errors.append('invalid_candidate')
    if not set(draft.reason_codes) <= set(draft.candidate_ids):
        errors.append('invalid_reason_candidate')
    if any(not set(codes) <= REASON_CODES for codes in draft.reason_codes.values()):
        errors.append('invalid_reason')
    # Free prose cannot introduce housing facts or reinterpret changed constraints.
    if not draft.candidate_ids and any(word in draft.summary for word in ('元', '最低', '地铁', '分钟', '押金', '保证', '已修改', '已调整')):
        errors.append('unverified_prose')
    return errors


def render_answer(draft: AnswerDraft, snapshot: RentalSnapshot) -> str:
    if snapshot.active_mode == 'user_comparison' and snapshot.comparison is not None:
        from rent_agent.rental.comparison_render import render_comparison
        return render_comparison(snapshot)
    if snapshot.task is not None:
        from rent_agent.rental.render import render_task
        return render_task(snapshot, draft.candidate_ids)
    rows = {item.listing_id: item for item in snapshot.candidates}
    if draft.candidate_ids:
        lines = ['以下房源来自当前采样，价格和存量请向来源核实。']
    elif snapshot.requirements is None:
        labels = {'city': '城市', 'district': '行政区', 'max_rent': '最高月租预算'}
        missing = [label for key, label in labels.items() if not snapshot.pending.get(key)]
        confirmed = ' / '.join(str(snapshot.pending[key]) for key in ('city', 'district') if snapshot.pending.get(key))
        lines = [('已记录：' + confirmed + '。' if confirmed else '') + '请补充' + '、'.join(missing) + '。']
    elif snapshot.batch is None:
        lines = ['当前条件已保存，尚无完成的房源采样；可按当前条件搜索或明确修改条件。']
    elif snapshot.batch.stop_reason == 'source_failed':
        lines = ['本次来源暂不可用，不能据此断言没有房源；可以稍后重试或明确选择其他已启用来源。']
    else:
        valid = evaluate_candidates(snapshot.candidates, snapshot.requirements)
        lines = [f'本次已保存 {len(snapshot.candidates)} 条采样，当前筛选得到 {len(valid)} 条推荐。可以明确修改条件或选择已有候选比较。']
    for item_id in draft.candidate_ids:
        item = rows[item_id]
        # Titles are untrusted source text, displayed as quoted labels only.
        title = item.title[:120].replace('\n', ' ').replace('[', '［').replace(']', '］')
        url = item.source_url
        parsed = urlsplit(url)
        safe = parsed.scheme in ('http', 'https') and parsed.hostname and not any(c in url for c in ('\n', ')', '<', '>'))
        lines.append(f'\n- {title}｜月租 {item.monthly_rent} 元｜来源 {item.source_platform}｜ID {item.listing_id}')
        if safe:
            lines.append(f'  [查看来源]({url})')
        lines.append(f'  租住类型：{item.room_type if item.room_type != "unknown" else "待确认"}；面积：{str(item.area_sqm) + "㎡" if item.area_sqm != "unknown" else "待确认"}。')
    if snapshot.requirements:
        query = snapshot.requirements
        lines.append(f'\n当前条件：{query.city} / {query.district}，最高月租 {query.max_rent} 元，租住类型 {query.room or "不限"}。')
    if snapshot.batch:
        sampled = snapshot.batch.query
        lines.append(f'原始采样条件：{sampled.city} / {sampled.district}，月租上限 {sampled.max_rent} 元，租住类型 {sampled.room or "不限"}，Top-K {sampled.top_k}。')
        if snapshot.requirements != sampled:
            lines.append('本轮仅重筛原有采样，未按新条件重新搜索；放宽预算或租住类型、增加数量时可能需要补查。')
        lines.append(f'本次采集停止原因：{snapshot.batch.stop_reason}；采集时间：{snapshot.batch.captured_at}。')
        for source in snapshot.batch.sources:
            lines.append(f'来源 {source.platform}：{source.status}。')
        analysis = sample_analysis(snapshot)
        lines.append(f'过滤说明：已采 {analysis["sample_count"]} 条，当前区域、租住类型和预算过滤后 {analysis["after_filter"]} 条（去重和Top-K前）。')
        hint = analysis['budget_hint']
        if hint:
            lines.append(f'仅对已有采样的建议：若你明确同意把月租上限改为 {hint["suggested_max_rent"]} 元，可看到 {hint["suggested_count"]} 条预算内候选；预算未自动修改，仍需按新条件确认或补查。')
    lines.extend(LIMITATIONS)
    return '\n'.join(lines)


def fallback_answer(snapshot: RentalSnapshot) -> str:
    if snapshot.active_mode == 'user_comparison' and snapshot.comparison is not None:
        from rent_agent.rental.comparison_render import render_comparison
        return render_comparison(snapshot)
    if snapshot.task is not None:
        from rent_agent.rental.render import render_task
        return render_task(snapshot)
    ids = [x.listing_id for x in evaluate_candidates(snapshot.candidates, snapshot.requirements)] if snapshot.requirements else []
    summary = '当前采样没有符合条件的候选；可检查来源状态或明确新的筛选条件。' if snapshot.batch else '请补充城市、行政区和最高月租预算，或明确希望如何修改条件。'
    return render_answer(AnswerDraft(summary=summary, candidate_ids=ids[:10]), snapshot)

MAX_RESULT_BYTES = 48 * 1024
_ROOT_FIELDS = {
    "status", "revision", "requirements", "pending", "recommendations", "items", "sources",
    "captured_at", "stop_reason", "limitations", "sample_count", "budget_hint",
    "after_filter", "missing_fields", "message", "error", "truncated",
    "sample_query", "sample_requires_search", "commute_results",
    'task', 'pending_candidates', 'rejected_candidates',
}


@dataclass(frozen=True)
class ToolResult:
    content: str
    artifact: dict


def build_result(payload: dict) -> ToolResult:
    truncated = bool(set(payload) - _ROOT_FIELDS)

    def sanitize(value, key="", depth=0):
        nonlocal truncated
        if depth > 7:
            truncated = True
            return None
        if isinstance(value, dict):
            if key == 'dynamic_evidence':
                # Never expose a usable digest beside clipped source clauses.
                # inspect can return a smaller candidate batch without changing selection.
                encoded = json.dumps(value, ensure_ascii=False)
                if len(encoded.encode('utf-8')) > 18000:
                    truncated = True
                    return {'unavailable': '该候选资料超出单次输出预算，请分批补充资料后核验'}
                return value
            if len(value) > 32:
                truncated = True
            return {str(k): sanitize(v, str(k), depth + 1) for k, v in list(value.items())[:32]}
        if isinstance(value, (list, tuple)):
            limit = {"recommendations": 10, "items": 5, "sources": 4}.get(key, 10)
            if len(value) > limit:
                truncated = True
            return [sanitize(item, depth=depth + 1) for item in value[:limit]]
        if isinstance(value, str):
            if key == "source_url":
                parsed = urlsplit(value)
                if len(value) > 2048 or parsed.scheme not in ("http", "https") or not parsed.hostname:
                    truncated = True
                    return None
                return value
            limit = 240 if key in ('title', 'raw') else 1000
            if len(value) > limit:
                truncated = True
                return value[:limit] + "…"
        return value

    data = {key: sanitize(value, key) for key, value in payload.items() if key in _ROOT_FIELDS}
    while True:
        data["truncated"] = truncated
        content = json.dumps(data, ensure_ascii=False, allow_nan=False)
        envelope = json.dumps({"content": content, "artifact": data}, ensure_ascii=False, allow_nan=False)
        if len(envelope.encode("utf-8")) <= MAX_RESULT_BYTES:
            return ToolResult(content, data)
        truncated = True
        for field_name in ('rejected_candidates', 'pending_candidates', "recommendations", "items", "sources", "limitations"):
            if data.get(field_name):
                data[field_name].pop()
                break
        else:
            data = {"status": "result_too_large", "message": "结果过大，请缩小查询范围", "truncated": True}
