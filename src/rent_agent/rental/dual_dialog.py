"""Bind commute changes to the people named in the host's current message."""
from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal

from rent_agent.models.imported import DualCommute
from rent_agent.rental.intent import IntentRejected, affirmative_mentions, number

PEOPLE = ('甲', '乙')
CHOICES = '公共交通、骑行或步行'
_PAIR = r'我们(?:两个|俩)[都均]?|我们都|两个?人[都均]?|双方[都均]?|甲[和与、]?乙[都均]?'
_OWNER = re.compile(rf'^(?:确认[，,]?\s*|是|只有|但|另外|还有|然后)*({_PAIR}|我(?:的)?(?:对象|伴侣|爱人)|我(?!们)|甲|乙)')
_MOVE = re.compile(r'(?:公司|单位|办公地点|工作地点|工作地址).{0,6}(?:搬|换|迁|改到)|(?:搬|换|更换|变更).{0,4}(?:公司|单位|工作地点|办公地点|地址)')
_LIMIT = re.compile(r'(\d+(?:\.\d+)?|[零一二两三四五六七八九十百]+)\s*(分钟|小时|秒)')
_MODES = {'公共交通': 'transit', '公交': 'transit', '地铁': 'transit', '自行车': 'bicycling',
          '骑车': 'bicycling', '骑行': 'bicycling', '单车': 'bicycling', '步行': 'walking',
          '走路': 'walking'}
_METHOD = re.compile('电动自行车|电动车|电瓶车|网约车|摩托车|开车|自驾|驾车|打车|出租车|班车|轮渡|滑板|直升机|'
                     + '|'.join(_MODES))
_PLACE = re.compile(r'(?:工作地点|办公地点|工作地址|公司地址)(?:现在)?(?:改为|换到|改到|搬到|是|为|在)|'
                    r'(?:公司|单位)(?:搬到|迁到|换到|在)|(?:上班地点是|通勤到|去|前往|^在)')
_IGNORE = re.compile(r'如果|假如|假设|暂不|先不|不想|别改|不要改|不用改|不换|不改|不坐|不骑|不乘|[？?]')


def _role(line):
    match = _OWNER.match(line)
    if not match:
        return (), line
    token = match[1]
    owners = PEOPLE if re.fullmatch(_PAIR, token) else ('甲',) if token in ('我', '甲') else ('乙',)
    return owners, line[match.end():].strip()


def _departure(text):
    date = re.search(r'(\d{4})[-年](\d{1,2})[-月](\d{1,2})日?', text)
    if not date:
        return None
    clock = re.search(r'(下午|晚上|上午|早上)?\s*(\d{1,2})(?:[:：](\d{2})|点(?:整|半|(\d{1,2})分?)?)', text[date.end():])
    if not clock:
        return None
    hour = int(clock[2])
    if clock[1] in ('下午', '晚上') and hour < 12:
        hour += 12
    try:
        return datetime(*map(int, date.groups()), hour,
                        int(clock[3] or clock[4] or (30 if '半' in clock[0] else 0))).isoformat(timespec='minutes')
    except ValueError:
        return None


def _invalidate(person):
    person.revision += 1
    person.routes.clear()
    person.attempts.clear()


def _anchor(line):
    found = _PLACE.search(line)
    if not found:
        return ''
    place = re.split(r'上班|办公$|通勤$|(?:单程)?(?:最多|至多|不能超过|不超过)|搭乘|乘坐|骑行|坐公交',
                     line[found.end():], maxsplit=1)[0].strip(' ：:。')
    return place if 1 < len(place) <= 200 and place not in (
        '不变', '哪里', '公司', '原公司', '原来的公司', '原地点', '原址', '同一地点') else ''


def _limit(line):
    if not re.search(r'最多|至多|上限|以内|能接受|放宽|限制|不超过|改为|改成|调整到', line):
        return None
    parts = list(_LIMIT.finditer(line))
    if not parts or any(line[first.end():second.start()].strip() for first, second in zip(parts, parts[1:])):
        return None
    seconds = sum((Decimal(m[1]) if m[1][0].isdigit() else number(m[1])) *
                  {'秒': 1, '分钟': 60, '小时': 3600}[m[2]] for m in parts)
    return int(seconds) if 0 < seconds <= 86400 and seconds == int(seconds) else None


def _clauses(text):
    return [s.strip() for s in re.split(r'[，,；;。\n]|但是?|而是|(?=我(?:的)?对象)', text) if s.strip()]


def names_both(text):
    return {key for line in _clauses(text) for key in _role(line)[0]} == set(PEOPLE)


def without_personal_conditions(patch):
    patch = {k: v for k, v in patch.items() if k not in ('anchor_text', 'departure', 'departure_quote')}
    if 'conditions' in patch:
        patch['conditions'] = [c for c in patch['conditions'] if c['key'] not in ('commute_mode', 'commute_seconds')]
    return patch


def apply_turn(comparison, text):
    """Return None for unrelated turns, or the people authorized for route queries."""
    clauses = _clauses(text)
    named = {key for line in clauses for key in _role(line)[0]}
    dual = comparison.dual_commute
    if dual is None:
        adding_partner = '乙' in named and bool(comparison.task.destination)
        if not (named == set(PEOPLE) or adding_partner) or not re.search(
                r'通勤|上班|公司|工作地点|公共交通|骑车|骑行|公交|步行', text):
            return None
        dual = comparison.dual_commute = DualCommute()
        if comparison.task.destination or comparison.task.intent.anchor_text:
            dual.pending_legacy_owner = True

    if dual.pending_legacy_owner:
        old = comparison.task.destination
        anchor = comparison.task.intent.anchor_text or (old.name if old else '')
        owners = {who for clause in clauses for who in _role(clause)[0]
                  if (anchor and anchor in clause) or re.search(r'原来|原先|之前|沿用|原工作地点', clause)}
        if not owners and text.strip('是 。') in PEOPLE:
            owners = {text.strip('是 。')}
        if len(owners) == 1:
            from rent_agent.rental.dual_commute import migrate_legacy
            migrate_legacy(comparison, owners.pop())
            dual.pending_legacy_owner = False

    initial_setup = any(not (p.mode and p.limit_seconds) or p.location_options for p in dual.people.values()) and not any(
        p.attempts or p.routes for p in dual.people.values())
    owners = ()
    route_changes = set()
    threshold = False
    move_answer = dual.pending_move_owner
    if not named and len(missing := [k for k,p in dual.people.items() if not p.mode]) == 1 and _METHOD.search(text):
        owners = tuple(missing)
    elif not named and len(missing := [k for k,p in dual.people.items() if not p.anchor_text]) == 1:
        owners = tuple(missing)
    if not named and any(_MOVE.search(s) and not _IGNORE.search(s) for s in clauses):
        dual.pending_move_owner = True
        return ()

    for clause in clauses:
        explicit, line = _role(clause)
        if explicit:
            owners = explicit
        if _IGNORE.search(clause) or '不变' in line:
            continue
        moving = bool(_MOVE.search(line) or move_answer and explicit)
        if moving and explicit:
            dual.pending_move_owner = False
            move_answer = False
        # In “从骑行改为公交” only the method after the change is requested.
        place = _anchor(line)
        transport_clause = line.replace(place, '', 1) if place else line
        method_text = re.split(r'改为|改成|改乘|改坐|换成|换为', transport_clause)[-1]
        methods = set(_METHOD.findall(method_text))
        method = next(iter(methods)) if len(methods) == 1 else None
        if method is None:
            transport = re.search(r'(?:改乘|换乘|想乘|乘坐|搭乘|改坐|坐|乘|搭|交通方式(?:改为|是))'
                                  r'([\u4e00-\u9fffA-Za-z]{1,16}?)(?:去|前往|到|上班|通勤|$)', line)
            if not transport and not re.search(r'地点|地址|时间|上限|分钟|小时|工作|公司|秒', line):
                transport = re.search(r'(?:通勤方式|交通方式|^)(?:换成|改为|改成|是)'
                                      r'([\w]{1,18})(?:通勤)?$', line)
            if transport:
                method = transport[1]
        seconds = _limit(line)
        if (not place and len(owners) == 1 and not dual.people[owners[0]].anchor_text and
                re.fullmatch(r'[\w\-·路号]{2,100}(?:大厦|园区|中心|公司|广场|SOHO|号楼)', line)):
            place = line
        departure = _departure(line)
        for key in owners:
            p = dual.people[key]
            before = (p.anchor_text, p.mode, p.unsupported_mode, p.departure)
            if moving or place:
                if moving or place != p.anchor_text and not (p.destination and place == p.destination.name):
                    p.destination = None
                    p.location_options.clear()
                    p.location_error = ''
                    p.anchor_text = place
            if method:
                p.mode = _MODES.get(method)
                p.unsupported_mode = '' if p.mode else method
            if seconds is not None:
                threshold = True
                p.limit_seconds = seconds
            if departure:
                p.departure = departure
            if moving or before != (p.anchor_text, p.mode, p.unsupported_mode, p.departure):
                _invalidate(p)
                route_changes.add(key)
    if '确认' in text:
        for key, p in dual.people.items():
            if p.location_options and any(opt.name in text for opt in p.location_options):
                route_changes.add(key)
    if dual.pending_move_owner or dual.pending_legacy_owner:
        return ()
    if initial_setup and (route_changes or threshold) and not questions(comparison):
        return PEOPLE
    if route_changes:
        return tuple(k for k in PEOPLE if k in route_changes)
    return () if threshold else None


def questions(comparison):
    dual = comparison.dual_commute
    if dual.pending_move_owner:
        return ['是甲、乙，还是两个人都换了工作地点？']
    if dual.pending_legacy_owner:
        return ['原先保存的工作地点和路线属于甲还是乙？']
    result = []
    for who, p in dual.people.items():
        if p.unsupported_mode:
            result.append(f'{who}指定的“{p.unsupported_mode}”当前不支持，请选择{CHOICES}。')
        elif not p.mode:
            result.append(f'{who}怎么通勤？请选择{CHOICES}。')
        if not p.anchor_text and not p.destination:
            result.append(f'请提供{who}的工作地点或新地址。')
        elif p.location_error:
            result.append(p.location_error)
        if not p.limit_seconds:
            result.append(f'请提供{who}的单程时间上限。')
    return result


def locate_person(adapter, scope, who, *, revision, user_text, control, select_ref=None):
    """Resolve one person's saved workplace, requiring a grounded user selection."""
    from rent_agent.rental.comparison import comparison_result
    snapshot = adapter._load(scope, revision, control)
    c = snapshot.comparison
    if who not in PEOPLE or not c.dual_commute or questions(c):
        raise IntentRejected('请先明确双人通勤条件')
    p = c.dual_commute.people[who]
    if select_ref:
        explicit = {key for line in _clauses(user_text) for key in _role(line)[0]}
        if explicit and who not in explicit:
            raise IntentRejected('请确认工作地点属于哪位通勤人')
        options = [opt for opt in p.location_options if opt.valid() and opt.precision != 'district']
        pattern = '|'.join(re.escape(name) for name in sorted({opt.name for opt in options}, key=len, reverse=True))
        mentions = set(re.findall(pattern, user_text)) if pattern else set()
        named = [opt for opt in options if opt.name in mentions]
        chosen = next((opt for opt in named if opt.ref == select_ref), None)
        if not chosen or len(named) != 1 or not affirmative_mentions(user_text, chosen.name):
            raise IntentRejected(f'请明确确认{who}工作地点的选项名称。')
        p.destination = chosen.model_copy(update={'confirmed': True})
        p.location_options.clear()
        _invalidate(p)
    elif p.anchor_text and not p.location_options and not (p.destination and p.destination.valid()):
        maps = adapter.maps_factory()
        start = maps.calls
        p.location_options = [opt for opt in maps.find(p.anchor_text, c.task.intent.city, control)
                              if opt.valid() and opt.precision != 'district']
        if not p.location_options:
            p.location_error = f'未找到{who}的工作地点“{p.anchor_text}”，请补充详细地址。'
        c.task.counters['map_http'] = c.task.counters.get('map_http', 0) + maps.calls - start
        if len(p.location_options) == 1 and '确认' in user_text:
            only = p.location_options[0]
            if only.name in p.anchor_text and affirmative_mentions(user_text, only.name):
                p.destination = only.model_copy(update={'confirmed': True})
                p.location_options.clear()
                _invalidate(p)
    else:
        return comparison_result(snapshot)
    with control.write_guard():
        saved = adapter.store.save_comparison(scope, revision, c)
    result = comparison_result(saved)
    if not (p.destination or p.location_options):
        result.update(status='needs_clarification', message=f'未找到{who}的工作地点，请补充详细地址。')
    return result


def project_dual(result, c, can_query_route):
    from rent_agent.rental.dual_commute import current_route, route_inputs
    from rent_agent.rental.dual_render import dual_rows

    people = c.dual_commute.people
    ids = c.selected_ids or [cid for cid, item in c.candidates.items() if item.active]
    task = result['task']
    task['dual_commute'] = {who: p.model_dump(exclude={'routes', 'attempts'}) for who, p in people.items()}
    result['commute_results'] = dual_rows(c, ids)
    groups = {entry['candidate_id']: entry['group'] for entry in result['commute_results']}
    counts = dict.fromkeys(('matched', 'pending', 'rejected'), 0)
    for item in result['items']:
        groups_here = (item['evaluation']['group'], groups.get(item['listing_id'], 'pending'))
        overall = next((g for g in ('rejected', 'pending') if g in groups_here), 'matched')
        item['evaluation']['group'] = overall
        counts[overall] += 1
    task['counts'] = counts
    missing = questions(c)
    actions = task['next_actions']
    if missing:
        result.update(status='needs_clarification', message=' '.join(missing))
        return
    pending = set()
    for who, p in people.items():
        if not (p.destination and p.destination.valid() and p.destination.confirmed):
            actions.append({'tool': 'rent_location', 'args': {'target': 'destination:' + who},
                            'status': 'needs_user' if p.location_options else 'ready',
                            'reason': '请确认工作地点选项' if p.location_options else '解析工作地点'})
        for cid in ids:
            key = route_inputs(c, who, cid)
            if key and not current_route(c, who, cid) and (can_query_route is None or
                    can_query_route((*key, who, p.revision), p.routes.get(cid))):
                pending.add(cid)
    for cid in ids:
        loc = c.task.locations.get(cid)
        if not (loc and loc.valid() and loc.confirmed) and not any(
                a.get('args', {}).get('target') == cid for a in actions):
            actions.append({'tool': 'rent_location', 'args': {'target': cid},
                            'status': 'needs_user' if c.task.location_options.get(cid) else 'ready',
                            'reason': '确认房源起点'})
    if pending:
        actions.insert(0, {'tool': 'rent_commute', 'args': {'candidate_ids': [k for k in ids if k in pending],
                       'modes': {who: p.mode for who, p in people.items()}}, 'status': 'ready',
                       'reason': '按本轮授权人员核验通勤'})
