from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class RentalPluginConfig(BaseModel):
    enabled: bool = False
    storage_path: Path
    search_budget_sec: float = Field(default=25, gt=0, le=25)
    max_tool_calls: int = Field(default=8, ge=1, le=32)
    max_searches: int = Field(default=2, ge=1, le=4)
    max_complex_tool_calls: int = Field(default=16, ge=1, le=32)
    max_complex_searches: int = Field(default=4, ge=1, le=6)
    max_map_requests: int = Field(default=20, ge=1, le=100)
    max_detail_requests: int = Field(default=12, ge=1, le=60)
    max_source_queries: int = Field(default=6, ge=1, le=12)
    sources: str = "lianjia,58,5i5j"
    source_scheduling: Literal['legacy_serial', 'budgeted_serial'] = 'legacy_serial'
    extraction_model: str = 'rental-extractor'
    vision_model: str = ''
    extraction_timeout_sec: float = Field(default=20, gt=0, le=20)
    max_extraction_requests: int = Field(default=10, ge=1, le=10)
    model_config = {"extra": "forbid"}

    @field_validator("storage_path")
    @classmethod
    def absolute_path(cls, value: Path):
        if not value.is_absolute():
            raise ValueError("Provide an absolute deployment-owned storage_path")
        return value


__all__ = ["RentalPluginConfig"]
