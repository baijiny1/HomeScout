"""Canonical comparison and conditional advice from stored facts only."""
from __future__ import annotations

from rent_agent.rental.comparison import active_context, route_gap
from rent_agent.rental.evaluate import evaluate_task, valid_route
from rent_agent.rental.render import LABELS, _label, _value


def cell(value):
    return _label(value).replace('|', '｜').replace('`', '｀')


def render_comparison(snapshot):
    context = active_context(snapshot)
    comparison, task = snapshot.comparison, context.task
    rows = evaluate_task(task, context.candidates)
    by_id = {row.listing_id: row for row in context.candidates}
    duplicate_labels = {item.title for item in context.candidates
                        if sum(other.title == item.title for other in context.candidates) > 1}
    selected = set(comparison.selected_ids) if comparison.selected_ids else set(by_id)
    rows = [row for row in rows if row.candidate_id in selected]
    lines = ['以下仅比较你提供的房源；资料说明和地图估算不等于实地核验。']
    dual_groups = {}
    if comparison.dual_commute:
        from rent_agent.rental.dual_dialog import questions
        from rent_agent.rental.dual_render import dual_rows, dual_text
        ids = [item_id for item_id in by_id if item_id in selected]
        lines.extend(questions(comparison))
        for who, person in comparison.dual_commute.people.items():
            if person.location_options:
                options = '、'.join(cell(p.name) for p in person.location_options)
                lines.append(f'请确认{who}的工作地点：{options}。')
        lines.append(dual_text(comparison, ids))
        dual_groups = {entry['candidate_id']: entry['group'] for entry in dual_rows(comparison, ids)}
        for row in rows:
            groups = (row.group, dual_groups[row.candidate_id])
            row.group = 'rejected' if 'rejected' in groups else 'pending' if 'pending' in groups else 'matched'
    pending_sources = sum(source.get('status') in ('pending', 'failed') for source in comparison.sources.values())
    if pending_sources:
        lines.append(f'本批仍有{pending_sources}个来源未完成，以下是部分结果，尚未完成全部房源比较。')
        if any(source.get('status') == 'pending' for source in comparison.sources.values()):
            lines.append('如果待处理的原文字或截图已不可用，请重新发送缺失的资料。')
    if not rows:
        lines.append('尚无可比较的活跃房源，请提供房源文字或截图。')
    if task.intent.anchor_text:
        lines.append('工作地点：' + cell(task.intent.anchor_text) + ('（已定位）' if task.destination else '（位置待确认）'))
    if task.departure:
        lines.append('出发时点：' + cell(task.departure) + '（Asia/Shanghai）')
    if task.intent.city or task.intent.districts:
        lines.append('沿用区域要求：' + cell('/'.join(filter(None, [task.intent.city, *task.intent.districts]))))
    for condition in task.intent.conditions:
        lines.append(f'- {LABELS[condition.key]}（{condition.strength}）：{_value(condition.key, condition.value)}。')
    for condition in task.intent.unsupported:
        lines.append('- 扩展要求：' + cell(condition.text) + f'（{condition.strength}），按各房源资料逐项核验。')
    if rows:
        if duplicate_labels:
            lines.append('存在同名资料，当前分别保留；请明确是否为同一套房，关联或纠正时可引用下列编号。')
        lines.extend(['', '| 房源 | 月租 | 租住类型 | 押付 | 电梯 | 独立卫浴 | 通勤 | 判定 |',
                      '|---|---|---|---|---|---|---|---|'])
    names = {'matched': '满足已声明硬约束', 'pending': '待核验', 'rejected': '不满足硬约束'}
    for judgment in rows:
        item = by_id[judgment.candidate_id]
        original = comparison.candidates[item.listing_id]
        facts = {key: fact.value for key, fact in original.fields.items() if fact.status in ('stated', 'corrected')}
        deposit = (f"押{facts['deposit_months']}个月" if facts.get('deposit_months') is not None else
                   f"押金{facts['deposit_amount']}元" if facts.get('deposit_amount') is not None else '押金未知')
        payment = f"每{facts['payment_months']}个月付租" if facts.get('payment_months') else '付款周期未知'
        route = valid_route(task, item.listing_id)
        commute = '待核验'
        if route:
            qualifier = '地图估算，含打车段' if route.includes_taxi else '地图估算'
            commute = f'{route.duration_seconds}秒（{qualifier}）'
        elif gap := route_gap(task, item.listing_id):
            commute = cell(gap.message or '未取得有效路线')
        elif task.intent.get('commute_mode'):
            origin = task.locations.get(item.listing_id)
            if not origin or not origin.confirmed or not origin.valid():
                commute = '缺少有效起点'
        rent = f'{item.monthly_rent}元/月' if item.monthly_rent is not None else '未知'
        if dual_groups:
            commute = {'matched': '双方达标', 'pending': '待核验', 'rejected': '不满足'}[dual_groups[item.listing_id]]
        label = item.title + ('（编号' + item.listing_id + '）' if item.title in duplicate_labels else '')
        lines.append(f'| {cell(label)} | {rent} | {cell(item.room_type or "未知")} | {deposit}；{payment} | '
                     f'{_value("has_elevator", item.elevator)} | {_value("has_private_bathroom", item.private_bathroom)} | '
                     f'{commute} | {names[judgment.group]} |')
    for judgment in rows:
        item = by_id[judgment.candidate_id]
        lines.append('\n' + cell(item.title) + '：')
        for decision in judgment.decisions:
            state = {'satisfied': '满足', 'not_satisfied': '不满足', 'not_evaluated': '待核验'}[decision.state]
            actual = _value(decision.key, decision.actual) if decision.actual is not None else '未知'
            label = cell(decision.expected) if decision.key == 'unsupported' else LABELS.get(decision.key, decision.key)
            lines.append(f'- {label}：{state}；依据值：{actual}。')
            if decision.key == 'unsupported':
                lines.append('  ' + cell(decision.reason) + '。')
        original = comparison.candidates[item.listing_id]
        for fact in original.fields.values():
            source = comparison.sources.get(fact.source_ref, {})
            source_name = '截图 ' + source.get('filename', '') if source.get('kind') == 'image' else '用户文字'
            state = {'stated': '资料说明', 'corrected': '用户更正', 'conflict': '条款冲突', 'unclear': '待确认'}[fact.status]
            lines.append(f'- 依据（{cell(source_name)}）：{cell(fact.quote)}（{state}）。')
        if item.address:
            lines.append('- 资料地址：' + cell(item.address))
        location = task.locations.get(item.listing_id)
        if location:
            lines.append('- 路线起点精度：' + cell(location.precision) + '，不保证房门到公司的实际耗时。')
        transit = task.transit.get(item.listing_id)
        if (transit and transit.valid() and location and location.valid()
                and transit.origin_ref == location.ref and transit.station and transit.station.valid()):
            lines.append(f'- 地铁参考：{cell(transit.station.name)}（{cell(transit.station.precision)}），'
                         f'步行{_value("metro_walk_seconds", transit.walking_seconds)}／'
                         f'{_value("metro_walk_meters", transit.walking_meters)}；{cell(transit.coverage)}。')
    matched = [row for row in rows if row.group == 'matched']
    if not comparison.dual_commute and not task.intent.conditions and not task.intent.districts and not task.intent.unsupported:
        lines.append('\n尚未给出明确筛选要求，先展示资料差异；可补充预算、工作地点及优先考虑的条件。')
    elif pending_sources:
        lines.append('\n先完成剩余资料导入，再给出覆盖本批候选的推荐；当前表格仅供查看已知差异。')
    elif matched:
        lines.append('\n建议优先考虑：' + '、'.join(cell(by_id[row.candidate_id].title) for row in matched)
                     + '；这些房源在现有证据范围内满足已声明的硬约束，偏好与未知项请结合上表取舍。')
    elif rows:
        lines.append('\n当前没有已确认满足全部硬约束的房源；请先核对待核验项，或明确调整要求。')
    known_rent = [by_id[row.candidate_id] for row in matched if by_id[row.candidate_id].monthly_rent is not None]
    known_routes = [(valid_route(task, row.candidate_id), by_id[row.candidate_id]) for row in matched]
    known_routes = [(route, item) for route, item in known_routes if route is not None and not route.includes_taxi]
    if len(known_rent) >= 2:
        cheapest = min(known_rent, key=lambda item: item.monthly_rent)
        lines.append('若优先月租：' + cell(cheapest.title) + '在这些已知月租的符合项中更低；不代表整体最优。')
    if len(known_routes) >= 2:
        fastest = min(known_routes, key=lambda pair: pair[0].duration_seconds)[1]
        lines.append('若优先通勤：' + cell(fastest.title) + '在这些有效路线的符合项中耗时更短；请留意查询时点和起点精度。')
    if comparison.notes:
        lines.append(f'资料存在{len(comparison.notes)}项识别或归属提示，尚未确定的信息继续保留未知。')
    for source in comparison.sources.values():
        if source.get('status') == 'failed':
            filename = source.get('filename') if source.get('kind') == 'image' else None
            name = f'截图 {cell(filename)}，' if filename else ''
            lines.append('未完成的来源：' + name + cell(source.get('message', '资料提取失败')))
            if filename:
                lines.append(f'如需补齐，可回复「请重试截图 {cell(filename)}」。')
    for target, options in task.location_options.items():
        if not options:
            continue
        item = by_id.get(target)
        label = '工作地点' if target == 'destination' else f'{item.title}（房源起点）' if item else target
        lines.append('位置待确认：' + cell(label) + '。请回复确认的地点名称。')
        for i, option in enumerate(options[:5], 1):
            lines.append(f'{i}. {cell(option.name)}｜{cell(option.city)}｜引用 {cell(option.ref)}')
    lines.extend(cell(value) for value in task.progress[-4:])
    return '\n'.join(lines)
