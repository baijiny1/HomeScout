"""Validate model-proposed patches against the real current human message."""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from decimal import Decimal

from pydantic import ValidationError

from rent_agent.deerflow_plugin.grounding import _amounts, _chinese_amount
from rent_agent.models.search_intent import Condition, SearchIntent
from rent_agent.region import normalize_district


class IntentRejected(ValueError):
    pass


def _normal(text: str) -> str:
    return unicodedata.normalize('NFKC', text).strip()


def number(text: str) -> int:
    return int(text) if text.isdigit() else _chinese_amount(text.replace('个', ''))


_NUM = r'[零一二两三四五六七八九十\d]+'
_METRO_LIMIT_CLAUSE = (r'(?:房源)?[离到距](?:最近的)?地铁站(?:的)?'
                       r'(?:步行(?:路线)?)?距离不超过\s*\d+(?:\.\d+)?\s*(?:km|公里|千米|米)')
_PRIVATE_BATHROOM = r'独立(?:的)?(?:卫浴|(?:洗浴)?卫生间)|独用(?:卫浴|卫生间)|独卫'


def private_bathroom_value(text: str) -> str | None:
    """Read explicit private/shared evidence, leaving ambiguous access unknown."""
    text = _normal(text)
    if re.search(r'不确定|不一定|不清楚|未知|未(?:明确|注明)|是否|可能|不保证|可(?:以)?(?:改|加)|部分房型|'
                 r'(?:不|不用|无需|不必)(?:和[^，。；]{1,12})?共用|[?？]', text):
        return None
    denied = rf'(?:无|没有|不带|并非|不是)(?:有)?\s*(?:{_PRIVATE_BATHROOM})'
    bathroom = r'卫生间|卫浴|洗手间'
    shared = (rf'(?:共用|共享|公用|公共)(?:的)?\s*(?:[一二两三四五\d]+\s*(?:个|间)?\s*)?(?:{bathroom})|'
              rf'(?:{bathroom})(?:[与和跟][^，。；]{{1,12}})?(?:共用|共享|公用)')
    no = bool(re.search(rf'{denied}|{shared}', text))
    yes = bool(re.search(_PRIVATE_BATHROOM, re.sub(denied, '', text)))
    return 'yes' if yes and not no else 'no' if no and not yes else None


def station_only_address(address: str) -> bool:
    return bool(re.search(r'地铁(?:站|口)\)?(?:[A-Za-z0-9]+号?口)?(?:附近|旁|周边)?$', _normal(address)))


def affirmative_mentions(text: str, phrase: str) -> bool:
    """Require an affirmative containing clause, including modifiers outside the quote."""
    clauses = [part for part in re.split(r'[，,。；;\n]|但是|但|而是', text) if phrase in part]
    return bool(clauses) and all(not re.search(r'不要|不选|不确认|别选|不改|不换|暂不|先不|先别|拒绝|不是|不接受|不考虑|不要求|不限制|取消|撤回|[?？]', clause) for clause in clauses)


def _withdraws(text: str, topic: str) -> bool:
    return any(re.search(topic, clause) and re.search(r'取消|不限|不要求|撤回|不限制', clause)
               and not re.search(r'不要|别取消|不取消|先不|暂不|保持|保留|[?？]', clause)
               for clause in re.split(r'[，,。；;\n]|但是|但|和|以及', text))


def _supports(item: Condition) -> bool:
    quote, key, value = _normal(item.quote), item.key, item.value
    cleaned = re.sub(r'不(?:能)?(?:超过|高于|多于)', '至多', quote)
    if re.search(r'假如|如果|假设|要是|先别|先不|暂不|[?？]|不要|拒绝|不接受|不想|不考虑|不整租|不合租|不能', cleaned):
        return False
    soft = bool(re.search(r'最好|优先|尽量|期望|希望|倾向', quote))
    if key == 'commute_seconds' and re.search(r'左右|大约|接近|约\s*[零一二两三四五六七八九十\d]', quote):
        soft = True
    hard = bool(re.search(r'必须|只接受|只要|只看|至多|最多|上限|以内', cleaned))
    if soft and item.strength == 'hard':
        return False
    if hard and not soft and item.strength != 'hard':
        return False
    if key == 'max_rent':
        if '确认' in quote and not re.search(r'预算|不超过|最多|至多|以内|上限', quote):
            return False  # Confirmation of a named listing price is not a budget.
        return (value in _amounts(quote) and bool(re.search(r'月租|租金|预算', quote))
                and not re.search(r'押金|首次|首付|总费用|总价|服务费|中介费|水电|入住', quote))
    if key == 'room':
        if item.strength == 'preference':
            return bool(re.search(rf'(?:优先|最好|倾向|希望|期望)\s*{value}|{value}\s*(?:优先|最好)', quote))
        return value in quote
    if key == 'has_elevator':
        yes = bool(re.search(r'有电梯|带电梯|电梯房', quote))
        no = bool(re.search(r'无电梯|没有电梯|不带电梯|不要电梯', quote))
        return (value == 'yes' and yes and not no) or (value == 'no' and no and not yes)
    if key == 'has_private_bathroom':
        if re.search(r'不需要|不要求|不限|无需|不必|取消|撤回|也行|也可以|都可以', quote):
            return False
        if value == 'no' and not re.search(r'必须|只接受|只要|优先|最好|希望|倾向', quote):
            return False
        return private_bathroom_value(quote) == value
    if key == 'commute_mode':
        patterns = {'transit': '公共交通|公交|地铁通勤', 'walking': '步行',
                    'bicycling': '骑行|骑车|骑自行车|自行车'}
        if re.search(r'不(?:坐|骑|走|步行)|电动(?:自行)?车|电瓶车|摩托车', quote):
            return False
        return bool(re.search(patterns[value], quote))
    if key == 'near_metro':
        return bool(re.search(r'近地铁|靠近地铁|地铁附近', quote))
    if key in ('deposit_months', 'payment_months'):
        matches = re.findall(rf'押({_NUM})付({_NUM})', quote)
        values = {number(pair[0 if key == 'deposit_months' else 1]) for pair in matches}
        if key == 'deposit_months':
            values.update(number(v) for v in re.findall(rf'押金[^，。;；]{{0,8}}?({_NUM})(?:个)?月', quote))
            if '免押' in quote:
                values.add(0)
        return value in values
    if key == 'deposit_amount':
        amounts = re.findall(r'押金\s*(?:最多|不超过|至多|上限|为|是|[:：])?\s*([\d.]+\s*[kKwW万千]?|[零一二两三四五六七八九十百千万]+)\s*(?:元|块)?', quote)
        return any(value in _amounts('预算' + amount) for amount in amounts) and '月' not in quote
    if key == 'metro_walk_meters':
        amounts = set()
        for amount, unit in re.findall(r'(?<![\d.])(\d+(?:\.\d+)?|[零一二两三四五六七八九十百千]+)\s*(km|公里|千米|米)', quote, re.I):
            amount = Decimal(amount) if re.fullmatch(r'\d+(?:\.\d+)?', amount) else Decimal(number(amount))
            amounts.add(amount * (1000 if unit.lower() in ('km', '公里', '千米') else 1))
        return value in amounts and '地铁' in quote
    if key in ('commute_seconds', 'metro_walk_seconds'):
        values = set()
        for amount, unit in re.findall(rf'({_NUM})\s*(小时|分钟|秒|[hHmM])', quote):
            values.add(number(amount) * (3600 if unit in ('小时', 'h', 'H') else 60 if unit in ('分钟', 'm', 'M') else 1))
        return value in values and (key == 'commute_seconds' or '地铁' in quote)
    return False


def _metro_distance_quote(item: Condition, text: str) -> Condition:
    """Prefer a complete current-turn metro clause over a topicless recap."""
    quote = _normal(item.quote)
    if (item.key != 'metro_walk_meters' or item.strength != 'hard' or '地铁' in quote
            or not quote.startswith('步行距离不超过') or quote not in text
            or not _supports(item.model_copy(update={'quote': '地铁站' + quote}))):
        return item
    explicit = re.findall(
        rf'(?:^|[，,。；;\n])\s*({_METRO_LIMIT_CLAUSE})(?=\s*(?:[，,。；;\n]|$))',
        text, re.I
    )
    if len(explicit) == 1:
        grounded = item.model_copy(update={'quote': explicit[0]})
        if _supports(grounded):
            return grounded
    return item


def is_comparison_refinement_text(text: str) -> bool:
    """Identify standalone updates. Any unrecognized clause may contain new material."""
    budget = r'预算(?:改为|改成|调整为)\s*\d+(?:\.\d+)?\s*(?:元|块|[kK千])?'
    metro = r'地铁(?:站)?步行距离(?:改为|改成|调整为)不超过\s*\d+(?:\.\d+)?\s*(?:km|公里|千米|米)'
    recap = r'(?:-\s*)?后续修改\s*:\s*步行距离不超过\s*\d+米(?:\(含\d+米\))?'
    clauses = [part.strip() for part in re.split(r'[，,。；;\n]', _normal(text)) if part.strip()]
    updates = rf'{budget}|{metro}'
    return (any(re.fullmatch(updates, part, re.I) for part in clauses)
                and all(re.fullmatch(rf'{updates}|{_METRO_LIMIT_CLAUSE}|{recap}|其他条件不变|用户补充确认:',
                                     part, re.I) for part in clauses))


def validate_intent_patch(current: SearchIntent | None, patch: dict, user_text: str) -> SearchIntent:
    if not isinstance(user_text, str) or not user_text.strip():
        raise IntentRejected('需要宿主提供的真实用户消息')
    text = _normal(user_text)
    allowed = {'city', 'districts', 'anchor_text', 'conditions', 'unsupported', 'top_k', 'remove', 'remove_unsupported', 'departure', 'departure_quote'}
    if not isinstance(patch, dict) or set(patch) - allowed:
        raise IntentRejected('不支持的需求字段')
    control_text = re.sub(r'(?:不要|请勿|别)(?:自行|擅自)?假设', '', text)
    if re.search(r'先不修改|先别修改|暂不修改|假如|假设|如果', control_text):
        raise IntentRejected('假设或暂不修改的消息不能更新需求')
    before = current or SearchIntent()
    data = before.model_dump()
    try:
        if 'departure' in patch and patch['departure'] != before.departure:
            when, quote = patch['departure'], _normal(patch.get('departure_quote') or '')
            if not quote or quote not in text:
                raise IntentRejected('出发时点需要本轮明确原文依据')
            if when is None:
                if not _withdraws(text, r'出发|时点|时间'):
                    raise IntentRejected('撤回出发时点需要明确表达')
            else:
                if not affirmative_mentions(text, quote):
                    raise IntentRejected('否定或暂不变更的出发时点不能提交')
                if not isinstance(when, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}', when):
                    raise IntentRejected('请明确出发日期与时间，例如2026-10-25 09:00，按上海时区解释')
                try:
                    parsed = datetime.fromisoformat(when)
                except ValueError:
                    raise IntentRejected('出发时点日期不合法') from None
                if parsed.strftime('%Y-%m-%d') not in quote or parsed.strftime('%H:%M') not in quote:
                    raise IntentRejected('不能从未明确的日期时间推断出发时点')
            data.update(departure=when, departure_quote=quote)
        for key in ('city', 'anchor_text'):
            if key in patch and patch[key] != getattr(before, key):
                value = patch[key]
                if not isinstance(value, str) or not affirmative_mentions(text, _normal(value)):
                    raise IntentRejected('城市或位置锚点必须来自本轮原文')
                data[key] = value
                if key == 'city' and before.city and value != before.city and 'districts' not in patch:
                    data['districts'] = []  # An old city's district is not a new city's constraint.
        if 'districts' in patch and patch['districts'] != before.districts:
            if not isinstance(patch['districts'], list) or not patch['districts']:
                raise IntentRejected('清空明确区域需单独澄清，不能静默扩大')
            if any(not affirmative_mentions(text, normalize_district(name)) for name in patch['districts']):
                raise IntentRejected('行政区必须来自本轮原文')
            data['districts'] = patch['districts']
        if 'top_k' in patch and patch['top_k'] != before.top_k:
            matched_count = re.search(rf"(?<!\d){patch['top_k']}\s*(?:套|条|个)", text)
            if not matched_count or not affirmative_mentions(text, matched_count.group(0)):
                raise IntentRejected('展示数量未明确提出')
            data['top_k'] = patch['top_k']
        conditions = {item.key: item for item in before.conditions}
        for proposed in patch.get('conditions', []):
            item = _metro_distance_quote(Condition.model_validate(proposed), text)
            if item == conditions.get(item.key):
                continue
            # A model may quote only "整租" inside "不要整租". Check the containing
            # human clause too, including its negation and preference modifiers.
            clauses = []
            for occurrence in re.finditer(re.escape(_normal(item.quote)), text):
                before_quote = text[:occurrence.start()]
                after_quote = text[occurrence.end():]
                start = max((before_quote.rfind(mark) for mark in '，,。；;\n'), default=-1) + 1
                after_boundary = re.search(r'[，,。；;\n]', after_quote)
                end = occurrence.end() + (after_boundary.start() if after_boundary else len(after_quote))
                clauses.append(text[start:end])
            if (item.key == 'commute_mode' and item.value == 'transit'
                    and '公共交通通勤时长' in _normal(item.quote) and clauses
                    and all(not re.search(r'最好|优先|尽量|期望|希望|倾向|偏好', clause) for clause in clauses)):
                # An approximate duration does not make the specified mode optional.
                item = item.model_copy(update={'strength': 'hard'})
            if (_normal(item.quote) not in text or not _supports(item) or not clauses
                    or not all(_supports(item.model_copy(update={'quote': clause})) for clause in clauses)):
                raise IntentRejected('条件值、强度或引用未被本轮原文支持')
            conditions[item.key] = item
        aliases = {'has_elevator': '电梯', 'has_private_bathroom': _PRIVATE_BATHROOM,
                   'max_rent': '预算|月租|租金', 'room': '租住类型|整租|合租|房型',
                   'deposit_months': '押金|押付', 'deposit_amount': '押金',
                   'payment_months': '付款|支付|押付', 'commute_seconds': '通勤',
                   'commute_mode': '交通方式|通勤方式', 'near_metro': '地铁',
                   'metro_walk_meters': '地铁', 'metro_walk_seconds': '地铁'}
        for key in patch.get('remove', []):
            if key not in aliases or not _withdraws(text, aliases[key]):
                raise IntentRejected('撤回条件需要明确原文依据')
            conditions.pop(key, None)
        data['conditions'] = [item.model_dump() for item in conditions.values()]
        unsupported = {item.text: item.model_dump() for item in before.unsupported}
        for original in patch.get('remove_unsupported', []):
            if original not in unsupported:
                raise IntentRejected('只能撤回当前已记录的未支持要求')
            subject = re.sub(r'必须|允许|接受|只要|需要|最好|希望|要求|支持|可以|能够|带有', '', original).strip()
            topics = [re.escape(subject[i:i + 2]) for i in range(len(subject) - 1)]
            if not topics or not _withdraws(text, '|'.join(topics)):
                raise IntentRejected('撤回未支持条件需要指向原要求的明确表达')
            unsupported.pop(original)
        for item in patch.get('unsupported', []):
            if not isinstance(item.get('text'), str) or _normal(item['text']) not in text:
                raise IntentRejected('未支持需求也必须有原文依据')
            quote = _normal(item['text'])
            clauses = [part for part in re.split(r'[，,。；;\n]', text) if quote in part]
            soft = any(re.search(r'最好|优先|尽量|期望|希望|倾向', part) for part in clauses)
            hard = any(re.search(r'必须|一定要|只接受|不能|禁止|不要', part) for part in clauses)
            strength = item.get('strength', 'unspecified')
            if (soft and strength == 'hard') or (hard and not soft and strength != 'hard'):
                raise IntentRejected('扩展要求强度与用户原话不一致，不能放宽硬约束或强化偏好')
            if any(re.search(r'假如|假设|如果|取消|撤回|不要求|不需要|[?？]', part) for part in clauses):
                raise IntentRejected('扩展要求需要明确的当前意图，不能将假设、撤回或疑问当作要求')
            unsupported[item['text']] = item
        if 'has_private_bathroom' in conditions or 'has_private_bathroom' in patch.get('remove', []):
            simple_bathroom = (rf'(?:(?:必须|需要|要求|最好|希望|期望|优先)\s*)?(?:要)?(?:有|带)?\s*'
                               rf'(?:{_PRIVATE_BATHROOM})(?:要求)?[。.!！]?')
            unsupported = {key: item for key, item in unsupported.items()
                           if not re.fullmatch(simple_bathroom, _normal(key))}
        data['unsupported'] = list(unsupported.values())
        return SearchIntent.model_validate(data)
    except (ValidationError, TypeError, AttributeError) as exc:
        raise IntentRejected('需求参数不符合类型契约') from exc


def explicit_comparison_budget_update(current: SearchIntent, user_text: str) -> SearchIntent | None:
    """Handle a direct, unambiguous change to an existing comparison budget."""
    old = current.get('max_rent')
    if old is None or old.strength != 'hard':
        return None
    clauses = [part.strip() for part in re.split(r'[，,。；;！!\n]', _normal(user_text)) if part.strip()]
    if not clauses:
        return None
    quote, *remainder = clauses
    proposed = re.fullmatch(
        r'(?:请\s*)?(?:我\s*)?(?:(?:只)?把|将)?\s*'
        r'(?:月租预算|租金预算|预算|月租上限|最高月租)\s*'
        r'(改为|改成|调整到|调整为|设为|提高到|提高至|降到|降至|下调到|上调到)'
        r'\s*([1-9]\d{0,4})\s*(?:元|块)(?:\s*/\s*月)?', quote)
    unchanged = r'(?:其余|其他)(?:的)?(?:条件|要求)?|押[一1]付[一1](?:的)?要求'
    if not proposed or any(not re.fullmatch(rf'(?:{unchanged})(?:保持)?(?:不变|维持原样|照旧)', part)
                           for part in remainder):
        return None
    action, value = proposed[1], int(proposed[2])
    if (value == old.value or action.startswith(('提高', '上调')) and value < old.value
            or action.startswith(('降', '下调')) and value > old.value):
        return None
    patch = {'conditions': [{'key': 'max_rent', 'value': value, 'quote': quote, 'strength': 'hard'}]}
    try:
        return validate_intent_patch(current, patch, user_text)
    except IntentRejected:
        return None


def validate_partial_conditions(current, patch, user_text):
    """Retain independent grounded conditions; never weaken the strict validator."""
    try:
        return validate_intent_patch(current, patch, user_text), []
    except IntentRejected as original:
        if not isinstance(patch, dict) or not isinstance(patch.get('conditions'), list):
            raise
        # Anchor/city changes and explicit withdrawals are still validated as one
        # transaction. A rejected base must never authorize dependent conditions.
        after = validate_intent_patch(current, {k: v for k, v in patch.items() if k != 'conditions'}, user_text)
        rejected = []
        for proposed in patch['conditions']:
            try:
                after = validate_intent_patch(after, {'conditions': [proposed]}, user_text)
            except IntentRejected:
                key = proposed.get('key') if isinstance(proposed, dict) else None
                rejected.append(key if key in Condition.model_fields['key'].annotation.__args__ else 'invalid_condition')
        if patch.get('remove'):
            after = validate_intent_patch(after, {'remove': patch['remove']}, user_text)
        if rejected and after == current:
            raise original
        return after, rejected
