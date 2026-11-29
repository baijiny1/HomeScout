from __future__ import annotations

from collections.abc import Iterable

from rent_agent.logging import log_event
from rent_agent.models.constraints import UserConstraints
from rent_agent.models.listing import Listing
from rent_agent.region import district_matches

# 租金明显不可信的阈值（元/月）。
# v2.3 实测：链家会对爬虫返回降级/占位价格（如 92㎡ 精装报 1600 元/月），
# 详情页 302 反爬无法交叉验证，只能在数据侧做兜底剔除并计数。
MIN_PLAUSIBLE_RENT = 100


def district_pool(
    listings: Iterable[Listing], district: str
) -> list[Listing]:
    """只按行政区筛（**不**施加租金约束）的该区房源池。

    v2.6：用于算「放宽预算能多看几套」。用户看到"只返回 1 条"时真正想知道的
    不是"全市抓了多少条"，而是**我的预算是不是卡死了它**。
    """
    return [
        item
        for item in listings
        if district_matches(
            item.district if isinstance(item.district, str) else None, district
        )
        and isinstance(item.monthly_rent, int)
        and item.monthly_rent >= MIN_PLAUSIBLE_RENT
    ]


def suggest_budget(
    pool: list[Listing], c: UserConstraints
) -> dict[str, int] | None:
    """预算过紧时，给出"放宽到多少能看到更多"的可执行建议（v2.6 新增）。

    返回 ``None`` 表示**无需建议**（已经给满 ``top_k``，或该区本身就没房源）。

    返回结构::

        {
          "district_pool_total":   该区本次抓到的唯一房源总数（不含预算约束）
          "available_under_budget": 当前预算下本可给出的套数
          "suggested_max_rent":    建议的预算（元/月）
          "suggested_count":       该预算下可给出的套数
        }

    **只挑「能明显多看几套」的最小预算**，而不是一把要到底：
    找出该区房源里**高于当前预算**的价位，取其中「能把可选套数提升到
    ``target``」的最小一个，其中

        target = min(top_k 或池子总量, max(2 × 当前套数, 当前套数 + 1))

    例（实测西湖区真实价格分布 1600/1800/2380×4/2600/2900/5500/6500）：

    * 预算 1500（0 套）→ 建议 **2600**（3 套）
    * 预算 2000（2 套）→ 建议 **2900**（8 套）  ← 不是张口就要 6500
    * 预算 3000（8 套）→ 建议 **6500**（10 套，已是本区上限）
    * 预算 8000（10 套）→ ``None``，不给建议
    """
    if not pool:
        return None
    rents = sorted(x.monthly_rent for x in pool)
    if not rents:
        return None

    current = sum(1 for r in rents if r <= c.max_rent)
    wanted = min(c.top_k, len(rents))
    if current >= wanted:
        return None  # 已经给满了，没必要打扰用户

    def _build(candidate: int) -> dict[str, int]:
        return {
            "district_pool_total": len(rents),
            "available_under_budget": current,
            "suggested_max_rent": candidate,
            "suggested_count": sum(1 for r in rents if r <= candidate),
        }

    candidates = sorted({r for r in rents if r > c.max_rent})
    if not candidates:
        return None

    # 0 套时至少要指向能出 3 套的价位，否则"看到 1 套"没有参考意义
    target = min(wanted, max(current * 2, current + 1, 3 if current == 0 else 0))
    for candidate in candidates:
        if sum(1 for r in rents if r <= candidate) >= target:
            return _build(candidate)

    # 连 target 都够不到 → 如实报告"最多也就这么多套"，不假装能凑满
    return _build(candidates[-1])


def hard_filter(listings: Iterable[Listing], c: UserConstraints) -> list[Listing]:
    """硬过滤（M4）—— 系统框架 §6.3 + 产品说明 §7.2。

    规则（按顺序）：
      * **行政区必须命中** ``c.district``（v2.3 新增，最高优先级）。
        房源行政区不可定位（``unknown``）时**剔除**——宁可少给，
        也不给错区的房源（这正是 v2.2「查西湖区给富阳房」的根因）。
      * 房型偏好给出时，``room_type == "unknown"`` **不剔除**（不编造数据 + 不强制）。
      * 月租 > max_rent → 剔除。
      * 月租 < :data:`MIN_PLAUSIBLE_RENT` → 视为脏数据剔除。
    """
    dropped_unknown_district = 0
    dropped_bad_rent = 0
    out: list[Listing] = []

    for l in listings:  # noqa: E741
        # 区级过滤（v2.3）：真实行政区对齐
        if not district_matches(
            l.district if isinstance(l.district, str) else None, c.district
        ):
            dropped_unknown_district += 1
            continue
        # 房型匹配：unknown 不参与匹配
        if c.room is not None and l.room_type != "unknown" and l.room_type != c.room:
            continue
        # 月租超预算 / 明显失真
        if not isinstance(l.monthly_rent, int) or l.monthly_rent <= 0:
            dropped_bad_rent += 1
            continue
        if l.monthly_rent > c.max_rent:
            continue
        if l.monthly_rent < MIN_PLAUSIBLE_RENT:
            dropped_bad_rent += 1
            continue
        out.append(l)

    if dropped_unknown_district or dropped_bad_rent:
        log_event(
            "filter.dropped",
            {
                "district_query": c.district,
                "dropped_other_or_unknown_district": dropped_unknown_district,
                "dropped_implausible_rent": dropped_bad_rent,
            },
        )

    return out
