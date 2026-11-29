from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from rent_agent.region import strip_city_prefix

# ---- v2.3 不兼容变更：workplace 单字段 → city + district 双字段 ----
# 驱动原因（实测）：链家免登录形态下无法按区域筛选，混在单个自由文本里时
# "杭州西湖区" 会被静默降级为全市轮播，导致用户拿到富阳区房源。
# 拆成两个字段后，后端可以拿 district 做**真实的**行政区过滤。
#
# Top-K 同时从 3 放开到 10（用户 v2.3 明确要求）。

#: 默认 & 最大 Top-K（v2.3：3 → 10）
DEFAULT_TOP_K = 10
MAX_TOP_K = 10


class UserConstraints(BaseModel):
    """用户输入约束（CLI flag 与 Web form 共用同一 schema）。

    字段范围严格按产品说明 v3.0 §6.1；多余字段一律不接受（"Out-of-Scope 红线"）。
    """

    city: str = Field(..., min_length=2, max_length=20, description="城市，如 杭州 / 上海")
    district: str = Field(..., min_length=2, max_length=30, description="行政区，如 西湖区 / 浦东新区")
    max_rent: int = Field(..., ge=1, le=99999)
    deposit: Literal["yfy1", "yfy3", "yfy2_1", "none"] | None = None
    room: Literal["整租", "合租"] | None = None
    top_k: int = Field(DEFAULT_TOP_K, ge=1, le=MAX_TOP_K)

    # Pydantic v2 配置：禁止未声明字段
    model_config = {"extra": "forbid"}

    @field_validator("city", "district")
    @classmethod
    def _strip_text(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 2:
            raise ValueError("too short (after strip)")
        return v

    @model_validator(mode="after")
    def _dedupe_city_prefix(self) -> UserConstraints:
        """允许用户把「杭州西湖区」整体填进 district（自动剥离城市前缀）。"""
        stripped = strip_city_prefix(self.district, self.city)
        if stripped != self.district:
            # 绕过 re-validate（model_config 未开 validate_assignment）
            object.__setattr__(self, "district", stripped)
        return self
