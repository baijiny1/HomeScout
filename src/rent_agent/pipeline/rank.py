from __future__ import annotations

from collections.abc import Iterable

from rent_agent.models.constraints import MAX_TOP_K
from rent_agent.models.listing import Listing


def sort_and_truncate(listings: Iterable[Listing], k: int) -> list[Listing]:
    """月租升序 + 去重 + 截断 Top-K（M5）—— 系统框架 §6.3。

    评分唯一规则：``monthly_rent`` 升序，越低越好。

    v2.2：按 ``listing_id``（= sha1(source_url)[:16]）去重。
    v2.3：Top-K 上限 3 → 10；并追加 ``fingerprint``（标题+租金+面积）去重，
    因为同一套房源链家会以不同 detail URL 重复投放，Top-10 会被同一套房刷屏。
    """
    assert 1 <= k <= MAX_TOP_K, f"top_k 必须在 1~{MAX_TOP_K}"
    seen_ids: set[str] = set()
    seen_fp: set[str] = set()
    deduped: list[Listing] = []
    for l in listings:  # noqa: E741
        if l.listing_id in seen_ids:
            continue
        if l.fingerprint in seen_fp:
            continue
        seen_ids.add(l.listing_id)
        seen_fp.add(l.fingerprint)
        deduped.append(l)
    return sorted(deduped, key=lambda x: x.monthly_rent)[:k]
