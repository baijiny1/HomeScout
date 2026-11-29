"""Bounded facts shared by tools, context and canonical output."""
from __future__ import annotations

from rent_agent.rental.dynamic import assessment_actions, evidence_bundle
from rent_agent.rental.evaluate import evaluate_task
from rent_agent.rental.frontier import action_frontier


def task_result(snapshot, *, display_limit=None):
    task = snapshot.task
    if task is None:
        raise ValueError('Multi-condition state is required')
    limit = task.intent.top_k if display_limit is None else min(10, max(1, display_limit))
    evaluations = evaluate_task(task, snapshot.candidates)
    items = {item.listing_id: item for item in snapshot.candidates}
    groups = {'matched': [], 'pending': [], 'rejected': []}
    for result in evaluations:
        row = items[result.candidate_id].model_dump()
        if task.intent.unsupported:
            row['dynamic_evidence'] = evidence_bundle(task, items[result.candidate_id])
        row.update(evaluation=result.model_dump(),
                   attributes=task.attributes[result.candidate_id].model_dump() if result.candidate_id in task.attributes else None,
                   location=task.locations[result.candidate_id].model_dump() if result.candidate_id in task.locations else None,
                   route=task.routes[result.candidate_id].model_dump() if result.candidate_id in task.routes else None,
                   transit=task.transit[result.candidate_id].model_dump() if result.candidate_id in task.transit else None)
        groups[result.group].append(row)
    missing = []
    if not task.intent.get('max_rent'):
        missing.append('最高月租预算')
    if (not task.intent.city or not task.intent.districts) and not task.destination:
        missing.append('明确搜索区域，或解析并确认位置锚点')
    if task.intent.get('commute_seconds') and not task.intent.get('commute_mode'):
        missing.append('通勤交通方式')
    status = 'needs_clarification' if missing else 'needs_search' if not snapshot.candidates else 'ok'
    return {
        'status': status, 'revision': snapshot.revision,
        'requirements': task.intent.model_dump(),
        'recommendations': groups['matched'][:limit],
        'pending_candidates': groups['pending'][:limit],
        'rejected_candidates': groups['rejected'][:limit],
        'missing_fields': missing,
        'task': {
            'intent': task.intent.model_dump(), 'scope_plan': task.scope_plan.model_dump() if task.scope_plan else None,
            'coverage': [row.model_dump() for row in task.coverage[-6:]],
            'destination': task.destination.model_dump() if task.destination else None,
            'location_options': {key: [p.model_dump() for p in value[:5]] for key, value in list(task.location_options.items())[-3:]},
            'progress': task.progress[-6:], 'counters': dict(task.counters),
            'next_actions': assessment_actions(task, snapshot.candidates) + action_frontier(task, snapshot.candidates, evaluations),
            'counts': {key: len(rows) for key, rows in groups.items()},
            'sort': '先分符合/待核验/不符合组；组内按已核实满足的明确偏好项数降序，再按月租升序；无综合加权评分',
        },
        'limitations': ['仅代表已记录范围和本次采样，非完整通勤圈或最优证明。',
                        '来源发布信息与地图估算需进一步核实；未知、不支持条件不等于满足。'],
    }
