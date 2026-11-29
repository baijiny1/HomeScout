"""58 同城数据源适配器（v2.7 新增）。

实测结论（2026-10-22，杭州 ``hz.58.com``）
---------------------------------------
====================  ==========================================================
请求                   结果
====================  ==========================================================
``/zufang/`` 第 1 次    **HTTP 200 / 838KB / 真房源 30 条**
``/zufang/`` 第 2 次起  **HTTP 200 但仅 712B** —— ``@@xxzlGatewayUrl`` 反爬挑战
冷却 45s 后重试         仍被拦（不是简单限流）
``m.58.com/hz/zufang/`` 同上，也被拦
``/xihuqu/zufang/``      同上（**区级 URL 不可用**，与链家同样的结论）
====================  ==========================================================

所以本适配器的定位是：**尽力而为的补充源**。同一 IP 一次会话里通常只有
第一次请求能拿到数据，因此 pipeline 必须容忍它返回"被拦截"，并把真实
原因反馈给用户，而不是静默吞掉。

为什么用 JSON-LD 而不是 DOM 选择器
----------------------------------
58 页面里有一块 ``application/ld+json``（schema.org ``ItemList``），每个
条目自带**结构化**的价格 / 面积 / 户型 / **所属区域** / 详情 URL：

.. code-block:: json

    {"@type": "ItemList", "numberOfItems": 30, "itemListElement": [
      {"item": {"url": "https://hz.58.com/zufang/88667331030109x.shtml",
                "name": "义蓬购物中心，7 号线旁…",
                "offers": {"price": "1100元/月"},
                "additionalProperty": [
                  {"name": "面积", "value": "40㎡"},
                  {"name": "户型", "value": "1室"},
                  {"name": "所属区域", "value": "钱塘 义蓬"}]}}]}

这解决了 v2.2 踩过的"DOM 一改版选择器全 miss"的坑——JSON-LD 是给搜索引擎的
**契约**，比 class 名稳定得多。而且 ``所属区域`` 形如 ``"西湖 西湖三墩"``，
前半段就是**行政区**，正好喂给既有的行政区硬过滤。

合规
----
``hz.58.com/robots.txt`` 对 ``User-agent: *`` 只有一条 ``Disallow: /*?*``
（禁止带查询串的路径）。本适配器只请求**不带 query 的** ``/zufang/``，
符合 robots 约定；请求间隔同样遵守 §9.4 的 QPS ≤ 1。
"""

from __future__ import annotations

import json
import re

from rent_agent.config import Settings, load_settings
from rent_agent.models.listing import Listing, make_listing
from rent_agent.models.result import SourceFetch
from rent_agent.scraper.base import HttpClient, HttpError, looks_like_login_redirect
from rent_agent.scraper.blocks import detect_block, detect_room_type

#: 58 城市站点码（``{city}.58.com``）。不认识的 city 返回 ``None``，绝不瞎猜。
CITY_NAME_TO_SITE: dict[str, str] = {
    "北京": "bj",
    "上海": "sh",
    "广州": "gz",
    "深圳": "sz",
    "杭州": "hz",
    "南京": "nj",
    "苏州": "su",
    "武汉": "wh",
    "成都": "cd",
    "西安": "xa",
    "重庆": "cq",
    "天津": "tj",
    "长沙": "cs",
    "青岛": "qd",
    "郑州": "zz",
    "合肥": "hf",
    "济南": "jn",
}

_LD_RE = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S
)
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def resolve_site(city: str) -> str | None:
    """城市名 → 58 站点码；认不出来返回 ``None``。"""
    s = city.strip()
    if s in CITY_NAME_TO_SITE:
        return CITY_NAME_TO_SITE[s]
    return CITY_NAME_TO_SITE.get(s.lower())


def build_list_url(city: str) -> str | None:
    """58 全市租房列表页 URL（**不带任何查询串**，以符合 robots 的 ``Disallow: /*?*``）。"""
    site = resolve_site(city)
    if site is None:
        return None
    return f"https://{site}.58.com/zufang/"


def _first_number(value: object) -> int | None:
    m = _NUM_RE.search(str(value if value is not None else ""))
    if not m:
        return None
    try:
        return int(float(m.group()))
    except ValueError:
        return None


def _split_region(raw: str) -> tuple[str, str]:
    """``"西湖 西湖三墩"`` → ``("西湖", "西湖三墩")``。

    58 的「所属区域」固定是 ``行政区 板块``（有时只有行政区）。
    行政区段不带「区」字（``西湖``），正好交给
    :func:`rent_agent.region.normalize_district` 做后缀归一化。
    """
    parts = [p for p in re.split(r"[\s,，、]+", raw.strip()) if p]
    if not parts:
        return "unknown", "unknown"
    district = parts[0]
    plate = parts[1] if len(parts) > 1 else "unknown"
    return district, plate


def parse_jsonld_items(
    html: str, *, city: str
) -> list[Listing]:
    """从 58 页面里抽出 JSON-LD ``ItemList`` → ``Listing[]``。

    逐条容错：缺 URL / 价格解析不出 / 行政区缺失 → 跳过该条（**不编造数据**）。
    """
    room_type = detect_room_type(html)  # 整租 / 合租 / unknown（页面自述）
    out: list[Listing] = []

    for raw_block in _LD_RE.findall(html):
        try:
            doc = json.loads(raw_block.strip())
        except (ValueError, TypeError):
            continue
        candidates: list[dict] = []
        if isinstance(doc, dict):
            candidates.append(doc)
            main = doc.get("mainEntity")
            if isinstance(main, dict):
                candidates.append(main)
        elif isinstance(doc, list):
            candidates.extend(x for x in doc if isinstance(x, dict))

        for node in candidates:
            if node.get("@type") != "ItemList":
                continue
            for entry in node.get("itemListElement") or []:
                if not isinstance(entry, dict):
                    continue
                item = entry.get("item")
                if not isinstance(item, dict):
                    continue

                url = str(item.get("url") or "").strip()
                if not url.startswith("http"):
                    continue

                offers = item.get("offers")
                price_raw = offers.get("price") if isinstance(offers, dict) else None
                rent = _first_number(price_raw)
                if rent is None or rent <= 0:
                    continue

                props: dict[str, str] = {}
                for p in item.get("additionalProperty") or []:
                    if isinstance(p, dict) and p.get("name"):
                        props[str(p["name"])] = str(p.get("value") or "")

                district, plate = _split_region(props.get("所属区域", ""))
                if district == "unknown":
                    continue  # 行政区定位不了 → 宁可不收，也绝不串区

                out.append(
                    make_listing(
                        source_url=url,
                        title=str(item.get("name") or "unknown").strip() or "unknown",
                        monthly_rent=rent,
                        area_sqm=_first_number(props.get("面积")) or "unknown",
                        # 58 的「户型」是几室（1室/2室），不是整租/合租；
                        # 整租/合租取自页面自述，识别不出就 unknown。
                        room_type=room_type,
                        district=district,
                        plate=plate,
                        source_platform="58",
                    )
                )
    return out


class W58Adapter:
    """58 同城适配器（补充数据源，尽力而为）。"""

    platform = "58"
    label = "58同城"
    robots_note = "robots.txt 对 User-agent:* 仅禁止带查询串路径（Disallow: /*?*）；本适配器只请求无 query 的 /zufang/"

    def __init__(
        self, client: HttpClient | None = None, *, settings: Settings | None = None
    ) -> None:
        self.settings = settings or load_settings()
        self.client = client or HttpClient(self.settings)

    @classmethod
    def default(cls) -> W58Adapter:
        return cls()

    def supports(self, city: str) -> bool:
        return resolve_site(city) is not None

    def fetch(
        self, *, city: str, district: str | None = None, html: str | None = None
    ) -> SourceFetch:
        """抓一次 58 列表页。

        Args:
            html: 测试用正文（夹具回放，NFR-M6 测试不打线上）。
        """
        url = build_list_url(city)
        if url is None:
            return SourceFetch(
                platform=self.platform,
                status="unsupported",
                detail=f"58 未收录该城市站点码：{city}",
            )

        if html is None:
            try:
                resp = self.client.get_meta(url)
            except HttpError as e:
                return SourceFetch(
                    platform=self.platform,
                    status="failed",
                    detail=f"请求失败：{e}",
                )
            if looks_like_login_redirect(resp.final_url):
                return SourceFetch(
                    platform=self.platform,
                    status="blocked",
                    detail=f"跳转到登录页后才给列表（{resp.final_url}），免登录不可用",
                    http_status=resp.status_code,
                )
            html = resp.text

        blocked = detect_block(html)
        if blocked:
            return SourceFetch(platform=self.platform, status="blocked", detail=blocked, http_status=200)

        listings = parse_jsonld_items(html, city=city)
        if not listings:
            return SourceFetch(
                platform=self.platform,
                status="empty",
                detail="页面可达但未解析到房源（58 改版或结构变化）",
            )
        return SourceFetch(
            platform=self.platform,
            status="ok",
            detail=f"解析到 {len(listings)} 条",
            listings=listings,
            pages=1,
            http_status=200,
        )

    def close(self) -> None:
        self.client.close()


__all__ = ["CITY_NAME_TO_SITE", "W58Adapter", "build_list_url", "parse_jsonld_items", "resolve_site"]
