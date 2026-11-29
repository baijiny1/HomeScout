from __future__ import annotations

import json
import logging
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any


class JsonLineFormatter(logging.Formatter):
    """JSON Lines formatter（系统框架 §8.2）。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "level": record.levelname,
            "event": record.__dict__.get("event", record.getMessage()),
            "data": record.__dict__.get("data", {}),
        }
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    """配置根 logger 输出 JSON Lines 到 stdout。"""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLineFormatter())
    root = logging.getLogger()
    # 防止重复添加 handler
    root.handlers = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))


def log_event(
    name: str,
    data: Mapping[str, Any] | None = None,
    level: int = logging.INFO,
) -> None:
    """结构化事件日志（系统框架 §8.2）。"""
    extra = {"event": name, "data": dict(data or {})}
    logging.getLogger().log(level, name, extra=extra)
