from __future__ import annotations

import os
from dataclasses import dataclass, replace

#: v2.11 —— 档位 → (墙钟预算秒, 区级空页阈值)。
#:
#: **实测（杭州·西湖区，真打线上）发现只调预算没用**：把预算从 20s 提到 45s，
#: 抓取依然在第 13 页以 ``district_pool_exhausted`` 收手，根本没跑到预算 ——
#: 因为区级空页阈值 12 先触发。所以档位必须**同时管两个闸门**，否则就成了
#: “切了档位但条数不变”的空开关（这正是本轮修掉的坑）。
#:
#: 实测对照（同一进程、真打线上）：
#:   * stale=12 / 预算 30s → 13 页 / 13.1s / **3 条**（撞空页阈值）
#:   * stale=25 / 预算 30s → 30 页 / 29.8s / **5 条**（撞页数上限 + 预算）
#:   * stale=25 再加时间没用：30 页是该 API 的真实页数上限（~39s），
#:     而西湖区真实房源共 9~11 套，跨页去重后剩 5 条左右。
BUDGET_TIERS: dict[str, tuple[float, int]] = {
    "fast": (8.0, 6),
    "normal": (20.0, 12),
    "full": (30.0, 12),
    "max": (45.0, 25),
}

#: 默认档位。``full`` = 30s，与 v2.9 起的默认预算完全一致（行为不变）。
DEFAULT_TIER = "full"


@dataclass(frozen=True)
class Settings:
    """MVP 阶段只读环境变量（系统框架 §7.1）；其它全部使用默认值。"""

    # HTTP
    user_agent: str = "Mozilla/5.0 (compatible; RentAgent/0.1; +https://example.com)"
    request_timeout_sec: float = 10.0
    retry_max: int = 2
    retry_backoff_sec: float = 1.0
    #: v2.7：跟随重定向的最大跳数。链家/我爱我家都是「302 → 登录/403」，
    #: 不跟随就会把 138 字节的 "302 Found" 当成页面（v2.6 的真实 Bug）。
    max_redirects: int = 5

    # Scraper
    #: 默认只翻 3 页（系统框架 §9.4 QPS ≤ 1 的礼貌性上限）。
    #: 想让某个行政区凑满 Top-10 可调大：``RENT_AGENT_MAX_PAGES=8``。
    #: 实测杭州全市流里目标行政区约 2 条/页。
    max_pages: int = 3
    max_total_listings: int = 50
    respect_robots_txt: bool = True

    # ---- API 数据源（v2.4） ----
    #: 数据源选择：``api``（贝壳列表 API，主）/ ``html``（列表页 HTML）/ ``auto``（API 优先，失败回退 HTML）
    data_source: str = "api"
    #: API 模式最多翻几页。
    #:
    #: 实测（杭州，30 页逐页统计）：该列表 API 最多返回 30 页，30 页去重后共
    #: 110 套唯一房源，其中西湖区 11 套。**西湖区第 5 页就已集满 10 套**，
    #: 继续翻到 30 页只能再补 1 套 —— 所以真正的约束不是页数而是别中途收手。
    #: 这里给到 API 的真实上限 30，由 ``STALE_STOP_PAGES`` / 时间预算 /
    #: 「集满 top_k」三条规则去决定实际翻几页。
    api_max_pages: int = 30
    #: API 模式的原始房源存储上限。
    #:
    #: **不能沿用 HTML 路径的 50**：API 每页 30 条，6 页就是 180 条，截到 50 会
    #: 把大量目标行政区房源整段切掉（实测西湖区因此只剩 4 条）。这里放大到 300
    #: （内存开销可忽略：一条 Listing 约 0.3KB）。
    api_max_total_listings: int = 300
    # 翻页预算（秒）。请求间隔由 ``api_min_interval_sec`` 控制，这里只兜底
    # 「目标区极稀缺 + 页数上限很高」时 Web 请求挂太久的情况。
    #
    # v2.9：20 → 30。**实测这是能否给满 Top-10 的唯一决定因素**：
    # QPS ≤ 1 下每页约 1.3s，于是
    #   * 预算 20s → 约 15 页 → 杭州·西湖区 4~9 条（给不满 Top-10）
    #   * 预算 25s → 约 16 页 → 9 条
    #   * 预算 30s → 约 22 页 → **10 条（集满）**
    # 同一份页面流上做新旧停止逻辑对照，两者都能给到 10 条 —— 说明差距
    # **不在停止条件，而在翻得够不够深**。
    #
    # **房源充足的区不受影响**：集满 Top-K 会立即提前停止
    # （实测浦东新区 1~2 页 / 2~3 秒就收手），用不满这个预算。
    # 想更快：``RENT_AGENT_TIER=fast``（= 8s，代价：稀缺区套数变少）。
    api_wall_clock_budget_sec: float = BUDGET_TIERS[DEFAULT_TIER][0]
    #: v2.11：目标行政区连续多少页无新房源才收手。
    #:
    #: **实测这是比预算更早触发的闸门**：西湖区在第 13 页就撞上 12 页阈值收手，
    #: 预算 30s / 45s 根本没被用掉。调到 25 后能翻满 30 页（页数上限）。
    district_stale_stop_pages: int = BUDGET_TIERS[DEFAULT_TIER][1]
    #: v2.11 档位名（``fast`` / ``normal`` / ``full`` / ``max``）。
    #: 只用于展示与自检；真正决定停止时机的是上面两个闸门。
    tier: str = DEFAULT_TIER
    #: API 请求间隔（秒）。系统框架 §9.4 QPS ≤ 1 → 默认 1.0s，保持礼貌。
    api_min_interval_sec: float = 1.0

    # ---- 多数据源（v2.7） ----
    #: 启用的平台列表，逗号分隔。``lianjia`` / ``58`` / ``5i5j`` / ``anjuke``。
    #:
    #: **``anjuke`` 默认不在列表里**：安居客 robots.txt 显式对 GPTBot/ClaudeBot/Ninja
    #: 等 AI Agent 写了 ``Disallow: /``。要抓它必须显式 opt-in
    #: （``RENT_AGENT_SOURCES=lianjia,58,5i5j,anjuke``），这是产品侧的合规决定，
    #: 不是技术限制。
    sources: str = "lianjia,58,5i5j"

    # Logging
    log_level: str = "INFO"


def resolve_budget_fields(
    env: dict[str, str] | None = None,
) -> dict[str, object]:
    """把「档位 / 显式秒数」解析成 ``Settings`` 的两个字段。

    优先级（显式优先，不让档位静默覆盖用户的明确指定）：

    1. ``RENT_AGENT_API_BUDGET_SEC`` 显式给了秒数 → 档位标记为 ``custom``；
    2. 否则按 ``RENT_AGENT_TIER``（默认 ``full``）取 ``BUDGET_TIERS``；
    3. 档位拼错 → 报错并列出全部合法档位（不静默回落成默认值）。
    """
    env = os.environ if env is None else env

    raw_tier = (env.get("RENT_AGENT_TIER") or DEFAULT_TIER).strip().lower()
    raw_budget = (env.get("RENT_AGENT_API_BUDGET_SEC") or "").strip()

    if raw_budget:
        try:
            budget = float(raw_budget)
        except ValueError as exc:
            raise ValueError(
                f"RENT_AGENT_API_BUDGET_SEC 必须是数字，收到：{raw_budget!r}"
            ) from exc
        if budget <= 0:
            raise ValueError(
                f"RENT_AGENT_API_BUDGET_SEC 必须 > 0，收到：{budget}"
            )
        # 档位标记为 custom，UI / healthz 里能看出这不是标准档。
        return {
            "api_wall_clock_budget_sec": budget,
            "district_stale_stop_pages": BUDGET_TIERS[DEFAULT_TIER][1],
            "tier": "custom",
        }

    if raw_tier not in BUDGET_TIERS:
        raise ValueError(
            f"RENT_AGENT_TIER={raw_tier!r} 不是合法档位；"
            f"可选：{' / '.join(BUDGET_TIERS)}"
        )
    sec, stale = BUDGET_TIERS[raw_tier]
    return {
        "api_wall_clock_budget_sec": sec,
        "district_stale_stop_pages": stale,
        "tier": raw_tier,
    }


def load_settings() -> Settings:
    """从环境变量 ``RENT_AGENT_*`` 加载设置。"""
    base = Settings(
        request_timeout_sec=float(os.getenv("RENT_AGENT_TIMEOUT", "10")),
        retry_max=int(os.getenv("RENT_AGENT_RETRY", "2")),
        max_redirects=int(os.getenv("RENT_AGENT_MAX_REDIRECTS", "5")),
        respect_robots_txt=os.getenv("RENT_AGENT_RESPECT_ROBOTS", "1") == "1",
        log_level=os.getenv("RENT_AGENT_LOG_LEVEL", "INFO"),
        max_pages=int(os.getenv("RENT_AGENT_MAX_PAGES", "3")),
        max_total_listings=int(os.getenv("RENT_AGENT_MAX_LISTINGS", "50")),
        data_source=os.getenv("RENT_AGENT_SOURCE", "api").strip().lower(),
        api_max_pages=int(os.getenv("RENT_AGENT_API_MAX_PAGES", "30")),
        api_max_total_listings=int(os.getenv("RENT_AGENT_API_MAX_LISTINGS", "300")),
        api_min_interval_sec=float(os.getenv("RENT_AGENT_API_INTERVAL", "1.0")),
        sources=os.getenv("RENT_AGENT_SOURCES", "lianjia,58,5i5j"),
        **resolve_budget_fields(),
    )
    # 区级空页阈值默认跟随档位；只有显式给了 RENT_AGENT_DISTRICT_STALE 才覆盖
    #（否则两个关键字会撞车，而且档位值会被无声吃掉）。
    raw_stale = (os.getenv("RENT_AGENT_DISTRICT_STALE") or "").strip()
    if not raw_stale:
        return base
    try:
        stale = int(raw_stale)
    except ValueError as exc:
        raise ValueError(
            f"RENT_AGENT_DISTRICT_STALE 必须是整数，收到：{raw_stale!r}"
        ) from exc
    if stale < 1:
        raise ValueError(
            f"RENT_AGENT_DISTRICT_STALE 必须 >= 1，收到：{stale}"
        )
    return replace(base, district_stale_stop_pages=stale)


def settings_with_tier(
    settings: Settings | None, tier: str | None
) -> Settings:
    """把 ``--tier`` 应用到已有配置上（CLI 专用）。

    ``Settings`` 是 frozen dataclass，所以用 ``dataclasses.replace`` 返回新实例。
    ``tier`` 为 ``None``（未传 --tier）时原样返回。
    """
    if not tier:
        return settings or load_settings()
    key = tier.strip().lower()
    if key not in BUDGET_TIERS:
        raise ValueError(
            f"未知档位 {tier!r}；可选：{' / '.join(BUDGET_TIERS)}"
        )
    base = settings or load_settings()
    sec, stale = BUDGET_TIERS[key]
    return replace(
        base,
        tier=key,
        api_wall_clock_budget_sec=sec,
        district_stale_stop_pages=stale,
    )
