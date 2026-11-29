from __future__ import annotations

import time
from collections.abc import Mapping

from rent_agent.config import Settings, load_settings
from rent_agent.logging import log_event
from rent_agent.models.constraints import UserConstraints
from rent_agent.models.listing import Listing
from rent_agent.models.result import (
    RecommendResult,
    ScrapeSummary,
    SourceFetch,
)
from rent_agent.pipeline.errors import ScrapeError
from rent_agent.pipeline.filter import district_pool, hard_filter, suggest_budget
from rent_agent.pipeline.rank import sort_and_truncate
from rent_agent.pipeline.reason import attach_reason
from rent_agent.scraper.api import KeApiAdapter
from rent_agent.scraper.lianjia import LianjiaAdapter
from rent_agent.scraper.multisource import (
    PLATFORM_META,
    MultiSourceScraper,
    normalize_platforms,
)


def _build_injected(
    constraints: UserConstraints,
    *,
    scraper: object | None,
    page_payloads: Mapping[int, str] | None,
    api_payloads: Mapping[int, str] | None,
    platforms: list[str],
) -> dict[str, SourceFetch] | None:
    """把测试夹具包成 :class:`SourceFetch`，**保证测试不打线上**（NFR-M6）。

    v2.7 之前这两个夹具直接决定走哪个适配器；现在多源了，但注入语义保持不变：
    ``api_payloads`` / ``page_payloads`` 只影响 ``lianjia`` 这一个源，其余源会从
    ``platforms`` 里被剔除——所以测试仍然确定、离线自足。
    """
    if api_payloads is None and page_payloads is None:
        return None

    if api_payloads is not None:
        adapter = scraper if isinstance(scraper, KeApiAdapter) else KeApiAdapter()
        outcome = adapter.fetch_listings(
            city=constraints.city,
            district=constraints.district,
            target_matches=constraints.top_k,
            max_rent=constraints.max_rent,
            api_payloads=dict(api_payloads),
        )
        fetch = SourceFetch(
            platform="lianjia",
            status="ok" if outcome.listings else "empty",
            detail=f"{outcome.pages_succeeded}/{outcome.pages_attempted} 页成功（夹具回放）",
            listings=list(outcome.listings),
            pages=outcome.pages_attempted,
            pages_succeeded=outcome.pages_succeeded,
            pages_failed=list(outcome.pages_failed),
            http_status=200,
            district_unique=outcome.district_unique,
            district_distinct=outcome.district_distinct,
            pool_exhausted=outcome.pool_exhausted,
        )
    else:
        adapter = (
            scraper if isinstance(scraper, LianjiaAdapter) else LianjiaAdapter()
        )
        outcome = adapter.fetch_listings(
            city=constraints.city,
            district=constraints.district,
            target_matches=constraints.top_k,
            page_payloads=dict(page_payloads or {}),
        )
        fetch = SourceFetch(
            platform="lianjia",
            status="ok" if outcome.listings else "empty",
            detail=f"{outcome.pages_succeeded}/{outcome.pages_attempted} 页成功（HTML 夹具回放）",
            listings=list(outcome.listings),
            pages=outcome.pages_attempted,
            pages_succeeded=outcome.pages_succeeded,
            pages_failed=list(outcome.pages_failed),
            http_status=200,
            district_unique=outcome.district_unique,
            district_distinct=outcome.district_distinct,
            pool_exhausted=outcome.pool_exhausted,
        )

    # 只保留被注入的平台，保证"注入即完全离线"
    return {p: fetch for p in platforms if p == "lianjia"}


def recommend(
    constraints: UserConstraints,
    *,
    scraper: LianjiaAdapter | KeApiAdapter | None = None,
    page_payloads: dict[int, str] | None = None,
    api_payloads: dict[int, str] | None = None,
    settings: Settings | None = None,
    platforms: list[str] | None = None,
    source_fetches: dict[str, SourceFetch] | None = None,
) -> RecommendResult:
    """唯一编排入口（系统框架 §5.5 / §6.3）。

    CLI 与 Web UI 都调用此函数；行为确定性（NFR-M2）。

    Args:
        constraints: 用户输入约束。
        scraper: 自定义适配器（依赖注入 / 测试）。
        page_payloads: 测试用，``{page_no: html}`` 覆盖真实 HTTP（HTML 夹具）。
        api_payloads: 测试用，``{page_no: json}`` 覆盖真实 HTTP（API 夹具）。
        settings: 覆盖配置（测试用）。
        platforms: 本次启用的平台列表；``None`` 时读 ``RENT_AGENT_SOURCES``。
        source_fetches: 测试用，直接注入每个平台的抓取结果（不打线上）。
    """
    cfg = settings or load_settings()
    t0 = time.monotonic()
    active = list(platforms) if platforms is not None else normalize_platforms(cfg.sources)
    for key in active:
        label, _robots, default_on = PLATFORM_META.get(key, (key, "", False))
        if not default_on:
            log_event("scrape.source_optin", {"platform": key, "label": label})

    log_event(
        "recommend.start",
        {
            "city": constraints.city,
            "district": constraints.district,
            "max_rent": constraints.max_rent,
            "deposit": constraints.deposit,
            "room": constraints.room,
            "top_k": constraints.top_k,
            "platforms": list(active),
        },
    )

    # Step 2~4: 多源抓取 + 解析（每个源独立成败，互不影响）
    injected = source_fetches
    if injected is None:
        injected = _build_injected(
            constraints,
            scraper=scraper,
            page_payloads=page_payloads,
            api_payloads=api_payloads,
            platforms=active,
        )
    effective = [p for p in active if injected is None or p in injected]

    source_scraper = MultiSourceScraper(cfg)
    try:
        raw_listings, source_statuses, outcome = source_scraper.run(
            city=constraints.city,
            district=constraints.district,
            platforms=effective,
            max_rent=constraints.max_rent,
            top_k=constraints.top_k,
            injected=injected,
            room=constraints.room,
        )
    finally:
        source_scraper.close()

    # Step 5: 硬过滤
    survived: list[Listing] = hard_filter(raw_listings, constraints)

    # Step 6: 排序 + 截断。fingerprint 去重天然跨平台生效：同一套房源被两个
    # 平台重复收录时只留一条，Top-10 不会被同一套房刷屏。
    top: list[Listing] = sort_and_truncate(survived, k=constraints.top_k)

    # Step 6: 附理由
    recommendations = attach_reason(top, constraints)

    duration_ms = int((time.monotonic() - t0) * 1000)
    # v2.6：先算出"该区不受预算约束的房源池"，用于生成预算放宽建议。
    district_pool_listings = district_pool(raw_listings, constraints.district)
    # v2.9：该区在数据源里的真实房源池大小 + 是否已翻到底。
    # 「给不满 Top-K」时必须区分是"我们没抓到"还是"这个区本来就这么多"，
    # 所以这里把抓取层的真实统计直接透出，不做美化。
    district_unique = sum(s.district_unique for s in source_statuses)
    # 只统计**真正跟踪了“池子是否翻到底”这个概念**的源（即报了 district_unique 的）。
    # 58/我爱我家 等适配器不翻页、不做区级去重，对这个概念没有意义，
    # 让它们的默认 False 参与 all() 会把贝壳的真实信号冲掉。
    tracked = [
        s for s in source_statuses if s.status == "ok" and s.district_unique > 0
    ]
    pool_exhausted = bool(tracked) and all(s.pool_exhausted for s in tracked)
    scrape = ScrapeSummary(
        sources=list(source_statuses),
        pages_attempted=outcome.pages_attempted,
        pages_succeeded=outcome.pages_succeeded,
        pages_failed=list(outcome.pages_failed),
        raw_listings=len(raw_listings),
        after_filter=len(survived),
        top_k_returned=len(recommendations),
        duration_ms=duration_ms,
        budget_hint=suggest_budget(district_pool_listings, constraints),
        district_unique=district_unique,
        pool_exhausted=pool_exhausted,
    )

    blocked = [s.platform for s in source_statuses if s.status == "blocked"]
    log_event(
        "recommend.end",
        {
            "raw": len(raw_listings),
            "after_filter": len(survived),
            "top_k_returned": len(recommendations),
            "duration_ms": duration_ms,
            "pages_failed": list(outcome.pages_failed),
            "blocked_sources": blocked,
        },
    )

    return RecommendResult(recommendations=recommendations, scrape=scrape)


__all__ = ["recommend", "ScrapeError"]
