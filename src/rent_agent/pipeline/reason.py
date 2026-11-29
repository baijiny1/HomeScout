from __future__ import annotations

from collections.abc import Iterable

from rent_agent.models.constraints import UserConstraints
from rent_agent.models.listing import Listing
from rent_agent.models.result import Recommendation

# 一句话理由模板（系统框架 §6.3 + 产品说明 §7.2）
REASON_TMPL = "月租 {rent} 元，< 预算 {budget} 元"


def attach_reason(listings: Iterable[Listing], c: UserConstraints) -> list[Recommendation]:
    """生成 ``Recommendation`` 列表（M5）—— 系统框架 §6.3。

    输出 8 字段：rank / listing_id / title / monthly_rent / area_room /
    district / **source_platform（v2.7）** / source_url / reason。
    """
    out: list[Recommendation] = []
    for rank, l in enumerate(listings, start=1):  # noqa: E741
        area = f"{l.area_sqm}㎡" if isinstance(l.area_sqm, int) else "面积未知"
        room = l.room_type if isinstance(l.room_type, str) else "unknown"
        # 房型识别不出（unknown）时只展示面积，不要输出 '44㎡ · unknown' 这种噪声
        area_room = f"{area} · {room}" if room != "unknown" else area
        out.append(
            Recommendation(
                rank=rank,
                listing_id=l.listing_id,
                title=l.title,
                monthly_rent=l.monthly_rent,
                area_room=area_room,
                district=l.district if isinstance(l.district, str) else "unknown",
                source_platform=l.source_platform,
                source_url=l.source_url,
                reason=REASON_TMPL.format(rent=l.monthly_rent, budget=c.max_rent),
            )
        )
    return out
