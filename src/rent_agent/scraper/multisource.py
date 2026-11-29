"""多数据源编排（v2.7 起；v2.8 强化多平台逻辑）。

设计原则
--------
**一个源挂掉不影响其它源，而且挂掉的原因必须原样透出。**

刻意不做"失败重试补偿"或"静默降级"：每个源 :meth:`run` 拿回
:class:`SourceFetch`（含 status + detail），原样转成对外的
:class:`SourceStatus`。最终由 pipeline 汇总成 ``ScrapeSummary.sources``，
CLI/Web 直接渲染成「数据源状态」卡片。

v2.8 多平台逻辑硬化
------------------
之前有 4 个具体的硬骨头没到位：

  1. 每个 adapter 自建 ``HttpClient()`` —— 5 源 5 个 SSL 握手；
     **现在 orchestrator 统一建一个，传给所有 adapter 共享**。
  2. 加新平台得改 ``_fetch_one`` 里的 if/elif；
     **现在 ``PLATFORM_REGISTRY`` 注册即可，orchestrator 完全不感知**。
  3. ``Listing.source_platform`` 有默认值 ``"lianjia"``，adapter 忘了传就被
     偷渡成单平台；
     **现在强制 keyword-only 必填，非法键直接 ``ValueError``**。
  4. 各源独立 sleep 节流，跨源没统一 QPS 控制；
     **现在 orchestrator 维护 :attr:`_inter_source_min_interval`，跨源最小间隔**。

实测可用性（2026-10-22，杭州西湖区）
------------------------------------
============  ========  ================================================
平台          状态       原因
============  ========  ================================================
贝壳/链家     ``ok``    列表 API 免登录可用，结构化 JSON，池子大
58 同城       ``ok``     第 1 次 200/838KB；同 IP 之后恒被拦
              /``blocked``
安居客        ``blocked``  首页即 antibot 跳转页（与 58 同体系）
我爱我家      ``blocked``  302→403；补头后 1608B 鼠标轨迹验证
============  ========  ================================================

即：**真正稳定产出房源的仍然只有贝壳一个**，多源的价值在于
① 给用户透明的真实状态；② 58 命中时能补几条真正的西湖区房源；
③ 加新数据源只需 1 行注册，逻辑层零修改。
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import replace

from rent_agent.config import Settings, load_settings
from rent_agent.logging import log_event
from rent_agent.models.execution import SearchControl, SearchDeadlineExceeded, SearchStopped
from rent_agent.models.listing import Listing
from rent_agent.models.result import (
    ScrapeOutcome,
    SourceFetch,
    SourceStatus,
)
from rent_agent.pipeline.errors import ScrapeError
from rent_agent.region import district_matches
from rent_agent.scraper.base import HttpClient
from rent_agent.scraper.registry import build_adapter
from rent_agent.scraper.scheduling import SchedulingPolicy, source_deadline

#: 平台键 → (中文名, robots 说明, 是否默认启用)
PLATFORM_META: dict[str, tuple[str, str, bool]] = {
    "lianjia": (
        "贝壳/链家",
        "app.api.ke.com/robots.txt 的 Disallow 为空（允许）；列表 API 免登录可读",
        True,
    ),
    "58": (
        "58同城",
        "robots.txt 仅禁止带查询串路径（Disallow: /*?*）；本适配器只请求无 query 的 /zufang/",
        True,
    ),
    "5i5j": (
        "我爱我家",
        "robots.txt 允许 /zufang/",
        True,
    ),
    "anjuke": (
        "安居客",
        "robots.txt 对 User-agent:* 为 Allow:/，但显式对 GPTBot/ClaudeBot/Ninja 等 AI Agent "
        "为 Disallow:/ → 默认关闭，需显式 opt-in",
        False,
    ),
}

#: 已知平台别名 → 规范键
_PLATFORM_ALIASES = {
    "ke": "lianjia",
    "beike": "lianjia",
    "链家": "lianjia",
    "贝壳": "lianjia",
    "58同城": "58",
    "w58": "58",
    "我爱我家": "5i5j",
    "5i5j": "5i5j",
    "anjuke": "anjuke",
    "安居客": "anjuke",
}

DEFAULT_PLATFORMS: tuple[str, ...] = ("lianjia", "58", "5i5j")

#: v2.8：跨源最小间隔（秒）。每个源抓完之后挂起这么多才进下一个。
#: 系统框架 §9.4 约定 QPS ≤ 1，但**多个源之间也是同一个礼貌性边界** —
#: 不然 N 源同时撞同一反爬网关联邦会被一锅端。这是从 v2.7 的"各源独立 sleep"
#: 收敛到"orchestrator 唯一管控"。
INTER_SOURCE_INTERVAL_SEC: float = 0.5


def normalize_platforms(raw: str | None) -> list[str]:
    """把 ``"lianjia,58,安居客"`` 归一成 ``["lianjia", "58", "anjuke"]``。

    未知平台**丢弃**（不报错、不静默当空）—— 启动日志会明确告知。

    >>> normalize_platforms("lianjia, 58,链家,瞎写的")
    ['lianjia', '58']
    """
    if raw is None:
        return list(DEFAULT_PLATFORMS)
    out: list[str] = []
    for token in raw.replace("，", ",").split(","):
        key = token.strip()
        if not key:
            continue
        key = _PLATFORM_ALIASES.get(key.lower(), _PLATFORM_ALIASES.get(key, key.lower()))
        if key in PLATFORM_META and key not in out:
            out.append(key)
    return out or list(DEFAULT_PLATFORMS)


def _lianjia_fetch(
    *,
    city: str,
    district: str | None,
    max_rent: int | None,
    top_k: int | None,
    client: HttpClient,
    settings: Settings,
    control: SearchControl | None = None,
    room: str | None = None,
) -> SourceFetch:
    """``lianjia`` 平台专用抓取：内部 API / HTML 自动切换。

    ``RENT_AGENT_SOURCE`` 语义在 v2.8 保持：

      * ``api``（默认）：贝壳租房列表 API —— 结构化 JSON、池子大；
      * ``html``：链家列表页 HTML；
      * ``auto``：先 API，抛错再回退 HTML。

    v2.6 之前这段逻辑写在 pipeline 里，多源化后收拢到适配器内部
    —— pipeline 只关心「贝壳这一路拿到了什么」。
    """
    if settings.data_source == "html":
        html = build_adapter("lianjia", client=client, settings=settings)
        try:
            outcome = html.fetch_listings(
                city=city, district=district, target_matches=top_k, control=control,
                max_rent=max_rent, room=room,
            )
        except ScrapeError as e:
            return SourceFetch(
                platform="lianjia", status="failed", detail=f"链家列表页不可用：{e}"
            )
        return SourceFetch(
            platform="lianjia",
            status="ok" if outcome.listings else "empty",
            detail=f"{outcome.pages_succeeded}/{outcome.pages_attempted} 页成功（HTML 路径）",
            listings=list(outcome.listings),
            pages=outcome.pages_attempted,
            pages_succeeded=outcome.pages_succeeded,
            pages_failed=list(outcome.pages_failed),
            http_status=200,
            district_unique=outcome.district_unique,
            district_distinct=outcome.district_distinct,
            pool_exhausted=outcome.pool_exhausted,
            stop_reason=outcome.stop_reason,
        )

    api = build_adapter("lianjia", client=client, settings=settings)
    if not api.supports(city):
        if settings.data_source == "api":
            return SourceFetch(
                platform="lianjia",
                status="unsupported",
                detail=f"贝壳未收录该城市 city_id：{city}",
            )
        # auto：继续走 HTML 回退
    else:
        try:
            outcome = api.fetch_listings(
                city=city,
                district=district,
                target_matches=top_k,
                max_rent=max_rent,
                control=control,
                room=room,
            )
        except ScrapeError as e:
            log_event("scrape.api_failed", {"city": city, "error": str(e)}, level=20)
            if settings.data_source == "api":
                return SourceFetch(
                    platform="lianjia", status="failed",
                    detail=f"贝壳 API 不可用：{e}",
                )
            # auto：异常被吃，下方走 HTML 回退
        else:
            if not outcome.listings:
                return SourceFetch(
                    platform="lianjia",
                    status="empty",
                    detail=f"{outcome.pages_succeeded} 页均无房源",
                    pages=outcome.pages_attempted,
                    pages_succeeded=outcome.pages_succeeded,
                    pages_failed=list(outcome.pages_failed),
                    stop_reason=outcome.stop_reason,
                )
            return SourceFetch(
                platform="lianjia",
                status="ok",
                detail=f"{outcome.pages_succeeded}/{outcome.pages_attempted} 页成功",
                listings=list(outcome.listings),
                pages=outcome.pages_attempted,
                pages_succeeded=outcome.pages_succeeded,
                pages_failed=list(outcome.pages_failed),
                http_status=200,
                district_unique=outcome.district_unique,
                district_distinct=outcome.district_distinct,
                pool_exhausted=outcome.pool_exhausted,
                stop_reason=outcome.stop_reason,
            )

    # 走到这里说明走的是 auto 回退 HTML
    html = build_adapter("lianjia", client=client, settings=replace(settings, data_source="html"))
    try:
        outcome = html.fetch_listings(
            city=city, district=district, target_matches=top_k, control=control,
            max_rent=max_rent, room=room,
        )
    except ScrapeError as e:
        return SourceFetch(
            platform="lianjia", status="failed", detail=f"链家列表页不可用：{e}"
        )
    return SourceFetch(
        platform="lianjia",
        status="ok" if outcome.listings else "empty",
        detail=f"{outcome.pages_succeeded}/{outcome.pages_attempted} 页成功（HTML 路径）",
        listings=list(outcome.listings),
        pages=outcome.pages_attempted,
        pages_succeeded=outcome.pages_succeeded,
        pages_failed=list(outcome.pages_failed),
        http_status=200,
        stop_reason=outcome.stop_reason,
    )


class MultiSourceScraper:
    """按平台列表依次抓取，汇总房源 + 逐源状态。

    串行执行而不是并发 —— 系统框架 §9.4 约定 QPS ≤ 1，并发会放大被反爬的概率
    （58 实测就是「第二次请求必被拦」）。补充源每个最多 1 次请求，
    总增量约 2~3 秒。

    v2.8 起：

      * **共享 :class:`HttpClient`** —— 一次客户端跨全部数据源；
      * **统一跨源节流** —— 见 :data:`INTER_SOURCE_INTERVAL_SEC`；
      * **平台派发表** —— 见 :data:`rent_agent.scraper.registry.PLATFORM_REGISTRY`，
        加新平台不再改这个文件。
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: HttpClient | None = None,
        control: SearchControl | None = None,
        scheduling_policy: SchedulingPolicy | None = None,
    ) -> None:
        """构造一个多源抓取器。

        Args:
            settings: 配置覆盖（测试用）。
            client: 共享 :class:`HttpClient`（测试或外层注入用）——
                不传则内部建一个并在 ``close()`` 时释放。
        """
        self.settings = settings or load_settings()
        self._owns_client = client is None
        self.scheduling_policy = scheduling_policy or SchedulingPolicy()
        if self.scheduling_policy.strategy == 'budgeted_serial' and (control is None or control.deadline is None):
            deadline = time.monotonic() + self.settings.api_wall_clock_budget_sec
            control = control.child(deadline) if control is not None else SearchControl(deadline=deadline)
        self.control = control
        self._client = client or HttpClient(self.settings, control=self.control)

    # ---- 主入口 ----

    def run(
        self,
        *,
        city: str,
        district: str | None,
        platforms: list[str],
        max_rent: int | None = None,
        top_k: int | None = None,
        injected: Mapping[str, SourceFetch] | None = None,
        allow_empty: bool = False,
        room: str | None = None,
    ) -> tuple[list[Listing], list[SourceStatus], ScrapeOutcome]:
        """依次跑各平台（每个内部独立成败，互不影响）。v2.8 起共享 HttpClient。

        Returns:
            ``(合并后的房源, 逐源状态, 聚合的 ScrapeOutcome)``。
            聚合 Outcome 的页数等统计是**所有源之和**，与 v2.6 口径一致，
            这样已有测试与 CLI 输出不受影响。

        Raises:
            ScrapeError: **所有**平台都没拿到任何可用数据时上抛
                （与 v2.6「全失败即报错」的行为一致）。
        """
        listings: list[Listing] = []
        statuses: list[SourceStatus] = []
        pages_attempted = pages_succeeded = 0
        pages_failed: list[int] = []
        page_offset = 0
        last_source_end: float | None = None
        stop_reason = "page_limit"
        source_budget_exhausted = False

        for idx, platform in enumerate(platforms):
            if self.control is not None:
                try:
                    self.control.check()
                except SearchStopped as exc:
                    stop_reason = exc.reason
                    break
            label, robots, _default_on = PLATFORM_META.get(
                platform, (platform, "", False)
            )
            # 跨源节流：第二个及之后的源跑之前等够 ``INTER_SOURCE_INTERVAL_SEC``
            if last_source_end is not None:
                gap = INTER_SOURCE_INTERVAL_SEC - (time.monotonic() - last_source_end)
                if gap > 0:
                    if self.control is not None:
                        try:
                            self.control.wait(gap)
                        except SearchStopped as exc:
                            stop_reason = exc.reason
                            break
                    else:
                        time.sleep(gap)

            t0 = time.monotonic()
            parent_control = self.control
            source_control = parent_control
            if parent_control is not None and parent_control.deadline is not None:
                source_control = parent_control.child(source_deadline(
                    now=t0, parent_deadline=parent_control.deadline,
                    remaining_sources=len(platforms) - idx, policy=self.scheduling_policy))
            try:
                self.control = source_control
                scope = self._client.use_control(source_control) if hasattr(self._client, 'use_control') else nullcontext()
                with scope:
                    fetch = self._fetch_one(
                        platform, city=city, district=district, max_rent=max_rent,
                        top_k=top_k, injected=injected, room=room)
                if source_control is not None:
                    try:
                        source_control.check()
                    except SearchDeadlineExceeded:
                        if fetch.stop_reason != "time_budget":
                            raise
            except SearchStopped as exc:
                fetch = SourceFetch(platform=platform, status='failed', stop_reason=exc.reason,
                                    detail='采集已取消' if exc.reason == 'cancelled' else '来源时间预算已用尽')
            except Exception as e:  # noqa: BLE001 — 单源失败不得拖垮整体
                log_event(
                    "scrape.source_error",
                    {"platform": platform, "error": str(e)},
                    level=20,
                )
                fetch = SourceFetch(
                    platform=platform, status="failed", detail=f"未预期异常：{e}"
                )
            finally:
                self.control = parent_control
            if fetch.stop_reason == 'cancelled':
                fetch = fetch.model_copy(update={'listings': []})
            if fetch.stop_reason == 'time_budget':
                is_global = parent_control is not None and parent_control.deadline is not None and time.monotonic() >= parent_control.deadline
                fetch = fetch.model_copy(update={
                    'status': 'ok' if fetch.listings else 'failed',
                    'detail': ('全局采集预算已用尽；' if is_global else '本来源子预算已用尽；') + fetch.detail})
                source_budget_exhausted = True
            duration_ms = int((time.monotonic() - t0) * 1000)
            last_source_end = time.monotonic()

            matched = (
                sum(
                    1
                    for x in fetch.listings
                    if district_matches(
                        x.district if isinstance(x.district, str) else None,
                        district or "",
                    )
                )
                if district
                else len(fetch.listings)
            )

            statuses.append(
                SourceStatus(
                    platform=platform,
                    label=label,
                    status=fetch.status,
                    detail=fetch.detail,
                    http_status=fetch.http_status,
                    listings=len(fetch.listings),
                    matched=matched,
                    pages=fetch.pages,
                    duration_ms=duration_ms,
                    robots=robots,
                    district_unique=fetch.district_unique,
                    pool_exhausted=fetch.pool_exhausted,
                    stop_reason=fetch.stop_reason,
                )
            )
            log_event(
                "scrape.source_status",
                {
                    "platform": platform,
                    "status": fetch.status,
                    "listings": len(fetch.listings),
                    "matched": matched,
                    "duration_ms": duration_ms,
                    "detail": fetch.detail,
                    "is_first": idx == 0,
                },
            )

            listings.extend(fetch.listings)
            pages_attempted += fetch.pages
            pages_succeeded += fetch.pages_succeeded
            # 页号要按**源已消费的页数**偏移，而不是按失败次数——
            # 否则两个源都报「第 2 页失败」会被拆成 1、2 两个假页号。
            if fetch.pages_failed:
                pages_failed.extend(page_offset + p for p in fetch.pages_failed)
            elif fetch.pages and fetch.status != "ok":
                # 源级失败但没给页级明细 → 记一个占位失败页，保留 BZ-M3 可观测性
                pages_failed.append(page_offset + 1)
            page_offset += fetch.pages
            if fetch.stop_reason in ("cancelled", "time_budget"):
                if fetch.stop_reason == 'cancelled':
                    stop_reason = 'cancelled'
                    break
                try:
                    if parent_control is not None:
                        parent_control.check()
                except SearchStopped as exc:
                    stop_reason = exc.reason
                    break

        for platform in platforms[len(statuses):]:
            label, robots, _ = PLATFORM_META.get(platform, (platform, '', False))
            statuses.append(SourceStatus(platform=platform, label=label, status='skipped',
                detail='采集已取消，未启动' if stop_reason == 'cancelled' else '全局时间预算已用尽，未启动',
                robots=robots, stop_reason=stop_reason))

        if stop_reason not in ("cancelled", "time_budget"):
            if source_budget_exhausted:
                stop_reason = 'source_budget'
            elif not listings and any(s.status in ("blocked", "failed", "unsupported") for s in statuses):
                stop_reason = "source_failed"
            elif statuses and all(s.stop_reason == "target_met" for s in statuses):
                stop_reason = "target_met"

        outcome = ScrapeOutcome(
            listings=listings,
            pages_attempted=pages_attempted,
            pages_succeeded=pages_succeeded,
            pages_failed=pages_failed,
            duration_ms=sum(s.duration_ms for s in statuses),
            stop_reason=stop_reason,
        )

        if not listings and not allow_empty:
            reasons = [f"{s.label}：{s.detail}" for s in statuses if s.detail]
            blocked = [s for s in statuses if s.status == "blocked"]
            if blocked and len(blocked) == len(statuses):
                raise ScrapeError(
                    "全部数据源均被平台拦截（" + "；".join(reasons) + "）"
                )
            unsupported = [s for s in statuses if s.status == "unsupported"]
            if unsupported and len(unsupported) == len(statuses):
                # 保持 v2.6 的「未收录」措辞：城市不认识就直说，绝不静默换城市
                raise ScrapeError(
                    "未收录的城市，无任何数据源可用：" + "；".join(reasons)
                )
            raise ScrapeError("全部数据源本次均未返回可用房源：" + "；".join(reasons))

        return listings, statuses, outcome

    # ---- 各平台统一入口（v2.8：不再有 if/elif 链） ----

    def _fetch_one(
        self,
        platform: str,
        *,
        city: str,
        district: str | None,
        max_rent: int | None,
        top_k: int | None,
        injected: Mapping[str, SourceFetch] | None,
        room: str | None = None,
    ) -> SourceFetch:
        """按平台键派发。``lianjia`` 走专用分支，其它平台走注册中心。

        加新平台 = 在 :data:`PLATFORM_REGISTRY` 注册一行；这里不用改。
        """
        if injected is not None and platform in injected:
            return injected[platform]
        if injected is not None:
            return SourceFetch(platform=platform, status="unsupported", detail="未注入该源；离线执行")

        if platform == "lianjia":
            return _lianjia_fetch(
                city=city,
                district=district,
                max_rent=max_rent,
                top_k=top_k,
                client=self._client,
                settings=self.settings,
                control=self.control,
                room=room,
            )

        # 注册中心派发（KeyError 自然透出 —— 这是契约）
        try:
            adapter = build_adapter(
                platform, client=self._client, settings=self.settings
            )
        except KeyError:
            return SourceFetch(
                platform=platform,
                status="unsupported",
                detail=f"未知平台（未在 PLATFORM_REGISTRY 注册）：{platform}",
            )
        try:
            return adapter.fetch(city=city)
        finally:
            # 如果 adapter 内部用了自有 client，由它自己关；
            # 我们共享的 self._client 不在这里关。
            client_attr = getattr(adapter, "client", None)
            if client_attr is not self._client and hasattr(client_attr, "close"):
                client_attr.close()

    def close(self) -> None:
        """释放 orchestrator 自有的 :class:`HttpClient`（共享的那个）。"""
        if self._owns_client:
            self._client.close()


__all__ = [
    "DEFAULT_PLATFORMS",
    "INTER_SOURCE_INTERVAL_SEC",
    "PLATFORM_META",
    "MultiSourceScraper",
    "normalize_platforms",
]
