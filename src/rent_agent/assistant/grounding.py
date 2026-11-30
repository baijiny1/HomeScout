"""Conservative validation of model-extracted fields against trusted user text."""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal

from pydantic import ValidationError

from rent_agent.models.constraints import UserConstraints
from rent_agent.region import normalize_district


class NeedsClarification(Exception):
    def __init__(self, fields: list[str], reason: str):
        super().__init__(reason)
        self.fields = fields
        self.reason = reason


def _denied(clause: str) -> bool:
    clause = re.sub(r"(?:不能|不要|不)(?:超过|高于|多于)", "至多", clause)
    return bool(re.search(r"不要|不想|不接受|不能|不行|别|拒绝|太贵|不考虑|不是", clause))


def _chinese_amount(text: str) -> int:
    digits = {char: number for number, char in enumerate("零一二三四五六七八九")}
    digits.update({"两": 2, "〇": 0})
    total = section = number = 0
    for char in text:
        if char in digits:
            number = digits[char]
        elif char == "万":
            total += (section + number) * 10000
            section = number = 0
        else:
            section += (number or 1) * {"十": 10, "百": 100, "千": 1000}[char]
            number = 0
    return total + section + number


def _amounts(clause: str) -> set[int]:
    values = set()
    for number, unit in re.findall(r"(?<![\d.\-])(\d+(?:\.\d+)?)\s*(万|千|k)?", clause, re.I):
        value = Decimal(number) * {"万": 10000, "千": 1000, "k": 1000, "": 1}[unit.lower()]
        if value == int(value):
            values.add(int(value))
    for match in re.finditer(r"[零〇一二两三四五六七八九十百千万]+", clause):
        word = match.group()
        if re.search(r"[百千万][一二两三四五六七八九]$", word) and "零" not in word:
            continue  # e.g. 三千五 is ambiguous; ask for an explicit amount.
        if any(unit in word for unit in "百千万"):
            values.add(_chinese_amount(word))
    return values


def _supported(field: str, value, text: str, initial: bool) -> bool:
    # Whole-turn uncertainty/retraction takes precedence over an earlier phrase.
    if re.search(r'如果|假如|假设|要是|先别|暂不|先不|不修改|别修改|还是要|仍然保持|[?？]', text):
        return False
    clauses = re.split(r"[，,。！？!?；;\n]", text)
    for clause in clauses:
        if _denied(clause):
            continue
        if field in ("city", "district"):
            if isinstance(value, str) and normalize_district(value) in clause:
                return True
        elif field == "room":
            if value is None:
                if re.search(r"(?:房型|租住类型).*不限|(?:整租.*合租|合租.*整租).*(?:都行|都可以|不限)", clause):
                    return True
            elif value in clause:
                return True
        elif field == "top_k":
            if re.search(rf"(?:前\s*{value}(?!\d)|(?<!\d){value}\s*(?:套|条|个))", clause):
                return True
        elif field == "max_rent" and value in _amounts(clause):
            if re.search(r'押金|保证金|中介费|服务费|总费用|总价|水电|物业费|负', clause):
                continue  # Ambiguous mixed-fee clauses need an explicit rent-only reply.
            if re.search(r"预算|月租|租金|以内|以下|不超过|至多|最多|上限|提高|降到|放宽|调整|改成|改为|接受", clause):
                return True
            if initial and value >= 100:
                return True
            if re.fullmatch(r"\s*\d+(?:元|块)?(?:吧|可以|以内)?\s*", clause):
                return True
    return False


def validate_user_patch(
    current: UserConstraints | None, patch: dict, *, user_text: str, confirmed: dict | None = None
) -> UserConstraints:
    if not isinstance(user_text, str) or not user_text.strip():
        raise NeedsClarification([], "需要本轮真实用户需求，不能由工具自行声明授权")
    allowed = {"city", "district", "max_rent", "room", "top_k"}
    unsupported = set(patch) - allowed
    # Legacy schemas contain a nullable deposit preference, not verified fee data.
    if unsupported == {"deposit"} and patch.get("deposit") is None:
        unsupported.clear()
    if unsupported:
        raise NeedsClarification(sorted(unsupported), "这些条件目前没有可核验的数据或筛选能力")
    data = current.model_dump() if current else dict(confirmed or {})
    text = unicodedata.normalize("NFKC", user_text)
    text = re.sub(r"(?<=\d)[,，](?=\d{3}(?:\D|$))", "", text)
    missing = [field for field in ("city", "district", "max_rent") if not patch.get(field) and not data.get(field)]
    if missing:
        raise NeedsClarification(missing, "请补充城市、行政区和最高月租")
    for field, value in patch.items():
        if field not in allowed:
            continue
        if field in data and data[field] == value:
            continue
        if current is None and ((field == "top_k" and value == 10) or (field == "room" and value is None)):
            continue
        if not _supported(field, value, text, current is None):
            raise NeedsClarification([field], "该条件未在本轮用户输入中明确提出，或存在否定/歧义")
        data[field] = value
    try:
        return UserConstraints.model_validate(data)
    except ValidationError as exc:
        raise NeedsClarification([str(error["loc"][0]) for error in exc.errors()], "条件格式或范围不正确") from None


def validate_partial_patch(pending: dict, patch: dict, *, user_text: str) -> dict:
    text = unicodedata.normalize('NFKC', user_text)
    data = dict(pending)
    for field, value in patch.items():
        if field not in {'city', 'district', 'max_rent', 'room', 'top_k'}:
            raise NeedsClarification([field], '不支持的筛选条件')
        if field in data and data[field] == value:
            continue
        if field not in data and ((field == 'top_k' and value == 10) or (field == 'room' and value is None)):
            data[field] = value
            continue
        if not _supported(field, value, text, True):
            raise NeedsClarification([field], '请明确该条件，不能从模型建议中获取授权')
        data[field] = value
    return data
