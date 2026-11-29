"""行政区归一化与匹配（v2.3 新增）。

背景（v2.3 实测结论）：
  * 链家的区域筛选 URL（``{city}.lianjia.com/zufang/{slug}/``、``/xiaoqu/{slug}/``、
    ``/zufang/?keyword=``、``/zufang/?kw=``）**全部无法在免登录条件下生效**：
    - slug 形态一律 302 跳 ``clogin.lianjia.com/login``；
    - ``keyword`` / ``kw`` 查询参数被服务端忽略（"西湖" 与随机乱码返回的
      listing_id 集合完全相同）。
  * 但链家列表页的每个房源节点里**自带真实行政区**：
    ``<p class="content__list--item--des"><a href="/zufang/xihuqu4/">西湖区</a>-文教-金都城市芯宇 ...``

因此 v2.3 的区级定位策略是「**抓全市 + 解析每条房源的真实行政区 + 代码内精确过滤**」，
既不破「零登录」红线，也不是假装筛过。

本模块只做纯函数，方便单测与复用。
"""

from __future__ import annotations

import re

#: 行政区名常见行政后缀（归一化时剥离尾部的一个）
DISTRICT_SUFFIXES: tuple[str, ...] = ("区", "县", "市", "旗", "盟")

#: 「市区」等伪行政区/占位值 —— 视为无法定位
UNKNOWN_TOKENS: frozenset[str] = frozenset({"", "unknown", "市区", "周边", "附近", "-", "全部"})


def normalize_district(name: str | None) -> str:
    """行政区归一化：去空白 + 剥离尾部一个行政后缀。

    >>> normalize_district("西湖区")
    '西湖'
    >>> normalize_district("  上城 区 ")
    '上城'
    """
    if not name:
        return ""
    s = re.sub(r"\s+", "", name)
    for suffix in DISTRICT_SUFFIXES:
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)]
            break
    return s


def strip_city_prefix(district: str, city: str | None) -> str:
    """去掉行政区里冗余的城市前缀。

    用户常把 ``杭州西湖区`` 整体填进「区域」框；这里去掉已单独填写的城市名，
    让 ``city=杭州, district=杭州西湖区`` 等价于 ``city=杭州, district=西湖区``。
    """
    if not district or not city:
        return district
    s = district.strip()
    for prefix in {city.strip(), normalize_district(city)}:
        if prefix and len(prefix) >= 2 and s.startswith(prefix):
            stripped = s[len(prefix):].strip()
            if stripped:
                return stripped
    return s


def district_group_key(name: str | None) -> str:
    """把同一行政区的不同写法归到同一个分组键（用于展示层统一写法）。

    比 :func:`normalize_district` 多剥一层「新区 / 老区」前缀限定词，
    因为链家同一个区会出现两种写法，且两种都合法：

    >>> district_group_key("浦东新区")
    '浦东'
    >>> district_group_key("浦东")
    '浦东'
    >>> district_group_key("徐汇区"), district_group_key("徐汇")
    ('徐汇', '徐汇')

    注意：这里**只用于分组**（决定"这两种写法是不是同一个区"），
    不参与用户查询匹配——匹配仍用 :func:`district_matches`
    （前缀容忍，用户写「浦东」能命中「浦东新区」）。
    """
    base = normalize_district(name)
    if len(base) > 1 and base[-1] in ("新", "老"):
        return base[:-1]
    return base


def is_unknown_district(name: str | None) -> bool:
    """判断行政区是否"不可定位"（缺失 / 占位值）。"""
    if not name:
        return True
    s = re.sub(r"\s+", "", name)
    return s.lower() in UNKNOWN_TOKENS


def district_matches(actual: str | None, query: str) -> bool:
    """房源实际行政区是否命中用户查询。

    匹配规则（依次尝试）：
      1. 归一化后完全相等 —— ``西湖区`` vs ``西湖``；
      2. 归一化后互为前缀 —— 容忍用户只写「西湖区某板块」这类长输入；
      3. 行政区不可定位 → **不匹配**（宁可少给，也不给错区的房源）。

    >>> district_matches("西湖区", "西湖区")
    True
    >>> district_matches("上城区", "西湖")
    False
    """
    if is_unknown_district(actual):
        return False
    a = normalize_district(actual)
    q = normalize_district(query)
    if not q:
        return False
    return a == q or a.startswith(q) or q.startswith(a)


__all__ = [
    "DISTRICT_SUFFIXES",
    "UNKNOWN_TOKENS",
    "district_group_key",
    "district_matches",
    "is_unknown_district",
    "normalize_district",
    "strip_city_prefix",
]
