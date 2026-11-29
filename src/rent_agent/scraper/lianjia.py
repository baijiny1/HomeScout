from __future__ import annotations

import re
import time
from collections.abc import Mapping

from selectolax.lexbor import LexborHTMLParser as _TreeParser  # selectolax 1.0+ API

from rent_agent.config import Settings, load_settings
from rent_agent.models.execution import SearchControl, SearchStopped
from rent_agent.models.listing import Listing, make_listing
from rent_agent.models.result import ScrapeOutcome
from rent_agent.pipeline.errors import ScrapeError
from rent_agent.region import district_matches
from rent_agent.scraper.base import HttpClient, HttpError

# 城市码映射（系统框架 §9.2 + §14.2 已知限制）
CITY_KEYWORD_TO_CODE: dict[str, str] = {
    "上海": "sh",
    "sh": "sh",
    "北京": "bj",
    "bj": "bj",
    "深圳": "sz",
    "sz": "sz",
    "广州": "gz",
    "gz": "gz",
    "杭州": "hz",
    "hz": "hz",
    "成都": "cd",
    "cd": "cd",
    "南京": "nj",
    "nj": "nj",
    "武汉": "wh",
    "wh": "wh",
}


def resolve_city_code(city: str) -> str:
    """城市名 → 链家站点码。

    v2.3：``city`` 是独立必填字段，不再从一整句里猜。认不出来时回退 ``sh``
    （保持 v2.2 行为），并在 URL 里保留原始城市名便于排查。
    """
    s = city.strip()
    if s in CITY_KEYWORD_TO_CODE:
        return CITY_KEYWORD_TO_CODE[s]
    return CITY_KEYWORD_TO_CODE.get(s.lower(), "sh")


def build_search_url(city: str, page: int = 1) -> str:
    """构造链家列表页 URL（v2.3）。

    **v2.3 关键变更**：不再拼 ``?keyword=``。实测该查询参数被链家服务端
    完全忽略（"西湖" 与随机乱码返回的 listing_id 集合交集 = 全集），
    拼上去只会造成"已筛选"的错觉。改为抓全市列表页，
    区级定位下放到 :mod:`rent_agent.pipeline.filter` 用真实行政区字段过滤。
    """
    code = resolve_city_code(city)
    return f"https://{code}.lianjia.com/zufang/?pg={page}"


# ---- 解析：最小 5 字段（系统框架 §5.2 / §9.3） ----

# 真实链家列表页 DOM 结构会随版本变化；本 MVP 使用一组
# 容错的 fallback 选择器（每个字段都按"新→旧"顺序回退）。
#
# v2.2 (2026-10-20)：适配链家新版 DOM
#   - 列表项：div.content__list--item  ← 已正确
#   - 标题  ：.content__list--item--title （注意是 --title，不是 .title）
#   - URL   ：.content__list--item--title a[href]
#   - 价格  ：.content__list--item-price（不含 em）
#   - 描述  ：.content__list--item--des（小区/户型/面积/楼层）
#   - room 标记：真实链家把「整租/合租」放在 title 前缀，不在 descr
LISTING_SELECTOR_CANDIDATES = (
    "div.content__list--item",
    "li.house-list__item",
    ".list-item",
)


def _first(node, selectors: tuple[str, ...], *, attr: str = "text") -> str | None:
    for sel in selectors:
        n = node.css_first(sel)
        if n is None:
            continue
        if attr == "text":
            txt = n.text(strip=True)
            if txt:
                return txt
        elif attr == "href":
            href = n.attributes.get("href") if hasattr(n, "attributes") else None
            if href:
                return href
    return None


# 新版链家 DOM（v2.2 适配）→ 旧版兜底（保持向后兼容）
_TITLE_SEL = (
    ".content__list--item--title",
    ".title a",
    "a.title",
    ".house-title a",
)
_URL_SEL = (
    ".content__list--item--title a",
    ".content__list--item--title",
    ".title a",
    "a.title",
    ".house-title a",
)
_RENT_SEL = (
    ".content__list--item-price",
    ".content__list--item-main em",
    ".price em",
    ".money",
)
_DESCR_SEL = (
    ".content__list--item--des",
    ".content__list--item--main",
    ".content__list--item p",
    ".room-info",
    ".des",
)


def _extract_district_plate(node) -> tuple[str, str]:
    """从 ``.content__list--item--des`` 抽出 (行政区, 板块)。

    真实 DOM 形如::

        <p class="content__list--item--des">
          <a href="/zufang/xihuqu4/">西湖区</a>-<a href="/zufang/wenjiao/">文教</a>-
          <a title="金都城市芯宇" href="/zufang/c1811.../">金都城市芯宇</a>
          <i>/</i>98.50㎡ ...
        </p>

    第 1 个 ``<a>`` 是行政区、第 2 个是板块（板块有时缺失，如直营整租）。
    广告位没有行政区链接 → 返回 ``("unknown", "unknown")``（绝不编造）。
    """
    des = node.css_first(".content__list--item--des") or node.css_first(".room-info")
    if des is None:
        return "unknown", "unknown"
    links = des.css("a")
    if not links:
        return "unknown", "unknown"
    district = links[0].text(strip=True) or "unknown"
    plate = links[1].text(strip=True) if len(links) > 1 else "unknown"
    return district, (plate or "unknown")


def _parse_list_page(html: str, *, base_url: str | None = None) -> list[Listing]:
    """解析列表页 → Listing[]。缺失字段填 ``"unknown"``。

    ``base_url`` 用于把链家列表页里 href 的「相对路径」（如 ``/zufang/HZxxx.html``）
    补全为绝对 URL，避免前端 ``<a href>`` 点开 404。
    """
    tree = _TreeParser(html)
    out: list[Listing] = []
    for selector in LISTING_SELECTOR_CANDIDATES:
        nodes = tree.css(selector)
        if nodes:
            break
    else:
        return []

    for node in nodes:
        title = _first(node, _TITLE_SEL, attr="text") or "unknown"
        rent_text = _first(node, _RENT_SEL, attr="text") or ""
        url = _first(node, _URL_SEL, attr="href") or ""
        descr = _first(node, _DESCR_SEL, attr="text") or ""

        # 提取月租（数字）
        m = re.search(r"\d+", rent_text.replace(",", ""))
        monthly_rent = int(m.group()) if m else 0

        # 提取面积 / 户型（room 标记在新版链家里位于 title 前缀）
        area_sqm, room_type = _split_area_room(title, descr)

        # v2.3：提取真实行政区 / 板块（免登录区域定位的唯一可信来源）
        district, plate = _extract_district_plate(node)

        if not url:
            continue  # 没有链接视为解析失败，跳过

        # 真实链家列表页里的 href 是「/zufang/HZxxx.html」这种相对路径，
        # 没有 base_url（仅测试场景）时直接保留原值。
        if base_url and url.startswith("/"):
            url = base_url.split("/zufang/")[0] + url

        out.append(
            make_listing(
                source_url=url,
                title=title,
                monthly_rent=monthly_rent,
                area_sqm=area_sqm,
                room_type=room_type,
                district=district,
                plate=plate,
                # v2.8 多平台契约：每个 adapter 必须显式标注自己来自哪个平台。
                # "lianjia" 同时覆盖贝壳租房 API（shared by KeApiAdapter）
                # 与链家列表页 HTML 解析（LianjiaAdapter）两条路径；
                # 它们对外**都是贝壳/链家生态**，合并展示。
                source_platform="lianjia",
            )
        )
    return out


def _split_area_room(title: str, descr: str) -> tuple[str, str]:
    """从「整租·金都城市芯宇 2室2厅 南」+「西湖区-.../98.50㎡/...」中拆字段。

    area 从 descr 抽「98.50㎡」；room 从 title 或 descr 抽「整租/合租」标记。
    任何字段提取不到 → "unknown"。
    """
    area = "unknown"
    room = "unknown"
    m = re.search(r"(\d+(?:\.\d+)?)\s*㎡", descr)
    if m:
        try:
            area = int(float(m.group(1)))
        except ValueError:
            area = "unknown"
    for tag in ("整租", "合租"):
        if tag in title or tag in descr:
            room = tag
            break
    return area, room


# ---- Adapter ----

#: 判断房源是否落在目标行政区（未指定 district 时全部视为命中）
def _is_target(listing: Listing, district: str | None) -> bool:
    if not district:
        return True
    return district_matches(
        listing.district if isinstance(listing.district, str) else None, district
    )


def _prioritize(
    listings: list[Listing], district: str | None, max_total: int
) -> list[Listing]:
    """存储上限 ``max_total`` 条，但**优先保留目标行政区的房源**。

    背景：链家一页 30 条、市内混排，目标行政区通常只占 ~7%。若直接
    ``listings[:50]`` 截断，后几页的目标区房源会被整段切掉。
    这只影响「保留哪些」，不做剔除（剔除是 pipeline 的职责）。
    """
    if not district:
        return listings[:max_total]
    matched = [x for x in listings if _is_target(x, district)]
    others = [x for x in listings if not _is_target(x, district)]
    return (matched + others)[:max_total]


class LianjiaAdapter:
    """链家列表页适配器（系统框架 §5.6 / §9.1）。"""

    def __init__(
        self,
        client: HttpClient | None = None,
        *,
        respect_robots_txt: bool = True,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.client = client or HttpClient(self.settings)
        self.respect_robots_txt = respect_robots_txt

    @classmethod
    def default(cls) -> LianjiaAdapter:
        return cls()

    def fetch_listings(
        self,
        *,
        city: str,
        district: str | None = None,
        max_pages: int | None = None,
        max_total: int | None = None,
        target_matches: int | None = None,
        page_payloads: Mapping[int, str] | None = None,
        control: SearchControl | None = None,
        max_rent: int | None = None,
        room: str | None = None,
    ) -> ScrapeOutcome:
        """抓取链家列表页并解析。

        v2.3：``city`` / ``district`` 分开传。抓取阶段只按 ``city`` 取全市
        列表页（区域 slug 需登录，见 :mod:`rent_agent.region` 说明），
        真正的区级硬过滤在 pipeline 层用房源自带的行政区字段完成。

        Args:
            district: 目标行政区。**仅用于抓取策略优化**（提前停止 / 保留优先），
                不做任何剔除——剔除是 pipeline 的职责。
            target_matches: 集满这么多条目标行政区房源即可提前停止翻页。
                ``None`` 表示翻满 ``max_pages``。

        失败页跳过、继续下一页；全部失败 → 抛 :class:`ScrapeError`。
        """
        max_pages = max_pages or self.settings.max_pages
        max_total = max_total or self.settings.max_total_listings
        if control is not None and hasattr(self.client, "control"):
            self.client.control = control

        listings: list[Listing] = []
        pages_attempted = 0
        pages_succeeded = 0
        pages_failed: list[int] = []
        t0 = time.monotonic()
        last_response_at: float | None = None
        stop_reason = "page_limit"

        for page in range(1, max_pages + 1):
            if control is not None:
                try:
                    control.check()
                except SearchStopped as exc:
                    stop_reason = exc.reason
                    break
            html: str | None = None
            try:
                if page_payloads is not None:
                    pages_attempted += 1
                    payload = page_payloads.get(page)
                    if payload is None:
                        # 测试场景下，没传该页 → 视为失败
                        raise HttpError(f"no fixture for page {page}")
                    html = payload
                    items = _parse_list_page(html)  # 测试场景：fixture 自带绝对 URL
                else:
                    if last_response_at is not None:
                        remaining = max(0.0, last_response_at + 1.0 - time.monotonic())
                        if control is not None:
                            control.wait(remaining)
                        else:
                            time.sleep(remaining)
                    url = build_search_url(city, page=page)
                    pages_attempted += 1
                    html = self.client.get(url)
                    last_response_at = time.monotonic()
                    items = _parse_list_page(html, base_url=url)
                # 检测 403 错误页：空 body 且无任何 item
                if page_payloads is not None and html.startswith("<403>"):
                    raise HttpError("403")
                if control is not None:
                    control.check()
                listings.extend(items)
                pages_succeeded += 1
                # v2.3 抓取策略：已知目标行政区时，集满 target_matches 条就停；
                # 否则按旧的 max_total 容量上限提前停（避免无谓请求）。
                if district:
                    # v2.3：按**唯一**房源计数（链家跨页反复投放同一套房源，
                    # 按原始条数计数会误以为已集满而提前停止）。
                    matched = len(
                        {
                            x.fingerprint
                            for x in listings
                            if district_matches(
                                x.district if isinstance(x.district, str) else None, district
                            )
                            and (max_rent is None or 100 <= x.monthly_rent <= max_rent)
                            and (room is None or x.room_type in (room, "unknown"))
                        }
                    )
                    if target_matches is not None and matched >= target_matches:
                        stop_reason = "target_met"
                        break
                elif len(listings) >= max_total:
                    # 已知目标行政区时，存储上限由 _prioritize() 处理；
                    # 这里继续翻页，否则第 2 页就把目标区房源截没了。
                    break
            except SearchStopped as exc:
                stop_reason = exc.reason
                break
            except Exception:  # noqa: BLE001 - 下一页仍检查预算
                pages_failed.append(page)
                # 继续下一页
                continue

        duration_ms = int((time.monotonic() - t0) * 1000)

        if pages_succeeded == 0 and stop_reason not in ("cancelled", "time_budget"):
            # 三页全失败 → ScrapeError（系统框架 §5.4 / §8.1 / §9.1）
            raise ScrapeError("链家本次不可用：三页均失败")

        return ScrapeOutcome(
            listings=_prioritize(listings, district, max_total),
            pages_attempted=pages_attempted,
            pages_succeeded=pages_succeeded,
            pages_failed=pages_failed,
            duration_ms=duration_ms,
            stop_reason=stop_reason,
        )

    def close(self) -> None:
        self.client.close()


__all__ = [
    "LianjiaAdapter",
    "build_search_url",
    "resolve_city_code",
    "_parse_list_page",
]
