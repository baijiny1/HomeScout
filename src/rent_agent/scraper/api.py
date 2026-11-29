"""贝壳/链家 App 列表 API 适配器（v2.4 新增 · 主数据源）。

为什么不再只靠 HTML 列表页（v2.3 实测结论）
-------------------------------------------
v2.3 的做法是「抓全市 HTML 列表页 → 用房源自带的行政区字段做本地过滤」。
在**免登录**前提下这是当时唯一可行的定位方式，但实测有两个硬伤：

1. **全市流按行政区摊薄得极厉害。** 杭州 8 页累计 31 套唯一房源，
   其中西湖区只有 **2 套**；再翻到 40 页也是 2~3 套（链家反复投放同一小池子）。
   ⇒ Top-10 永远凑不满，用户看到的就只有 1~2 条。
2. **翻页救不了。** 第 4 页起 new=0，`RENT_AGENT_MAX_PAGES` 调大到 8 也没用。

而链家所有**服务端**的区域筛选入口（`/zufang/{slug}/`、`/xiaoqu/{slug}/`、
`?keyword=`、`?kw=`、m. 站的 `/chuzu/{city}/zufang/{slug}/`）在免登录时全部失效：
slug 形态一律 302 跳 `clogin`，`keyword` / `kw` 被服务端忽略
（"西湖" 与随机乱码返回的 listing_id 集合完全相同）。

本模块改用的数据源
----------------
``GET https://app.api.ke.com/Rentplat/v1/house/list``

实测结论（2026-10-21）：
  * 免登录、``robots.txt`` 为 ``User-agent: *`` / ``Disallow:``（空 = 全允许）；
  * 返回**结构化 JSON**，自带 ``district_name`` / ``bizcircle_name`` /
    ``rent_price_listing`` / ``rent_area`` / ``layout``，不需要 DOM 选择器
    （彻底消灭 v2.2 那种「DOM 改版就全 miss」的问题）；
  * 支持 ``cur_page`` 深翻页；
  * 房源池与 HTML 列表页**零交集**，是独立且大得多的池子。

⚠️ 实测更正（2026-10-22 · 20 页逐页统计）
-------------------------------------
两处**早期结论被推翻**，这里写的是复核后的实测事实：

1. **``max_price`` / ``min_price`` 被服务端完全忽略。**
   早期注释写的是"``max_price`` 实测生效"，那是**把列表流的轮播噪声当成了
   过滤生效**。复核用的决定性判据是"若被采纳，结果必然越界"：
   ``max_price=1000`` 仍返回 8093 元/月的房源（29/30 条越界），
   ``min_price=60000`` 仍返回 900 元/月的房源（30/30 条越界）。
   ⇒ 参数仍会发送（若将来生效即可白捡），但**预算收敛 100% 靠本地过滤**。

2. **``total=63777`` 是虚标，真实池子极小且大量轮播。**
   杭州 ``city_id=330100`` 逐页实测（每页 30 条）：

   ==========  ==========================  ==========================
   指标        早前记载                    复核实测（20 页 / 600 次曝光）
   ==========  ==========================  ==========================
   ``total``   63777 套                    虚标，不可用
   全市唯一    110 套                      **97 套**
   西湖区唯一  11 套                       **11 套**
   西湖区首现  「第 5 页集满 10 套」        第 1/2/3 页 → 8 套；第 15/16 页 → 11 套
   ==========  ==========================  ==========================

   同一套房源被反复投放（西湖区 27 次曝光只有 7 套唯一）。
   **这意味着"给不满 Top-10"多半不是 bug，而是该区房源池的真实天花板**；
   所以 :class:`KeApiAdapter` 会把 ``district_unique`` / ``district_distinct``
   / ``pool_exhausted`` 一并回报，由 pipeline 如实透出（见
   ``docs/known-limitations.md`` §2.6）。

合规与礼貌
----------
  * 遵守 ``app.api.ke.com/robots.txt``（``Disallow`` 为空）；
  * 请求间隔 ≥ 1s（系统框架 §9.4 QPS ≤ 1），默认最多 6 页；
  * 集满用户要的 Top-K 立即提前停止，不做无谓请求；
  * **不注入登录 Cookie、不绕过验证码**，API 不可用时回退 HTML 适配器。

区域定位口径（诚实说明）
------------------------
该 API **没有**服务端行政区筛选参数（已实测 ``district_id`` / ``area_id`` /
``condition`` / ``filters`` / ``bizcircle_id`` / ``district_name`` 等 20+ 种写法
均不生效，见 ``docs/known-limitations.md`` §2.3），也没有价格收敛参数（见上）。
因此区级定位与预算过滤**全部在客户端**完成——但因为池子足够大，
**能真正筛出接近 Top-K 的结果**，而不是 v2.3 那种「全市 30 条里只有 2 条是目标区」。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping

from rent_agent.config import Settings, load_settings
from rent_agent.logging import log_event
from rent_agent.models.execution import SearchControl, SearchStopped
from rent_agent.models.listing import Listing, make_listing
from rent_agent.models.result import ScrapeOutcome
from rent_agent.pipeline.errors import ScrapeError
from rent_agent.pipeline.filter import MIN_PLAUSIBLE_RENT
from rent_agent.region import (
    DISTRICT_SUFFIXES,
    district_group_key,
    district_matches,
)
from rent_agent.scraper.base import HttpClient, HttpError
from rent_agent.scraper.lianjia import resolve_city_code

#: 城市名 → 贝壳 ``city_id``（2026-10-21 逐个实测 ``status=0`` 且有数据）。
#: **不认识的 city 返回 None**，由上层决定回退策略（绝不瞎猜一个城市）。
CITY_NAME_TO_ID: dict[str, str] = {
    "北京": "110000",
    "bj": "110000",
    "上海": "310000",
    "sh": "310000",
    "广州": "440100",
    "gz": "440100",
    "深圳": "440300",
    "sz": "440300",
    "杭州": "330100",
    "hz": "330100",
    "南京": "320100",
    "nj": "320100",
    "苏州": "320500",
    "武汉": "420100",
    "wh": "420100",
    "成都": "510100",
    "cd": "510100",
    "西安": "610100",
    "青岛": "370200",
    "哈尔滨": "230100",
}

#: 贝壳租房列表 API（免登录可读；``robots.txt`` 明确 Disallow 为空）
API_ENDPOINT = "https://app.api.ke.com/Rentplat/v1/house/list"

#: API Referer —— 部分网关会校验来源
_API_HEADERS = {"Referer": "https://m.ke.com/"}

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def resolve_city_id(city: str) -> str | None:
    """城市名 → 贝壳 ``city_id``；认不出来返回 ``None``（不猜）。"""
    s = city.strip()
    if s in CITY_NAME_TO_ID:
        return CITY_NAME_TO_ID[s]
    return CITY_NAME_TO_ID.get(s.lower())


def build_api_url(city_id: str, *, page: int = 1, max_price: int | None = None) -> str:
    """构造 API 列表 URL。

    ⚠️ ``max_price`` **实测被服务端忽略**（``max_price=1000`` 仍返回 8093 元/月的
    房源，29/30 条越界；``min_price=60000`` 同样无效）。这里仍然带上它，
    是因为一旦哪天服务端开始支持就能白捡一份收敛；而在当前版本，
    **预算 100% 由本地 :func:`rent_agent.pipeline.filter.hard_filter` 把关**
    ——纵深防御，且不依赖任何未经复核的服务端行为。
    """
    url = f"{API_ENDPOINT}?city_id={city_id}&cur_page={page}"
    if max_price is not None and max_price > 0:
        url += f"&max_price={max_price}"
    return url


#: API 列表流会轮播（同一页重复请求会有 ~6 条变动），因此不能用「单页无新数据」
#: 当停止条件；必须连续多页都没新数据才收手。
#:
#: **只在未指定行政区时使用**（见 ``fetch_listings`` 里的注释）：
#: 全局重复不含区级语义，指定了行政区时改用
#: :data:`DISTRICT_STALE_STOP_PAGES` 判定“该区到底了没有”。
#:
#: **实测校准（杭州，30 页逐页统计）**：第 13/14/15/16 页连续 4 页 ``fresh == 0``，
#: 但第 17 页又冒出 3 条新房源、第 18~20 页各再补 4~6 条。也就是说
#: **4 连续空页是该数据源观测到的最长重复窗口**，阈值取 3 会中途收手、
#: 直接丢掉后半段的新房源（这是「只返回 1~4 条」的根因之一）。
#: 取 6 = 观测上界 4 再留 2 页安全余量。
STALE_STOP_PAGES = 6

#: 目标行政区**连续多少页没有新房源**才认定"这个区的池子翻到底了"。
#:
#: **实测校准（西湖区逐页）**：新房源落在第 1/2/3/15/16 页，
#: 第 4~14 页连续 **11 页**零新增，第 15 页才又冒出 1 套。
#: ⇒ 阈值必须 > 11 才不会把第 15/16 页那 3 套丢掉，取 **12**。
#:
#: 这个停止条件是 v2.9 的关键补充：没有它，一个只有 3 套房的冷门区会
#: 白白耗满整个墙钟预算才返回；有它，第 15 页就能收手（省 ~10 秒）。
#:
#: **v2.11：它是比墙钟预算更早触发的闸门**。实测把预算从 20s 提到 45s，
#: 抓取依然在第 13 页以 ``district_pool_exhausted`` 收手 —— 预算一次没用上。
#: 所以「加时间换更多条」是无效调参，必须同时调本阈值（现在由
#: ``Settings.district_stale_stop_pages`` / ``RENT_AGENT_DISTRICT_STALE`` /
#: ``--tier`` 控制；本常量仅作为默认值与向后兼容的兜底）。
#: 实测对照：stale=12 → 13 页 / 13.1s / 3 条；stale=25 → 30 页 / 29.8s / 5 条。
DISTRICT_STALE_STOP_PAGES = 12

#: 整轮抓取的墙钟预算（秒）。翻页本身受 QPS ≤ 1 约束（每页 sleep 1s），
#: 目标行政区房源极稀缺时会逼近页数上限；此时用时间预算兜底，避免 Web
#: 请求长时间挂起。预算内集满 ``top_k`` 会**提前停止**，所以房源充足的
#: 查询（浦东新区等）1~2 页就收手，用不满。
API_WALL_CLOCK_BUDGET_SEC = 30.0


def _is_usable(item: Listing, district: str, max_rent: int | None, room: str | None = None) -> bool:
    """这条房源**最终能出现在 Top-K 里**吗？

    v2.9 的核心修正。早期只用「行政区命中数」当提前停止的计数，
    而那个计数把两批**最终会被丢掉**的房源也算进去了：

      1. **超预算的**：API 的 ``max_price`` 服务端不生效（见 :func:`build_api_url`），
         同一页里经常混着远超用户预算的房源。用户填 2000 元时，
         「西湖区命中 10 条」里可能有 7 条是 5800 元/月的 —— 于是
         页面停在"10 条已集满"，实际只有 3 条能返回。
      2. **业务指纹重复的**：同小区同租金同面积的不同单元（实测珊瑚沙家园
         一套被投放 7 次、house_code 不同但指纹相同），Top-K 会折叠成 1 行。

    ⇒ 停止条件必须按**真正可用的套数**计，否则就是"数够了但给不满"。
    """
    if not district_matches(
        item.district if isinstance(item.district, str) else None, district
    ):
        return False
    if max_rent is not None and item.monthly_rent > max_rent:
        return False
    if room is not None and item.room_type not in (room, "unknown"):
        return False
    if item.monthly_rent < MIN_PLAUSIBLE_RENT:
        return False
    return True


def _first_number(value: object) -> int | None:
    """取字符串里第一个数字并取整（覆盖 ``"26.00-26.26"`` / ``"5600-6000"``）。"""
    m = _NUM_RE.search(str(value if value is not None else ""))
    if not m:
        return None
    try:
        return int(float(m.group()))
    except ValueError:
        return None


def _detect_room_type(title: str) -> str:
    """从 ``"整租·珊瑚沙家园 2室1厅 南"`` 抽整租/合租；识别不了返回 ``"unknown"``。

    注意链家还有 ``"独栋·云沐公馆"`` 这类公寓，**不是**整租也不是合租 →
    必须返回 ``"unknown"``，让 ``hard_filter`` 的「unknown 不强制剔除」规则
    生效；绝不能硬塞成"整租"（那会拿合租房冒充整租房）。
    """
    for tag in ("整租", "合租"):
        if tag in title:
            return tag
    return "unknown"


def _build_source_url(city: str, house_code: str) -> str:
    """拼用户可点击的详情页 URL（桌面端形态）。

    API 给的 ``m_url`` 是 ``m.ke.com/chuzu/...`` 移动端地址，这里统一成
    ``{城市站点}.zu.ke.com/zufang/{house_code}.html`` 桌面端链接。
    """
    code = resolve_city_code(city)
    return f"https://{code}.zu.ke.com/zufang/{house_code}.html"


def parse_api_page(
    payload: str, *, city: str
) -> list[Listing]:
    """解析 API 响应 JSON → ``Listing[]``。

    防御性处理：
      * 顶层不是 JSON / ``status != 0`` → 抛 :class:`HttpError`（交给重试/失败统计）；
      * ``list`` 缺失或为空 → 返回 ``[]``（合法空页，不算失败）；
      * 价格 / 面积形如 ``"5600-6000"`` / ``"26.00-26.26"`` → 取第一个数；
      * 缺 ``house_code`` 或价格解析不出 → 跳过该条（不编造数据）。
    """
    try:
        doc = json.loads(payload)
    except (ValueError, TypeError) as e:
        raise HttpError(f"invalid JSON payload: {e}") from e

    if not isinstance(doc, dict):
        raise HttpError("unexpected JSON shape (not an object)")
    if doc.get("status") != 0:
        raise HttpError(f"API status={doc.get('status')} msg={doc.get('msg') or doc.get('error')}")

    data = doc.get("data") or {}
    items = data.get("list")
    if not isinstance(items, list):
        return []

    out: list[Listing] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        house_code = str(raw.get("house_code") or "").strip()
        if not house_code:
            continue  # 没有真实房源 ID → 视为解析失败，跳过

        rent = _first_number(raw.get("rent_price_listing"))
        if rent is None or rent <= 0:
            continue  # 价格解析不出来 → 不编造

        area = _first_number(raw.get("rent_area"))
        title = str(raw.get("house_title") or "unknown").strip() or "unknown"
        district = str(raw.get("district_name") or "unknown").strip() or "unknown"
        plate = str(raw.get("bizcircle_name") or "unknown").strip() or "unknown"

        out.append(
            make_listing(
                source_url=_build_source_url(city, house_code),
                title=title,
                monthly_rent=rent,
                area_sqm=area if area is not None else "unknown",
                room_type=_detect_room_type(title),
                district=district,
                plate=plate,
                # v2.8：多平台契约。贝壳 API 与链家 HTML 同属贝壳/链家生态，
                # 所以也归到 "lianjia"。Web 表格上看到这一列就标「贝壳/链家」。
                source_platform="lianjia",
            )
        )
    return out


def _prioritize(listings: list[Listing], district: str | None, max_total: int) -> list[Listing]:
    """存储上限内**优先保留目标行政区房源**。

    与 HTML 路径同样的道理，但在这里更关键：API 一页 30 条且全市混排，
    目标行政区通常只占 ~15%。直接 ``listings[:max_total]`` 截断会把后半段
    的目标区房源整段切掉（v2.4 实测：50 条上限时西湖区只剩 4 条）。
    """
    if not district:
        return listings[:max_total]
    matched = [
        x
        for x in listings
        if district_matches(x.district if isinstance(x.district, str) else None, district)
    ]
    others = [
        x
        for x in listings
        if not district_matches(x.district if isinstance(x.district, str) else None, district)
    ]
    return (matched + others)[:max_total]


def _canonicalize_districts(listings: list[Listing]) -> list[Listing]:
    """统一行政区写法（v2.4）。

    链家 API 的 ``district_name`` **后缀时有时无且比例随机**：实测同一次响应里
    同时出现 ``"浦东新区"``(7) / ``"浦东"``(3)、``"徐汇"``(4) / ``"徐汇区"``(2)、
    ``"西湖"`` / ``"西湖区"``。这会让 UI 行政区列出现两种写法混排。

    早期实现用「组内多数票」，但那是**错的**：``徐汇`` 出现 4 次、``徐汇区`` 只有 2 次，
    多数票反而选中了不带后缀的写法，而 ``浦东`` / ``浦东新区`` 又因写法不同而没能合并。

    正确做法：**先按归一化名分组，再在组内优先选「带正式行政后缀」的写法**
    （区/县/市/旗/盟），同后缀下再比出现次数。这样：
      * ``浦东`` + ``浦东新区`` → 合并为 ``浦东新区``（后者带后缀）
      * ``徐汇`` + ``徐汇区`` → 合并为 ``徐汇区``（后者带后缀）
      * ``西湖`` + ``西湖区`` → 合并为 ``西湖区``

    **不硬编码任何城市/行政区字典**——硬编码会在新区改名时立刻过期。

    分组键用 :func:`district_group_key`（比 :func:`normalize_district` 多剥一层
    「新/老」），因为 ``normalize_district`` 只剥**一个**后缀，
    ``浦东新区`` 会被剥成 ``浦东新``，与 ``浦东`` 落在不同组而无法合并。
    """
    # 统计：分组键 → {原始写法: 次数}
    counts: dict[str, dict[str, int]] = {}
    for item in listings:
        if not isinstance(item.district, str) or item.district == "unknown":
            continue
        key = district_group_key(item.district)
        if not key:
            continue
        counts.setdefault(key, {})
        counts[key][item.district] = counts[key].get(item.district, 0) + 1

    def _rank(variant: str, key: str) -> tuple[int, int, int]:
        """排序键：带正式后缀优先，其次出现次数多者，最后取更长的写法。"""
        has_suffix = int(any(variant.endswith(s) for s in DISTRICT_SUFFIXES))
        return (has_suffix, counts[key][variant], len(variant))

    canonical: dict[str, str] = {
        key: max(variants, key=lambda v, _k=key: _rank(v, _k))
        for key, variants in counts.items()
    }

    for item in listings:
        if isinstance(item.district, str) and item.district != "unknown":
            key = district_group_key(item.district)
            if key in canonical:
                item.district = canonical[key]
    return listings


class KeApiAdapter:
    """贝壳租房列表 API 适配器（v2.4 主数据源）。"""

    def __init__(
        self,
        client: HttpClient | None = None,
        *,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.client = client or HttpClient(self.settings)

    @classmethod
    def default(cls) -> KeApiAdapter:
        return cls()

    def supports(self, city: str) -> bool:
        """该城市是否有已实测的 ``city_id``。"""
        return resolve_city_id(city) is not None

    def fetch_listings(
        self,
        *,
        city: str,
        district: str | None = None,
        max_pages: int | None = None,
        max_total: int | None = None,
        wall_clock_budget_sec: float | None = None,
        target_matches: int | None = None,
        max_rent: int | None = None,
        api_payloads: Mapping[int, str] | None = None,
        control: SearchControl | None = None,
        room: str | None = None,
    ) -> ScrapeOutcome:
        """按城市抓 API 列表，跨页按 ``house_code`` 去重。

        Args:
            district: 目标行政区。用于**提前停止**判定（集满 ``target_matches``
                条**真正可用**的目标区房源就停），**不做剔除**——剔除是 pipeline 的职责。
            target_matches: 集满这么多条**可用**目标行政区房源即提前停止。
            max_rent: 用户预算。既用于（无效的）服务端参数，也用于
                **可用套数**的判定（超预算的不算"可用"，见 :func:`_is_usable`）。
        wall_clock_budget_sec: 本次抓取的墙钟预算（硬上限，单位秒）；``None`` 时读
            Settings（默认 20s）。传 ``1e9`` 表示不限（夹具回放用）。
            max_rent: 传给服务端的预算收敛参数。
            api_payloads: 测试用 ``{page_no: json_str}`` 覆盖真实 HTTP（NFR-M6）。
        """
        city_id = resolve_city_id(city)
        if city_id is None:
            raise ScrapeError(f"未收录的城市，无法定位数据源：{city}")
        if control is not None and hasattr(self.client, "control"):
            self.client.control = control

        max_pages = max_pages or self.settings.api_max_pages
        max_total = max_total or self.settings.api_max_total_listings
        budget_sec = (
            self.settings.api_wall_clock_budget_sec
            if wall_clock_budget_sec is None
            else wall_clock_budget_sec
        )
        # v2.11：区级空页阈值改为读配置（默认仍是模块常量 12，行为不变）。
        # 实测它比墙钟预算更早触发：西湖区第 13 页就收手，预算 30s 没用完
        # —— 以前这个阈值是写死的常量，所以“调大预算换更多条”是无效调参。
        district_stale_stop = (
            self.settings.district_stale_stop_pages
            or DISTRICT_STALE_STOP_PAGES
        )

        listings: list[Listing] = []
        seen_codes: set[str] = set()
        pages_attempted = 0
        pages_succeeded = 0
        pages_failed: list[int] = []
        stale_pages = 0
        district_stale_pages = 0
        district_codes: set[str] = set()
        usable_fps: set[str] = set()
        usable = 0
        stop_reason = "max_pages"
        t0 = time.monotonic()
        last_request_started: float | None = None

        for page in range(1, max_pages + 1):
            if control is not None:
                try:
                    control.check()
                except SearchStopped as exc:
                    stop_reason = exc.reason
                    break
            try:
                if api_payloads is not None:
                    pages_attempted += 1
                    payload = api_payloads.get(page)
                    if payload is None:
                        raise HttpError(f"no fixture for page {page}")
                else:
                    # v2.9：间隔按**请求起始**计时，而不是「结束后再睡 1s」。
                    # 旧写法是 sleep(1.0) 发生在响应回来之后 → 实际相邻请求的
                    # 起始间隔 = 1.0s + 请求耗时(实测 0.2~0.4s) ≈ 1.3s，
                    # 即有效 QPS 只有 0.77，**比 §9.4 的 QPS ≤ 1 还保守**，
                    # 等于白白多花 ~25% 的墙钟预算。
                    # 现在补足到“起始间隔 ≥ min_interval”，恰好合规且更快：
                    # 19 页从 ~30s 降到 ~20s，同样预算能多翻 6~7 页。
                    if last_request_started is not None:
                        remaining = self.settings.api_min_interval_sec - (time.monotonic() - last_request_started)
                        if remaining > 0:
                            if control is not None:
                                control.wait(remaining)
                            else:
                                time.sleep(remaining)
                    last_request_started = time.monotonic()
                    pages_attempted += 1
                    payload = self.client.get(
                        build_api_url(city_id, page=page, max_price=max_rent),
                        headers=_API_HEADERS,
                    )

                if control is not None:
                    control.check()
                items = parse_api_page(payload, city=city)
                if control is not None:
                    control.check()
                pages_succeeded += 1

                fresh = 0
                district_fresh = 0
                for item in items:
                    # listing_id = sha1(source_url)[:16]，同房源跨页天然一致
                    if item.listing_id in seen_codes:
                        continue
                    seen_codes.add(item.listing_id)
                    listings.append(item)
                    fresh += 1

                    # v2.9：统计该行政区的真实房源池大小 + 真正可用的套数
                    if district and district_matches(
                        item.district if isinstance(item.district, str) else None,
                        district,
                    ):
                        district_codes.add(item.listing_id)
                        district_fresh += 1
                        if (
                            _is_usable(item, district, max_rent, room)
                            and item.fingerprint not in usable_fps
                        ):
                            usable_fps.add(item.fingerprint)
                            usable += 1

                if fresh:
                    stale_pages = 0
                else:
                    stale_pages += 1
                if district_fresh:
                    district_stale_pages = 0
                else:
                    district_stale_pages += 1

                # 提前停止：集满 **真正可用** 的目标行政区套数。
                # v2.10 修正：早前这里数的是「行政区命中数」，把超预算和
                # 业务指纹重复的也算进去 → 页面停在“够了”，实际返回却只有
                # 1~4 条（用户反复反馈“只返回 1 条”的根因之一）。
                if district and target_matches is not None and usable >= target_matches:
                    stop_reason = "target_met"
                    break
                if district and district_stale_pages >= district_stale_stop:
                    # 该区连续 12 页没有新房源 → 池子翻到底，别再空耗预算
                    stop_reason = "district_pool_exhausted"
                    break
                # 不用「单页 fresh==0」当停止条件——实测该 API 的列表流
                # 会轮播，第 7 页可能整页重复而第 8 页又冒出 6 条新房源。
                #
                # v2.10：**只在没给行政区条件时**才用全局重复阈值收手。
                # 实测到一次全局连续 6 页零新增（`stream_stale`）先于
                # `district_stale`（当时才 7）触发，把后面可能还有货的页
                # 直接砍掉了。全局重复不含区级语义，不如让更具体的
                # `district_stale`（12 页）去判“该区到底了没有”。
                if not district and stale_pages >= STALE_STOP_PAGES:
                    stop_reason = "stream_stale"
                    break
                # 墙钟预算兜底：页数上限 30 在 QPS≤1 下理论最长 ~30s，
                # 目标区房源极稀缺时不能无限翻下去把 Web 请求挂住。
                # 预算就是硬上限：传 0 表示「不给时间」，第 1 页抓完就收手；
                # 传 1e9 表示不限（夹具回放用这个）。
                if (time.monotonic() - t0) >= budget_sec:
                    stop_reason = "wall_clock_budget"
                    break
            except SearchStopped as exc:
                stop_reason = exc.reason
                break
            except Exception:  # noqa: BLE001 - 页错误继续，但下一页仍检查预算
                pages_failed.append(page)
                continue

        duration_ms = int((time.monotonic() - t0) * 1000)

        # v2.9：把“为什么停手”写进日志。之前只知道停了，不知道是被哪个规则停的，
        # 于是「只给 6 条」到底是预算不够 / 池子到底 / 还是流在重复，全靠猜。
        log_event(
            "scrape.api_stop",
            {
                "city": city,
                "district": district,
                "reason": stop_reason,
                "pages_attempted": pages_attempted,
                "usable": usable,
                "target": target_matches,
                "district_unique": len(district_codes),
                "stale_pages": stale_pages,
                "district_stale_pages": district_stale_pages,
                "budget_sec": budget_sec,
            },
        )

        if pages_succeeded == 0 and stop_reason not in ("cancelled", "time_budget"):
            raise ScrapeError("数据源本次不可用：所有页均失败")

        # 「翻到底了」的诚实信号：不是"我们不努力"，而是"这个区就这么多"。
        pool_exhausted = stop_reason != "target_met"

        return ScrapeOutcome(
            listings=_canonicalize_districts(
                _prioritize(listings, district, max_total)
            ),
            pages_attempted=pages_attempted,
            pages_succeeded=pages_succeeded,
            pages_failed=pages_failed,
            duration_ms=duration_ms,
            district_unique=len(district_codes),
            district_distinct=len(usable_fps),
            pool_exhausted=pool_exhausted,
            stop_reason={"max_pages": "page_limit", "wall_clock_budget": "time_budget",
                         "district_pool_exhausted": "stale_pages", "stream_stale": "stale_pages"}.get(stop_reason, stop_reason),
        )

    def close(self) -> None:
        self.client.close()


__all__ = [
    "API_ENDPOINT",
    "CITY_NAME_TO_ID",
    "DISTRICT_STALE_STOP_PAGES",
    "KeApiAdapter",
    "build_api_url",
    "parse_api_page",
    "resolve_city_id",
]
