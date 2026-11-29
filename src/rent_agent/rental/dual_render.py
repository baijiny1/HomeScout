"""Deterministic two-person commute judgments from the current comparison snapshot."""
from __future__ import annotations

import time

from rent_agent.rental.dual_commute import attempt_status, current_route, evidence_key, route_inputs
from rent_agent.rental.render import _label


_MODES = {'transit': '公共交通', 'walking': '步行', 'bicycling': '骑行'}
_GROUPS = {'matched': '满足', 'pending': '待核验', 'rejected': '不满足'}


def _cell(value):
    return _label(value).replace('|', '｜').replace('`', '｀')


def _elapsed(seconds):
    minutes, rest = divmod(seconds, 60)
    return (f'{minutes}分钟' if minutes or not rest else '') + (f'{rest}秒' if rest else '')


def _gap(comparison, who, cid, person):
    if person.unsupported_mode:
        return '暂不支持' + person.unsupported_mode
    if not person.mode:
        return '通勤方式待确认'
    origin = comparison.task.locations.get(cid)
    if not origin or not origin.confirmed or not origin.valid() or origin.precision == 'district':
        return '起点待确认或已过期'
    end = person.destination
    if not end or not end.confirmed or not end.valid() or end.precision == 'district':
        return '终点待确认或已过期'
    live = attempt_status(person, cid)
    if live:
        return '查询中' if live == 'running' else '排队中，尚未发送'
    route = person.routes.get(cid)
    inputs = route_inputs(comparison, who, cid)
    if not inputs:
        return '缺少已核实的房源起点或通勤条件'
    if route and evidence_key(route) == inputs:
        if route.status == 'ok' and route.expires_at <= time.time():
            return '路线证据已过期'
        return route.message or {'timed_out': '地图查询超时', 'not_started': '尚未开始',
                                 'failed': '地图查询失败'}.get(route.attempt, '缺少可核实的耗时')
    return '尚未取得当前路线'


def _person_result(comparison, who, cid):
    person = comparison.dual_commute.people[who]
    end = person.destination
    result = dict(destination=end.name if end else person.anchor_text, mode=person.mode,
                  departure=person.departure, limit_seconds=person.limit_seconds, duration_seconds=None,
                  distance_meters=None, difference_seconds=None, state='not_evaluated', summary='',
                  reason='', includes_taxi=False)
    route = current_route(comparison, who, cid)
    if route is None:
        result['reason'] = _gap(comparison, who, cid, person)
        return result
    result.update(duration_seconds=route.duration_seconds, distance_meters=route.distance_meters,
                  includes_taxi=route.includes_taxi, summary=route.summary)
    if route.includes_taxi and person.mode == 'transit':
        result['reason'] = '仅查到含打车段方案，纯公共交通耗时未知'
    elif person.limit_seconds is None:
        result['reason'] = '单程上限待确认'
    else:
        difference = route.duration_seconds - person.limit_seconds
        result['difference_seconds'] = difference
        result['state'] = 'not_satisfied' if difference > 0 else 'satisfied'
        if difference == 0:
            result['reason'] = '刚好满足'
        elif difference > 0:
            result['reason'] = '超出' + _elapsed(difference)
        else:
            result['reason'] = '满足，余量' + _elapsed(-difference)
    return result


def dual_rows(comparison, ids):
    rows = []
    if not comparison.dual_commute:
        return rows
    for cid in ids:
        item = comparison.candidates.get(cid)
        if not item or not item.active:
            continue
        origin = comparison.task.locations.get(cid)
        people = {who: _person_result(comparison, who, cid) for who in ('甲', '乙')}
        states = {p['state'] for p in people.values()}
        group = ('rejected' if 'not_satisfied' in states else 'matched' if states == {'satisfied'} else 'pending')
        rows.append(dict(candidate_id=cid, label=item.label, origin=origin.name if origin else '',
                         people=people, group=group))
    return rows


def dual_text(comparison, ids):
    rows = dual_rows(comparison, ids)
    if not rows:
        return ''
    headings = []
    for who, p in rows[0]['people'].items():
        limit = _elapsed(p['limit_seconds']) if p['limit_seconds'] is not None else '待确认'
        headings.append(f'{who} · {_MODES.get(p["mode"], "方式待确认")}至{_cell(p["destination"] or "待确认终点")}（上限{limit}）')
    lines = ['双人通勤 · 地图估算（单程）', '',
             f'| 房源及起点 | {headings[0]} | {headings[1]} | 双人通勤 |', '|---|---|---|---|']
    for row in rows:
        cells = []
        for who, p in row['people'].items():
            duration = '耗时未知' if p['duration_seconds'] is None else _elapsed(p['duration_seconds'])
            state = '待核验，' if p['state'] == 'not_evaluated' else '不满足，' if p['state'] == 'not_satisfied' else ''
            cells.append(f'{duration}，{state}{_cell(p["reason"])}')
        lines.append(f'| {_cell(row["label"])}（{_cell(row["origin"] or "起点待确认")}） | '
                     f'{cells[0]} | {cells[1]} | {_GROUPS[row["group"]]} |')
    for who, p in rows[0]['people'].items():
        departure = _cell(p['departure']).replace('T', ' ') + '（北京时间）' if p['departure'] else '未指定'
        if p['mode'] in ('bicycling', 'walking'):
            departure += '，该方式按静态路线估算'
        lines.append(f'- {who}的出发时刻：{departure}。')
    for row in rows:
        for who, p in row['people'].items():
            if p['duration_seconds'] is None:
                detail = _cell(p['reason'])
            else:
                detail = _cell(p['summary']) or _MODES.get(p['mode'], '方式待确认')
            if p['distance_meters'] is not None:
                detail += f'，{p["distance_meters"]}米'
            lines.append(f'- {_cell(row["label"])} / {who}：{_cell(row["origin"] or "待确认起点")} → '
                         f'{_cell(p["destination"] or "待确认终点")}，{detail}。')
    return '\n'.join(lines)
