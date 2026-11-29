"""Grounded import operations. Extraction is injected; no model or network imports."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from typing import get_args

from pydantic import BaseModel, Field, ValidationError, ValidationInfo, field_validator

from rent_agent.deerflow_plugin.state import CandidateUnavailable, RevisionConflict
from rent_agent.models.dynamic import SourcePassage
from rent_agent.models.imported import (
    AttributeKey,
    ImportedCandidate,
    ImportedComparison,
    ImportedFieldEvidence,
)
from rent_agent.rental.dual_commute import forget_origin
from rent_agent.rental.intent import (
    _NUM,
    IntentRejected,
    number,
    private_bathroom_value,
    station_only_address,
)


@dataclass(frozen=True)
class SourceInput:
    ref: str
    text: str = ''
    kind: str = 'text'
    message_id: str = ''
    filename: str = ''
    image: bytes = field(default=b'', repr=False)
    mime: str = ''

    @property
    def content_digest(self):
        return hashlib.sha256(self.image or self.text.encode()).hexdigest()


class DraftField(BaseModel):
    field: str
    value: int | str | None = None
    quote: str = Field(min_length=1, max_length=1200)
    status: str = 'stated'
    model_config = {'extra': 'forbid'}

    @field_validator('value', mode='before')
    @classmethod
    def normalize_boolean_field(cls, value, info: ValidationInfo):
        if isinstance(value, bool) and info.data.get('field') in ('elevator', 'private_bathroom'):
            return 'yes' if value else 'no'
        return value


class DraftCandidate(BaseModel):
    label: str = Field(min_length=1, max_length=150)
    excerpt: str = Field(min_length=1, max_length=4000)
    fields: list[DraftField] = Field(default_factory=list, max_length=20)
    model_config = {'extra': 'forbid'}


class ImportDraft(BaseModel):
    candidates: list[DraftCandidate] = Field(default_factory=list, max_length=10)
    notes: list[str] = Field(default_factory=list, max_length=10)
    overflow: bool = False
    model_config = {'extra': 'forbid'}


def register_pending_sources(comparison, sources):
    pending = {source.ref: {'status': 'pending', 'kind': source.kind, 'filename': source.filename,
                           'message_id': source.message_id,
                           'digest': source.content_digest}
               for source in sources if source.ref not in comparison.sources}
    comparison.sources.update(pending)
    return bool(pending)


def retire_duplicate_pending(comparison, scope, source, adopted_ref):
    """A successful resend closes only unfinished sources with the same bytes."""
    digest = source.content_digest
    changed = False
    for ref, old in comparison.sources.items():
        if ref == adopted_ref or old.get('kind') != source.kind or old.get('status') not in ('pending', 'failed'):
            continue
        old_digest = old.get('digest')
        if old_digest:
            same = old_digest == digest
        else:
            identity = f'{scope.owner}\0{scope.thread_id}\0{old.get("message_id", "")}'
            payload = (f'{old.get("filename", "")}\0{digest}' if source.kind == 'image' else source.text)
            same = ref == 'src_' + hashlib.sha256((identity + '\0' + payload).encode()).hexdigest()[:24]
        if same:
            old.update(status='superseded', replacement_ref=adopted_ref)
            changed = True
    return changed


def normal(value):
    return unicodedata.normalize('NFKC', value).strip()


def imported_candidate_id(source_ref, excerpt):
    return 'u_' + hashlib.sha256((source_ref + normal(excerpt)).encode()).hexdigest()[:20]


def supported(fact):
    """Conservative semantic checks in addition to matching the quote span."""
    key, value, quote = fact.field, fact.value, normal(fact.quote)
    if fact.status in ('unclear', 'conflict'):
        return value is None
    if value is None:
        return bool(re.search(r'未知|不确定|不清楚|看不清|撤回|取消', quote))
    if re.search(r'如果|假如|假设|预算|希望|期望|最好|[?？]', quote):
        return False
    if key in ('address', 'district'):
        if not isinstance(value, str) or normal(value) not in quote:
            return False
        return key != 'address' or not station_only_address(value)
    if key == 'elevator':
        negative = r'无电梯|没有电梯|不带电梯'
        no = bool(re.search(negative, quote))
        yes = bool(re.search(r'有电梯|带电梯|电梯房|电梯\s*\d+\s*(?:楼|层)', re.sub(negative, '', quote)))
        if re.search(r'不确定|未知|未写|没写|未说明|是否|不保证', quote):
            return False
        return (value == 'yes' and yes and not no) or (value == 'no' and no and not yes)
    if key == 'private_bathroom':
        return private_bathroom_value(quote) == value
    if key == 'room_type':
        if re.search(r'不是|非整租|非合租|不整租|不合租|未知|无室友|不(?:用|需)和[^，。；]{1,12}(?:共住|合住|合租)', quote):
            return False
        if value in quote:
            return not ({'整租', '合租'} <= set(re.findall(r'整租|合租', quote)))
        return (value == '合租' and '整租' not in quote
                and bool(re.search(r'(?:转租|出租)(?:一间|这间|一套|的)?(?:房间|主卧|次卧|单间|[A-Za-z]室)', quote))
                and bool(re.search(r'(?:室友|舍友)(?:全是|都是|均为|目前住|正在住|已入住|都作息)', quote)))
    if key == 'area_sqm':
        if re.search(r'不是|不为|不等于|不确定|未确认|可能|大概|左右', quote):
            return False
        sizes = re.findall(r'(?<![\d.])(\d+)\s*(?:平方米|平米|平(?!台)|m2|m²)', quote, re.I)
        if sizes:
            return {int(size) for size in sizes} == {value}
    if key in ('deposit_months', 'payment_months'):
        if re.search(r'不是|非押|不支持|不确定|未确认|未定|可能|大概|左右|待定|可选|或|起步|\d\s*[-~～至到]\s*\d', quote):
            return False
        pairs = re.findall(rf'押({_NUM})付({_NUM})', quote)
        values = {number(pair[0 if key == 'deposit_months' else 1]) for pair in pairs}
        if key == 'deposit_months':
            values.update(number(v) for v in re.findall(
                rf'押金\s*(?:为|是|[:：])?\s*({_NUM})\s*(?:个)?\s*月', quote))
            if '免押金' in quote:
                values.add(0)
        else:
            if re.search(r'租金月付|房租月付|按月付租|每月付租|月付租金', quote):
                values.add(1)
            values.update(number(v) for v in re.findall(
                rf'(?:租金|房租)\s*每\s*({_NUM})\s*(?:个)?\s*月\s*(?:支付|付|交)', quote))
        return values == {value}
    if key == 'monthly_rent':
        from rent_agent.deerflow_plugin.grounding import _amounts
        quote = re.sub(r'([0-9])\ufe0f?\u20e3', r'\1', quote)
        # In listing text 2k6 denotes 2.6 thousand. Require both single digits.
        quote = re.sub(r'(?<![\d.])(\d)[kK](\d)(?![\d.])', r'\1.\2k', quote)
        parts = re.split(r'(?<=\))\s*(?=\()', quote, maxsplit=1)
        subsidy = (r'\(\s*\d{1,2}月(?:初|中|末|底|\d{1,2}[日号])?入住\s*'
                   r'(?:我)?(?:可以|可)?(?:后面)?(?:每(?:个)?月)?补贴\s*'
                   r'(?:\d+|[零一二两三四五六七八九十百千]+)\s*(?:元|块)?\s*\)?')
        if (len(parts) == 2 and re.search(rf'\([^()]*押{_NUM}付{_NUM}[^()]*\)$', parts[0])
                and re.fullmatch(subsidy, parts[1])):
            quote = parts[0]
        if '+' in quote:
            fee = r'(?:中介费|服务费|电费|燃气费|水费|水电费|物业费|网费)(?:\s*\d+(?:\.\d+)?\s*元?)?'
            components = [part.strip() for part in quote.split('+')]
            rent = [part for part in components if not re.fullmatch(fee, part)]
            return (len(rent) == 1 and bool(re.match(r'月租|房租|租金', rent[0]))
                    and supported(fact.model_copy(update={'quote': rent[0]})))
        if re.search(r'押金|入住|总价|服务费|中介费|首次|停车费|水电|水费|电费|燃气费|物业费|网费|清洁费|地暖|暖气费|不是|不为|不等于|不确定|未确认|不确认|没确认|不属实|不准确|并非|有误|可能|大概|左右|起租|优惠后|补贴后|折后|返现后|相当于|首月|第一个月|头一个月|前[一二两三四五六七八九十\d]+个月', quote):
            return False
        if re.search(r'(?:/\s*|每\s*)(?:年|季度?|周|日|天)|年租|季租|周租|日租', quote):
            return False
        number_token = r'(?:\d+(?:\.\d+)?\s*[kK千万元]?|[零〇一二两三四五六七八九十百千万]+)'
        amount = rf'((?<![\d.\-−]){number_token})'
        label = r'(?:月租|房租|租金)\s*(?:改为|改成|调整为|是|为|[:=])?\s*[¥￥]?\s*'
        separator = r'\s*(?:元|块)?\s*[-~～—–至到]\s*'
        month_prefix = r'(?:每月|一个月)\s*'
        if re.search(rf'(?:{label}|{month_prefix}){amount}{separator}{number_token}|{amount}{separator}{number_token}\s*(?:元|块)?\s*(?:/\s*月|一个月|每月)', quote):
            return False
        labelled = re.findall(rf'{label}{amount}', quote)
        monthly = re.findall(rf'{amount}\s*(?:元|块)?\s*(?:/\s*月|一个月|每月)', quote)
        monthly.extend(re.findall(r'^月\s*([1-9]\d{2,4})\s*[元块]?$', quote))
        monthly.extend(re.findall(rf'{month_prefix}[¥￥]?\s*{amount}(?=$|\s|元|块|押|[，,。；;(])', quote))
        monthly.extend(re.findall(r'(?:[一二两三四五六七八九十\d]+室户|开间)\s*([1-9]\d{2,4})\s*月$', quote))
        monthly.extend(re.findall(r'^([1-9]\d{2,4}|\d+(?:\.\d+)?[kK千万])\s*[元块]?\s*押[一1]付[一1]$', quote))
        values = {n for token in [*labelled, *monthly] for n in _amounts(token)}
        return values == {value}
    labels = {'deposit_amount': r'押金', 'area_sqm': r'面积'}
    if key in labels:
        from rent_agent.deerflow_plugin.grounding import _amounts
        if key == 'deposit_amount' and re.search(r'月|中介费|服务费', quote):
            return False
        if re.search(r'不是|不为|不等于|不确定|未确认|可能|大概|左右|起租', quote):
            return False
        unit_support = key == 'area_sqm' and re.search(r'平方米|平米|m2|m²', quote, re.I)
        return bool(re.search(labels[key], quote) or unit_support) and value in _amounts(quote)
    return False


def candidate_scope(text, target, labels, *, include_image_header=False):
    """Bound a candidate to its own source segment, not a whole multi-house message."""
    text, target = normal(text), normal(target)
    names = sorted({normal(label) for label in labels if label}, key=len, reverse=True)
    generic = r'(?:房源\s*[A-Za-z0-9一二三四五六七八九十]+|(?<!\d)(?!\d{3,}房租)[A-Za-z0-9一二三四五六七八九十]+号?房)'
    pattern = '|'.join([*(re.escape(name) for name in names), generic])
    markers = []
    for match in re.finditer(pattern, text):
        clause_start = max((text.rfind(mark, 0, match.start()) for mark in '，,。；;\n'), default=-1) + 1
        address_clause = re.match(r'\s*(?:房源地址|小区地址|地理位置|地址|位置)\s*[:：]',
                                  text[clause_start:match.start()])
        if markers and markers[-1].group() == match.group() and address_clause:
            continue  # The current name is also part of its own address.
        markers.append(match)
    segments = []
    for i, match in enumerate(markers):
        if match.group() != target:
            continue
        start = max((text.rfind(mark, 0, match.start()) for mark in '，,。；;\n'), default=-1) + 1
        if include_image_header and len(markers) == 1:
            start = 0
        if i and start <= markers[i - 1].start():
            start = match.start()
        end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
        segments.append(text[start:end])
    if len(segments) != 1:
        raise IntentRejected('房源归属不明确，请分开提供或明确候选编号')
    return segments[0]


def grounded_field(fact, text, excerpt=None):
    text, quote = normal(text), normal(fact.quote)
    contexts = []
    for match in re.finditer(re.escape(quote), text):
        if excerpt is not None:
            span = normal(excerpt)
            offset = text.find(span)
            if offset < 0 or match.start() < offset or match.end() > offset + len(span):
                continue
        start = max((text.rfind(mark, 0, match.start()) for mark in '，,。；;\n'), default=-1) + 1
        boundary = re.search(r'[，,。；;\n]', text[match.end():])
        end = match.end() + boundary.start() if boundary else len(text)
        contexts.append(text[start:end])
    if not contexts or not supported(fact) or not all(supported(fact.model_copy(update={'quote': context})) for context in contexts):
        raise IntentRejected('字段的完整原文含否定、归属冲突或缺少明确依据')
    return contexts


def grounded_image_address(candidate, source_ref):
    """Recover a display name only from an unambiguous address in the image excerpt."""
    addresses = [field for field in candidate.fields if field.field == 'address']
    if len(addresses) != 1:
        return None
    try:
        fact = ImportedFieldEvidence(**addresses[0].model_dump(), source_ref=source_ref)
        if fact.status != 'stated' or not isinstance(fact.value, str) or len(fact.value) > 150:
            return None
        grounded_field(fact, candidate.excerpt)
    except (ValidationError, IntentRejected):
        return None
    return fact.value


def confirmed_monthly_clauses(fact, user_text, own_names, other_names):
    if fact.field != 'monthly_rent' or not any(normal(name) in normal(fact.quote) for name in own_names):
        return []
    try:
        clauses = grounded_field(fact, user_text)
    except IntentRejected:
        return []
    return clauses if all(
        re.search(r'(?:我|用户)(?:明确|补充|已|已经)?确认|(?:已|已经)确认', clause)
        and not re.search(r'不确认|没确认|未确认|请确认|能否|是否|不要|先不|暂不|不能|不接受|[?？]|吗', clause)
        and not any(normal(name) in clause for name in other_names)
        for clause in clauses
    ) else []


def _standalone_confirmation(clause: str) -> bool:
    prefix = r'(?:(?:\d{4}-\d{1,2}-\d{1,2}\s*)?补充房源事实:\s*)?'
    confirmation = (rf'{prefix}(?:我|用户)(?:明确|补充|已|已经)?确认\s*'
                    r'.{1,150}?月租\s*(?:是|为|:)?\s*\d{1,5}\s*(?:元|块)(?:\s*/\s*月)?')
    return bool(re.fullmatch(confirmation, clause.strip()))


def _confirmation_excerpt(excerpt: str, source_clauses: list[str]) -> bool:
    """A named price confirmation updates an existing listing, never introduces one."""
    parts = [part.strip() for part in re.split(r'[，,。；;\n]', excerpt) if part.strip()]
    for part in parts:
        containing = [clause for clause in source_clauses if part in clause]
        if not containing or not all(_standalone_confirmation(clause) for clause in containing):
            return False
    return bool(parts)


def _trim_confirmation_tail(excerpt: str) -> str:
    while last := re.search(r'[^，,。；;\n]+$', excerpt.rstrip('，,。；;\n ')):
        if not _standalone_confirmation(last[0]):
            break
        excerpt = excerpt[:last.start()].rstrip()
    return excerpt


def _named_monthly_rent(names) -> str:
    aliases = '|'.join(map(re.escape, sorted(names, key=lambda name: (-len(name), name))))
    return rf'(?:{aliases})\s*(?:的)?月租\s*(?:是|为|:)?\s*(\d{{1,5}})\s*(?:元|块)'


def _split_confirmed_text_listing(proposed, source_text, user_text):
    """Recover distinct records only when a source boundary and both identities are explicit."""
    excerpt = normal(proposed.excerpt)
    if excerpt not in source_text:
        return [proposed]
    headers = list(re.finditer(r'^[ \t]*(整租|合租)[ \t]*:[ \t]*([^\s,。;]{2,40})(?=[ \t]*[,。;\n]|$)',
                               excerpt, re.M))
    if len(headers) != 1 or not headers[0].start():
        return [proposed]
    header = headers[0]
    first, second = excerpt[:header.start()].strip(), excerpt[header.start():].strip()
    label, room, other = normal(proposed.label), *header.groups()
    if not label or label == other or label not in first or label in second or other in first:
        return [proposed]
    clauses = re.split(r'[，,。；;\n]', normal(user_text))
    for name, different in ((label, other), (other, label)):
        pattern = _named_monthly_rent([name])
        matches = [(clause.strip(), re.search(pattern, clause)) for clause in clauses]
        matches = [(quote, match) for quote, match in matches if match]
        if len(matches) != 1:
            return [proposed]
        quote, match = matches[0]
        amount = int(match.group(1))
        if not 1 <= amount <= 99999 or len(quote) > 1200:
            return [proposed]
        fact = ImportedFieldEvidence(field='monthly_rent', value=amount,
                                     quote=quote, source_ref='confirmation')
        if not confirmed_monthly_clauses(fact, user_text, (name,), (different,)):
            return [proposed]
    second_fields = [fact for fact in proposed.fields if normal(fact.quote) in second]
    if len(second_fields) < 20 and not any(fact.field == 'room_type' and fact.value == room for fact in second_fields):
        second_fields.append(DraftField(field='room_type', value=room, quote=header.group().strip()))
    return [
        DraftCandidate(label=label, excerpt=first, fields=[fact for fact in proposed.fields if normal(fact.quote) in first]),
        DraftCandidate(label=other, excerpt=second, fields=second_fields),
    ]


def adopt_confirmed_monthly_prices(comparison, candidate_ids, user_text, *, include_addresses=False):
    """Fill unknown prices only from affirmative, unambiguous user statements."""
    text = normal(user_text)
    if '确认' not in text:
        return
    active = [item for item in comparison.candidates.values() if item.active]
    names = {}
    for item in active:
        aliases = {normal(item.label)}
        address = item.fields.get('address')
        if include_addresses and address and address.status in ('stated', 'corrected') and isinstance(address.value, str):
            aliases.add(normal(address.value))
        names[item.candidate_id] = {alias for alias in aliases if len(alias) >= 2}
    clauses = re.split(r'[，,。；;\n]', text)
    for candidate_id in candidate_ids:
        candidate = comparison.candidates[candidate_id]
        previous = candidate.fields.get('monthly_rent')
        if previous and previous.status != 'unclear':
            continue
        other_names = set().union(*(aliases for key, aliases in names.items() if key != candidate_id))
        own_names = names[candidate_id] - other_names
        if not own_names:
            continue
        pattern = _named_monthly_rent(own_names)
        matches = [(clause.strip(), re.search(pattern, clause)) for clause in clauses if '确认' in clause]
        matches = [(clause, match) for clause, match in matches if match]
        if len(matches) != 1:
            continue
        quote, match = matches[0]
        price = int(match.group(1))
        if not 1 <= price <= 99999:
            continue
        ref = 'edit_' + hashlib.sha256((candidate_id + '\0' + user_text).encode()).hexdigest()[:24]
        fact = ImportedFieldEvidence(field='monthly_rent', value=price, quote=quote, source_ref=ref, status='corrected')
        evidence = confirmed_monthly_clauses(fact, text, own_names, other_names)
        if not evidence:
            continue
        if previous:
            candidate.history.append(previous)
        candidate.fields['monthly_rent'] = fact
        comparison.sources[ref] = {'kind': 'correction', 'status': 'complete', 'excerpts': evidence}


class ImportService:
    def __init__(self, store):
        self.store = store

    def _load(self, scope, revision, control):
        control.check()
        snapshot = self.store.load(scope)
        if revision != snapshot.revision:
            raise RevisionConflict('状态已变化，请使用最新版本')
        comparison = snapshot.comparison.model_copy(deep=True) if snapshot.comparison else ImportedComparison()
        if snapshot.comparison is None:
            from rent_agent.rental.service import RentalTaskService
            previous = RentalTaskService._task(snapshot)
            comparison.task.intent = previous.intent.model_copy(deep=True)
            comparison.task.destination = previous.destination
            comparison.task.departure = previous.departure
        return snapshot, comparison

    def _save(self, scope, revision, comparison, control):
        if sum(item.active for item in comparison.candidates.values()) > 10:
            raise IntentRejected('最多10套活跃候选，请分批比较或先明确撤回部分候选')
        with control.write_guard():
            return self.store.save_comparison(scope, revision, comparison)

    @staticmethod
    def _association(comparison, target_id, user_text):
        target = comparison.candidates.get(target_id)
        if not target or not target.active:
            raise CandidateUnavailable('关联目标不属于当前比较')
        if (target_id not in user_text and target.label not in user_text
                or not re.search(r'补充|同一套|同一房源|同一个房源|关联', user_text)
                or re.search(r'不要|别(?!的)|先不|暂不|不能|不需要|不必|不允许|不想|拒绝|禁止|无需|不是|不合并|不关联|可能|猜|不确定|[?？]', user_text)):
            raise IntentRejected('关联资料需要明确同一套房及目标，不能仅凭名称相似自动合并')
        if sum(item.active and item.label == target.label for item in comparison.candidates.values()) > 1 and target_id not in user_text:
            raise IntentRejected('同名房源需要明确目标候选编号')
        return target

    @staticmethod
    def _merge_fact(comparison, candidate, fact):
        previous = candidate.fields.get(fact.field)
        if previous:
            candidate.history.extend([previous, fact])
        if fact.status == 'unclear' and previous:
            return
        if previous and previous.status != 'unclear' and (previous.status == 'conflict' or previous.value != fact.value):
            candidate.fields[fact.field] = fact.model_copy(update={'value': None, 'status': 'conflict'})
        else:
            candidate.fields[fact.field] = fact
        if fact.field == 'address' and (previous is None or previous.value != fact.value or fact.status == 'conflict'):
            forget_origin(comparison, candidate.candidate_id)
            for mapping in ('locations', 'location_options', 'routes', 'transit', 'attributes'):
                getattr(comparison.task, mapping).pop(candidate.candidate_id, None)

    def associate_existing(self, scope, revision, target_id, source_ref, user_text, control):
        _, comparison = self._load(scope, revision, control)
        target = self._association(comparison, target_id, user_text)
        donors = [item for item in comparison.candidates.values() if item.active and source_ref in item.source_refs]
        if target in donors:
            return self._save(scope, revision, comparison, control)
        if len(donors) != 1:
            raise IntentRejected('该来源有多套或未知归属，不能整体关联到一套房')
        donor = donors[0]
        for fact in donor.fields.values():
            self._merge_fact(comparison, target, fact)
        target.source_refs = list(dict.fromkeys([*target.source_refs, *donor.source_refs]))
        target.passages = list({(p.source_ref, p.text): p for p in [*target.passages, *donor.passages]}.values())
        target.history.extend(donor.history)
        donor.active = False
        forget_origin(comparison, donor.candidate_id)
        for mapping in ('locations', 'location_options', 'routes', 'transit', 'attributes'):
            getattr(comparison.task, mapping).pop(donor.candidate_id, None)
        comparison.selected_ids = []
        return self._save(scope, revision, comparison, control)

    def commit(self, scope, revision, source, draft, control, *, target_id=None, user_text='', partial=False):
        snapshot, comparison = self._load(scope, revision, control)
        if draft.overflow:
            raise IntentRejected('本批超过10套房源，请分批提供，不能静默遗漏候选')
        if target_id:
            self._association(comparison, target_id, user_text)
            if len(draft.candidates) != 1:
                raise IntentRejected('关联补充资料时必须只包含一套明确房源')
        digest = source.content_digest
        adopted_ref = next((ref for ref, item in comparison.sources.items()
                            if item.get('status') == 'complete' and (ref == source.ref or (
                                item.get('digest') == digest and item.get('kind') == source.kind))), None)
        if adopted_ref:
            changed = retire_duplicate_pending(comparison, scope, source, adopted_ref)
            if changed or snapshot.active_mode != 'user_comparison':
                return self._save(scope, revision, comparison, control)
            return snapshot
        proposals = draft.candidates
        scope_source = source.text
        if partial and source.kind == 'text':
            text = normal(source.text)
            clauses = [clause.strip() for clause in re.split(r'[，,。；;\n]', text)]
            proposals = [item for item in proposals if normal(item.excerpt) not in text
                         or not _confirmation_excerpt(normal(item.excerpt), clauses)]
            proposals = [
                item.model_copy(update={'excerpt': _trim_confirmation_tail(normal(item.excerpt))})
                if normal(item.excerpt) in text else item
                for item in proposals
            ]
            if len(proposals) == 1 and not target_id:
                proposals = _split_confirmed_text_listing(proposals[0], text, user_text)
            scope_source = re.sub(r'[^，,。；;\n]+',
                                  lambda match: ' ' * len(match[0]) if _standalone_confirmation(match[0]) else match[0],
                                  text)
        labels = [normal(item.label) for item in proposals]
        added = False
        imported_ids = []
        warnings = []
        for proposed in proposals:
            if source.kind == 'text' and normal(proposed.excerpt) not in normal(source.text):
                raise IntentRejected('房源片段不在真实来源中，请确认房源归属')
            label = proposed.label
            if not normal(label) or normal(label) not in normal(proposed.excerpt):
                label = None
                if partial and source.kind == 'image' and len(draft.candidates) == 1 and not target_id:
                    label = grounded_image_address(proposed, source.ref)
                if not label:
                    raise IntentRejected('房源名称缺少来源依据，请使用原文中的称呼')
                warnings.append(f'房源名称未获原文支持，使用资料中的地址{label}作为称呼')
            scope_text = candidate_scope(scope_source if source.kind == 'text' else proposed.excerpt,
                                         label, [*labels, label],
                                         include_image_header=source.kind == 'image' and len(draft.candidates) == 1)
            scoped_excerpt = normal(proposed.excerpt).strip('，,；; ')
            if scoped_excerpt not in scope_text:
                # A greeting before the first comma is not another listing.
                # Only remove a closed set of greetings, never arbitrary facts.
                scoped_excerpt = re.sub(r'^(?:您好|你好|大家好|哈喽)\s*[,，。!！]\s*', '', scoped_excerpt)
            if not scoped_excerpt or scoped_excerpt not in scope_text:
                raise IntentRejected('房源片段跨越其他候选，请按每套房分别提供依据')
            key = target_id or imported_candidate_id(source.ref, proposed.excerpt)
            if key in comparison.candidates and not target_id:
                continue
            candidate = comparison.candidates[key] if target_id else ImportedCandidate(candidate_id=key, label=label)
            candidate.source_refs = list(dict.fromkeys([*candidate.source_refs, source.ref]))
            # Retain the complete candidate scope, not only recognized fixed fields.
            # Image text remains a vision transcription, not independently verified OCR.
            candidate.passages.append(SourcePassage(source_ref=source.ref,
                text=scope_text, kind=source.kind))
            for field_data in proposed.fields:
                try:
                    fact = ImportedFieldEvidence(**field_data.model_dump(), source_ref=source.ref)
                except ValidationError:
                    if not partial:
                        raise
                    warnings.append(f'{label}的字段类型不符合契约，未采用该值')
                    if field_data.field not in get_args(AttributeKey) or normal(field_data.quote) not in scoped_excerpt:
                        continue
                    fact = ImportedFieldEvidence(field=field_data.field, value=None, status='unclear', quote=field_data.quote, source_ref=source.ref)
                if (partial and source.kind == 'image' and len(proposals) == 1
                        and fact.field == 'room_type' and fact.value == '合租' and fact.status == 'stated'):
                    quote = normal(fact.quote)
                    without_tags = re.sub(r'#[^\s#,。;]+', '', scoped_excerpt)
                    is_tag = quote.startswith('#') or (quote in scoped_excerpt and quote not in without_tags)
                    tags = [match[0] for match in re.finditer(
                        r'#([^\s#,。;]{2,18}?)合租(?:房)?(?=$|[\s#,。;])', scoped_excerpt
                    ) if match[1] in normal(label) and not re.match(r'求|找|想|征', match[1])]
                    needs_tag = is_tag or quote not in scoped_excerpt or not supported(fact)
                    if needs_tag and len(tags) == 1 and supported(fact.model_copy(update={'quote': scoped_excerpt})):
                        fact = fact.model_copy(update={'quote': tags[0]})
                    elif is_tag:
                        fact = fact.model_copy(update={'value': None, 'status': 'unclear'})
                try:
                    if normal(fact.quote) not in scoped_excerpt or not supported(fact):
                        raise IntentRejected('字段缺少可核对的原文依据，不能采用提取草稿')
                    grounded_field(fact, scope_text, scoped_excerpt)
                except IntentRejected:
                    if not partial:
                        raise
                    warnings.append(f'{label}的{fact.field}未获充分原文支持，保留未知')
                    if normal(fact.quote) not in scoped_excerpt:
                        continue
                    fact = fact.model_copy(update={'value': None, 'status': 'unclear'})
                self._merge_fact(comparison, candidate, fact)
            urls = re.findall(r'https?://[^\s<>，。]+', proposed.excerpt)
            if urls:
                candidate.source_url = urls[0][:2048]
            comparison.candidates[key] = candidate
            imported_ids.append(key)
            added = True
        if added:
            comparison.selected_ids = []
        comparison.notes = [str(note)[:300] for note in [*draft.notes, *warnings][-10:]]
        comparison.sources[source.ref] = {'kind': source.kind, 'message_id': source.message_id,
            'filename': source.filename, 'status': 'complete',
            'digest': digest, 'excerpts': [item.excerpt for item in proposals] if source.kind == 'text' else []}
        retire_duplicate_pending(comparison, scope, source, source.ref)
        if partial and not target_id:
            batch_complete = all(item.get('status') in ('complete', 'superseded')
                                 for item in comparison.sources.values())
            candidate_ids = (
                [item.candidate_id for item in comparison.candidates.values() if item.active]
                if batch_complete else imported_ids
            )
            adopt_confirmed_monthly_prices(comparison, candidate_ids, user_text, include_addresses=batch_complete)
        return self._save(scope, revision, comparison, control)

    def correct(self, scope, revision, candidate_id, fields, user_text, control, *, source_quote=None):
        _, comparison = self._load(scope, revision, control)
        candidate = comparison.candidates.get(candidate_id)
        if not candidate or not candidate.active:
            raise CandidateUnavailable('候选不属于当前比较')
        if candidate_id not in user_text and candidate.label not in user_text:
            raise IntentRejected('请明确纠正哪套房源及字段')
        ref = 'edit_' + hashlib.sha256((candidate_id + '\0' + user_text).encode()).hexdigest()[:24]
        labels = [label for item in comparison.candidates.values() if item.active for label in (item.label, item.candidate_id)]
        if sum(item.active and item.label == candidate.label for item in comparison.candidates.values()) > 1 and candidate_id not in user_text:
            raise IntentRejected('存在同名房源，请明确完整候选编号')
        target = candidate_id if candidate_id in user_text else candidate.label
        if source_quote is not None:
            if fields:
                raise IntentRejected('结构化字段与扩展资料更正请分别提交')
            scoped = candidate_scope(user_text, target, labels)
            quote = normal(source_quote)
            if (not quote or quote not in normal(scoped)
                    or not re.search(r'更正|纠正|实际|更新', scoped)
                    or re.search(r'不要|别(?!的)|暂不|先不|不修改|不更正|如果|假设|[?？]', scoped)):
                raise IntentRejected('扩展资料更正需要属于该房源的明确用户原文')
            # Save the full containing scope, so qualifiers outside a short quote
            # cannot be discarded. Keep original material for provenance/conflicts.
            passage = SourcePassage(source_ref=ref, text=scoped, kind='correction')
            if not any(p.source_ref == ref and p.text == scoped for p in candidate.passages):
                candidate.passages.append(passage)
            candidate.source_refs = list(dict.fromkeys([*candidate.source_refs, ref]))
            comparison.sources[ref] = {'kind': 'correction', 'status': 'complete', 'excerpts': [scoped]}
            return self._save(scope, revision, comparison, control)
        if not fields:
            raise IntentRejected('请提供要更正的字段或扩展资料原文')
        facts = [ImportedFieldEvidence(**proposed, source_ref=ref) for proposed in fields]
        other_names = [name for item in comparison.candidates.values() if item.active and item.candidate_id != candidate_id
                       for name in (item.label, item.candidate_id)]
        confirmed = [confirmed_monthly_clauses(fact, user_text, (candidate.label, candidate_id), other_names) for fact in facts]
        scoped = None
        if not confirmed or not all(confirmed):
            if (not re.search(r'改为|改成|更正|纠正|实际|更新|撤回', user_text)
                    or re.search(r'别(?!的)|先不|不要改|不修改|不能|不需要|不必|不允许|不想|拒绝|禁止|无需|不确认|未确认|没确认|请确认|[?？]', user_text)):
                raise IntentRejected('请明确纠正哪套房源及字段')
            scoped = candidate_scope(user_text, target, labels)
        evidence_clauses = []
        for index, fact in enumerate(facts):
            if normal(fact.quote) not in normal(user_text) or not supported(fact):
                raise IntentRejected('纠正值没有本轮原文依据')
            evidence_clauses.extend(confirmed[index] if scoped is None else grounded_field(fact, scoped))
            if fact.field in candidate.fields:
                candidate.history.append(candidate.fields[fact.field])
            candidate.fields[fact.field] = fact.model_copy(update={'status': 'corrected'})
            if fact.field == 'address':
                forget_origin(comparison, candidate_id)
                for mapping in ('locations', 'location_options', 'routes', 'transit'):
                    getattr(comparison.task, mapping).pop(candidate_id, None)
            comparison.task.attributes.pop(candidate_id, None)
        comparison.sources[ref] = {'kind': 'correction', 'status': 'complete', 'excerpts': evidence_clauses}
        return self._save(scope, revision, comparison, control)

    def remove(self, scope, revision, candidate_id, user_text, control):
        _, comparison = self._load(scope, revision, control)
        candidate = comparison.candidates.get(candidate_id)
        if not candidate or not candidate.active:
            raise CandidateUnavailable('候选不属于当前比较')
        labels = [label for item in comparison.candidates.values() if item.active for label in (item.label, item.candidate_id)]
        if sum(item.active and item.label == candidate.label for item in comparison.candidates.values()) > 1 and candidate_id not in user_text:
            raise IntentRejected('存在同名房源，请明确完整候选编号')
        target = candidate_id if candidate_id in user_text else candidate.label
        scoped = candidate_scope(user_text, target, labels)
        if (not re.search(r'移除|撤回|删除|不比较', scoped)
                or re.search(r'别(?!的)|先不|暂不|不要|不能|不需要|不必|不允许|不想|拒绝|禁止|无需|不撤回|不删除|不移除|[?？]', scoped)):
            raise IntentRejected('需要明确撤回指令')
        candidate.active = False
        forget_origin(comparison, candidate_id)
        for mapping in ('locations', 'location_options', 'routes', 'transit', 'attributes'):
            getattr(comparison.task, mapping).pop(candidate_id, None)
        comparison.selected_ids = [key for key in comparison.selected_ids if key != candidate_id]
        return self._save(scope, revision, comparison, control)
