from __future__ import annotations


class ValidationError(Exception):
    """输入字段不合法（系统框架 §5.4 / §8.1）。"""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


class ScrapeError(Exception):
    """链家抓取全失败（系统框架 §5.4 / §8.1）。"""

    def __init__(self, message: str = "链家本次不可用") -> None:
        super().__init__(message)
        self.message = message


class EmptyResultError(Exception):
    """过滤后 0 条命中（系统框架 §5.4）。MVP 不抛，由调用方策略决定。"""

    def __init__(self, message: str = "按当前约束无符合房源；建议放宽预算或房型") -> None:
        super().__init__(message)
        self.message = message
