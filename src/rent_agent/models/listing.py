from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import BaseModel

#: v2.8 契约：所有合法平台键。``make_listing`` 的 ``source_platform=`` 必须是其中之一，
#: 不接受 ``"unknown"`` / ``""`` / 任意中文 —— 这把"每个 adapter 必须显式标注
#: 自己来自哪个平台"这件事提升到类型层，下游不再 "误以为单平台"。
SOURCE_PLATFORMS: tuple[str, ...] = ("lianjia", "58", "5i5j", "anjuke")


class Listing(BaseModel):
    """房源字段（系统框架设计 v1.0 §5.2 / 产品说明 v3.0 §6.2）。

    v2.3 新增 ``district`` / ``plate`` 两个字段：链家列表页每个 item 的
    ``.content__list--item--des`` 节点自带真实行政区与板块链接
    （``<a href="/zufang/xihuqu4/">西湖区</a>-文教-金都城市芯宇``），
    这是免登录前提下唯一可信的区域定位依据。

    v2.8 契约升级：``source_platform`` **必填**（之前是默认 ``"lianjia"``）。
    这是多平台逻辑的硬骨头：用户看到的"来源"标签必须真实来自抓取它的 adapter，
    不能因为忘了传就偷渡成 ``"lianjia"``。

    缺失字段严格填 ``"unknown"``，绝不编造（产品说明 §3.3 红线）。
    """

    listing_id: str
    #: v2.7：从单平台 Literal 放开为多平台（``RENT_AGENT_SOURCES`` 控制）。
    #: ``lianjia`` 保留为贝壳/链家（含其列表 API），与 v2.6 行为完全一致。
    source_platform: str
    source_url: str
    title: str
    monthly_rent: int
    area_sqm: int | Literal["unknown"] = "unknown"
    room_type: str | Literal["unknown"] = "unknown"
    district: str | Literal["unknown"] = "unknown"
    plate: str | Literal["unknown"] = "unknown"

    model_config = {"extra": "forbid"}

    @staticmethod
    def compute_id(source_url: str) -> str:
        """listing_id = hash(source_url)（系统框架 §5.2）。"""
        return hashlib.sha1(source_url.encode("utf-8")).hexdigest()[:16]

    @property
    def fingerprint(self) -> str:
        """业务指纹（标题+租金+面积），用于跨 URL 去重同一套房源。"""
        return f"{self.title}|{self.monthly_rent}|{self.area_sqm}"


def make_listing(
    *,
    source_url: str,
    title: str,
    monthly_rent: int,
    source_platform: str,
    area_sqm: int | Literal["unknown"] = "unknown",
    room_type: str | Literal["unknown"] = "unknown",
    district: str | Literal["unknown"] = "unknown",
    plate: str | Literal["unknown"] = "unknown",
) -> Listing:
    """便捷构造：自动填充 listing_id。

    v2.8 契约：``source_platform`` 必填 —— 每个 adapter 在打包 Listing 时必须
    显式声明自己来自哪个平台。``SOURCE_PLATFORMS`` 之外的字符串被拒绝。
    """
    if source_platform not in SOURCE_PLATFORMS:
        raise ValueError(
            f"source_platform 必须是 {SOURCE_PLATFORMS} 之一，"
            f"实际传入 {source_platform!r}"
        )
    return Listing(
        listing_id=Listing.compute_id(source_url),
        source_platform=source_platform,
        source_url=source_url,
        title=title,
        monthly_rent=monthly_rent,
        area_sqm=area_sqm,
        room_type=room_type,
        district=district,
        plate=plate,
    )


__all__ = ["Listing", "make_listing", "SOURCE_PLATFORMS"]
