from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .listing import Listing


class Recommendation(BaseModel):
    """推荐列表项（系统框架 §5.3 / 产品说明 §6.3.1）。

    v2.3：``rank`` 上限 3 → 10；新增 ``district`` 字段，
    让调用方（CLI 表格 / Web 表格）能直接核对"这确实是西湖区的房源"。
    """

    rank: int = Field(..., ge=1, le=10)
    listing_id: str
    title: str
    monthly_rent: int
    area_room: str  # "<area>㎡ · <room_type>"
    district: str = "unknown"
    #: v2.7 新增：这条推荐**来自哪个平台**（CLI/Web 表格要标出来源）。
    #: 默认 ``"lianjia"`` 保持与 v2.6 完全一致的输出。
    source_platform: str = "lianjia"
    source_url: str
    reason: str  # "月租 {rent} 元，< 预算 {budget} 元"

    model_config = {"extra": "forbid"}


class ScrapeSummary(BaseModel):
    """抓取元信息（系统框架 §5.3 / 产品说明 §6.3.2）。

    v2.0 的 7 个字段保持不变（``pages_*`` / ``raw_listings`` /
    ``after_filter`` / ``top_k_returned`` / ``duration_ms``）。

    v2.6 **新增可选字段** ``budget_hint``（默认 ``None``，向后兼容）：
    当「结果条数 < top_k」时，给出**可执行**的放宽建议
    （"把预算放到 X 元能看到 N 套"），而不是只报一个让人泄气的计数。
    字段结构见 :func:`rent_agent.pipeline.filter.suggest_budget`。

    v2.7 **新增可选字段** ``sources``（默认 ``[]``，向后兼容）：
    **逐个数据源的抓取结果与拦截原因**。用户要求"反馈平台拦截了什么"，
    这里就是把抓取层的真实状态原样透出来，而不是只报一个总数。

    v2.9 **新增可选字段** ``district_unique`` / ``pool_exhausted``：
    **该行政区在本数据源里的真实房源池有多大**。
    用户反复反馈"只返回 1 条"——实测根因是这个 API 的列表池极小且大量轮播
    （杭州全市 20 页 600 次曝光只有 97 套唯一房源，西湖区 11 套）。
    有了这两个字段，"给不满 Top-K"就能说清是**我们没抓到**还是**这个区
    本来就这么多**，而不是让用户对着一个计数干瞪眼。
    """
    sources: list[SourceStatus] = Field(default_factory=list)

    pages_attempted: int
    pages_succeeded: int
    pages_failed: list[int]
    raw_listings: int
    after_filter: int
    top_k_returned: int
    duration_ms: int
    budget_hint: dict[str, int] | None = None
    #: v2.9：本次抓取中该行政区的**唯一房源数**（跨页跨源去重后）。
    #: 0 表示本次没带行政区条件，或该数据源不支持统计。
    district_unique: int = 0
    #: v2.9：是否**翻到本轮上限仍未集满** Top-K。
    #: ``True`` 时 UI 应明示"该区房源池已翻到底"，而不是让用户以为还能再搜。
    pool_exhausted: bool = False

    model_config = {"extra": "forbid"}


class RecommendResult(BaseModel):
    """完整推荐结果（系统框架 §5.3）。"""

    recommendations: list[Recommendation]
    scrape: ScrapeSummary

    model_config = {"extra": "forbid"}


class ScrapeOutcome(BaseModel):
    """Scraper 层返回结构（系统框架 §5.6）。

    含 listings + 抓取统计；不含 after_filter / top_k_returned（由 pipeline 后续步骤填充）。
    """

    listings: list[Listing]
    pages_attempted: int
    pages_succeeded: int
    pages_failed: list[int]
    duration_ms: int
    #: v2.9：该行政区的唯一房源数（本数据源口径，跨页去重后）。
    district_unique: int = 0
    #: v2.9：该行政区按业务指纹去重后的**可区分套数**（用户实际能看到的行数上限）。
    district_distinct: int = 0
    #: v2.9：翻到本轮上限（页数/墙钟/连续无新）仍未集满目标套数。
    pool_exhausted: bool = False
    stop_reason: str = "page_limit"

    model_config = {"extra": "forbid"}


class SourceFetch(BaseModel):
    """单个数据源一次抓取的结果（Scraper 层内部结构，不直接对外序列化）。

    v2.7 多源框架的最小单元：每个适配器都只负责"如实报告自己这次拿到了什么 /
    为什么拿不到"，**不做重试补偿、不做静默降级**。
    """

    platform: str
    status: Literal["ok", "blocked", "empty", "failed", "unsupported"]
    detail: str = ""
    listings: list[Listing] = Field(default_factory=list)
    pages: int = 0
    #: v2.7：页级成败统计。**多源聚合时必须逐源保留**，否则"第1、3页失败"
    #: 这种细节会被源级状态（只有 ok/blocked）抹掉（BZ-M3 会退化）。
    pages_succeeded: int = 0
    pages_failed: list[int] = Field(default_factory=list)
    http_status: int | None = None
    #: v2.9：该行政区在本源的唯一房源数 / 可区分套数 / 是否已翻到底。
    district_unique: int = 0
    district_distinct: int = 0
    pool_exhausted: bool = False
    stop_reason: str = "page_limit"

    model_config = {"extra": "forbid"}


class SourceStatus(BaseModel):
    """**对外**的逐源状态（进 ``ScrapeSummary.sources``，CLI/Web 直接展示）。

    字段设计围绕用户的两个真实诉求：
      * "反馈一下你爬取的结果" → ``listings`` / ``matched`` / ``pages`` / ``duration_ms``
      * "平台拦截什么" → ``status="blocked"`` + ``detail``（具体到哪种拦截）
    """

    platform: str
    label: str
    status: Literal["ok", "blocked", "empty", "failed", "unsupported", "skipped"]
    detail: str = ""
    http_status: int | None = None
    listings: int = 0
    matched: int = 0
    pages: int = 0
    duration_ms: int = 0
    robots: str = ""
    #: v2.9：该行政区在本源的唯一房源数 —— "给不满"时用来区分
    #: 「这个区本来就只有这么多」还是「我们没抓到」。
    district_unique: int = 0
    #: v2.9：本源是否已翻到本轮上限仍未集满 Top-K。
    pool_exhausted: bool = False
    stop_reason: str = "page_limit"

    model_config = {"extra": "forbid"}


SourceFetch.model_rebuild()
