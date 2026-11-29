"""Canonical, evidence-based presentation for multi-condition tasks."""
from __future__ import annotations

from urllib.parse import urlsplit

from rent_agent.rental.evaluate import evaluate_task, valid_route
from rent_agent.rental.projection import task_result

LABELS = {'has_elevator': '电梯要求', 'has_private_bathroom': '独立卫浴',
          'max_rent': '最高月租', 'room': '租住类型', 'deposit_months': '押金月数',
          'deposit_amount': '押金金额', 'payment_months': '付款周期', 'commute_seconds': '通勤时长',
          'commute_mode': '通勤方式', 'near_metro': '近地铁', 'metro_walk_meters': '到地铁入口步行距离',
          'metro_walk_seconds': '到地铁入口步行时间', 'districts': '明确区域', 'unsupported': '未支持要求'}


def _label(value):
    return str(value).replace('\n', ' ').replace('\r', ' ').replace('[', '［').replace(']', '］').replace('<', '＜').replace('>', '＞')[:240]


def _value(key, value):
    if value is None:
        return '未知'
    if key in ('max_rent', 'deposit_amount'):
        return f'{value}元' + ('/月' if key == 'max_rent' else '')
    if key == 'payment_months':
        return f'每{value}个月付租'
    if key == 'deposit_months':
        return f'{value}个月租金'
    if key in ('commute_seconds', 'metro_walk_seconds'):
        return f'{value}秒'
    if key == 'metro_walk_meters':
        return f'{value}米'
    return {'yes': '有', 'no': '无', 'transit': '公共交通', 'walking': '步行', 'bicycling': '骑行', 'requested': '需要；以明确步行条件为准，未给出标准则待补充'}.get(value, _label(value))


def render_task(snapshot, selected_ids=()):
    task = snapshot.task
    projection = task_result(snapshot)
    evaluations = evaluate_task(task, snapshot.candidates)
    judgments = {row.candidate_id: row for row in evaluations}
    items = {row.listing_id: row for row in snapshot.candidates}
    groups = projection['task']['counts']
    lines = [f'本次采样：符合全部硬约束：{groups["matched"]}；待核验：{groups["pending"]}；不符合：{groups["rejected"]}。']
    lines.append('以下判定只依据已取得的来源证据；偏好是否满足另行说明。')
    if task.intent.city or task.intent.districts:
        lines.append('搜索要求：' + ' / '.join([value for value in [task.intent.city, *task.intent.districts] if value]) + '。')
    if task.intent.anchor_text:
        lines.append('位置锚点：' + _label(task.intent.anchor_text) + '；' +
                     ('已确认：' + _label(task.destination.name) if task.destination else '位置待解析或确认') + '。')
    if task.departure:
        lines.append('通勤出发时点：' + _label(task.departure) + '（Asia/Shanghai）。')
    for condition in task.intent.conditions:
        strength = {'hard': '硬约束', 'preference': '偏好', 'unspecified': '强度待明确'}[condition.strength]
        op = '≤' if condition.operator == 'lte' else ''
        lines.append(f'- {LABELS[condition.key]} [{strength}]：{op}{_value(condition.key, condition.value)}。')
    for unsupported in task.intent.unsupported:
        lines.append(f'- 扩展要求：{_label(unsupported.text)}（{unsupported.strength}），按各房源资料逐项核验。')
    if projection['missing_fields']:
        lines.append('需要补充：' + '；'.join(projection['missing_fields']) + '。')
    for target, options in list(task.location_options.items())[-3:]:
        lines.append('待选择的位置（' + _label(target) + '）：')
        for index, option in enumerate(options[:5], 1):
            lines.append(f'{index}. {_label(option.name)}｜{_label(option.city)} {_label(option.district)}｜位置引用 {option.ref}')
    selected = list(dict.fromkeys(selected_ids)) if selected_ids else [row.candidate_id for row in evaluations if row.group != 'rejected'][:task.intent.top_k]
    names = {'matched': '符合当前硬约束', 'pending': '待核验，尚不能确认符合全部硬约束', 'rejected': '不符合硬约束，已排除推荐'}
    for key in selected[:10]:
        item, result = items[key], judgments[key]
        lines.append(f'\n- {_label(item.title)}｜月租 {item.monthly_rent} 元｜来源 {_label(item.source_platform)}｜ID {key}')
        lines.append('  判定：' + names[result.group] + '。')
        url = item.source_url
        parsed = urlsplit(url)
        if parsed.scheme in ('https', 'http') and parsed.hostname and not any(c in url for c in ('\n', '\r', ')', '<', '>')):
            lines.append(f'  [查看来源]({url})')
        for decision in result.decisions:
            state = {'satisfied': '满足', 'not_satisfied': '不满足', 'not_evaluated': '待核验'}[decision.state]
            actual = '；证据值：' + _value(decision.key, decision.actual) if decision.actual is not None else '；' + decision.reason
            label = _label(decision.expected) if decision.key == 'unsupported' else LABELS[decision.key]
            lines.append(f'  {label}（{decision.strength}）：{state}{actual}。')
        origin = task.locations.get(key)
        if origin:
            lines.append(f'  路线起点参考：{_label(origin.name)}，精度{origin.precision}；非房门到公司的耗时保证。')
        route = valid_route(task, key)
        if route:
            lines.append(f'  地图估算：{route.duration_seconds}秒，方式{_value("commute_mode", route.mode)}' +
                         ('，含打车段，不能视为纯公共交通满足。' if route.includes_taxi else '。'))
        transit = task.transit.get(key)
        if transit and transit.valid() and transit.station and transit.station.valid() and origin and origin.ref == transit.origin_ref:
            lines.append(f'  地铁参考点：{_label(transit.station.name)}（{transit.station.precision}），步行{transit.walking_seconds}秒/{transit.walking_meters}米；{transit.coverage}。')
    if task.scope_plan:
        lines.append('\n规划搜索范围：' + '、'.join(f'{row.city}{row.district}' for row in task.scope_plan.queries) + '。' + task.scope_plan.coverage_note)
    for coverage in task.coverage[-6:]:
        lines.append(f'已采样：{coverage.city}{coverage.district}，停止原因{coverage.stop_reason}，时间{coverage.captured_at}。')
        for source in coverage.sources:
            lines.append(f'来源{_label(source.get("platform", ""))}：{_label(source.get("status", "unknown"))}。')
    lines.extend(task.progress[-4:])
    lines.append(projection['task']['sort'] + '。')
    lines.extend(projection['limitations'])
    return '\n'.join(lines)
