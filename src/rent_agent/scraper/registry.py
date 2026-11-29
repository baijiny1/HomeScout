"""平台适配器注册中心（v2.8 新增）。

解决的问题
----------
v2.7 用 ``MultiSourceScraper._fetch_one`` 里的 ``if platform == "lianjia"`` /
``if platform == "58"`` / ... 链做派发。**加一个新平台要改这一坨 if/elif**，
且每次新增都要回到这个中心文件改 —— 真正的多平台逻辑不应该长这样。

这里的 :data:`PLATFORM_REGISTRY` 是**唯一可信**的平台派发表：

  * 加平台 = 写一个 adapter 类（继承 :class:`BaseAdapter`） →
    在 :data:`PLATFORM_REGISTRY` 注册一行 → 不再碰任何编排代码。
  * orchestrator 只 ``PLATFORM_REGISTRY[platform](client, settings).fetch(...)``，
    不知道也不关心每个 adapter 长什么样。

同时也承担**共享连接池**的接线：
:func:`build_adapter` 允许 orchestrator 把同一个 :class:`HttpClient` 实例传
给所有 adapter，**避免每个源各自新建连接**。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rent_agent.config import Settings
from rent_agent.scraper.anjuke import AnjukeAdapter
from rent_agent.scraper.base import HttpClient
from rent_agent.scraper.lianjia import LianjiaAdapter
from rent_agent.scraper.w5i5j import W5i5jAdapter
from rent_agent.scraper.w58 import W58Adapter

if TYPE_CHECKING:
    from rent_agent.scraper.api import KeApiAdapter


class BaseAdapter:
    """所有数据源适配器的最小契约（v2.8 起统一继承）。

    不是强约束 —— 现有 adapter 没继承它也能跑 —— 但**新增平台必须继承它**，
    这样 :func:`build_adapter` 的类型检查才会拦下"忘了实现 fetch"的代码。
    """

    platform: str
    label: str

    def fetch(self, **kwargs) -> object:  # pragma: no cover - interface only
        raise NotImplementedError


def _make_lianjia_adapter(
    *, client: HttpClient | None = None, settings: Settings | None = None
) -> LianjiaAdapter | KeApiAdapter:
    """``lianjia`` 内部根据 ``settings.data_source`` 选 API / HTML。

    解释为什么不直接 ``LianjiaAdapter``：v2.7 之后默认走 :class:`KeApiAdapter`
    （贝壳列表 API），HTML 路径仍保留以便 ``data_source="html"`` 或
    ``"auto"`` 回退。**对外是一个平台**（Web 表格统一标「贝壳/链家」）。
    """
    s = settings or Settings()
    if s.data_source == "html":
        return LianjiaAdapter(client=client, settings=s)
    # 默认 API；延迟 import 避免循环引用（multisource.py 也 import api）。
    from rent_agent.scraper.api import KeApiAdapter

    if client is None:
        client = HttpClient(s)
    return KeApiAdapter(client=client, settings=s)


#: 平台键 → adapter 工厂。
#:
#: 新增平台的唯一接线点：写一个 adapter（继承 :class:`BaseAdapter`），
#: 然后在这里注册一行；orchestrator 不需要任何修改。
PLATFORM_REGISTRY: dict[str, callable] = {
    "lianjia": _make_lianjia_adapter,
    "58": W58Adapter,
    "5i5j": W5i5jAdapter,
    "anjuke": AnjukeAdapter,
}


__all__ = ["BaseAdapter", "PLATFORM_REGISTRY", "build_adapter", "known_platforms"]


def known_platforms() -> list[str]:
    """返回所有已注册平台键。供 CLI 帮助 / 配置校验使用。"""
    return list(PLATFORM_REGISTRY)


def build_adapter(
    platform: str,
    *,
    client: HttpClient | None = None,
    settings: Settings | None = None,
):
    """按平台键拿一个 adapter 实例。未注册的键抛 :class:`KeyError`。

    Args:
        platform: 平台键（规范形式，见
            :data:`rent_agent.models.listing.SOURCE_PLATFORMS`）。
            中文别名先过 :func:`rent_agent.scraper.multisource.normalize_platforms`。
        client: 共享的 :class:`HttpClient` —— v2.8 起 orchestrator 共享一个连接
            池给所有 adapter，**不要让每个 adapter 自己去 ``HttpClient()`` 建连接**。
        settings: 配置覆盖。

    Raises:
        KeyError: 平台键未注册时（契约 —— 调用方应该先 validate）。
    """
    factory = PLATFORM_REGISTRY[platform]  # KeyError 故意透传
    return factory(client=client, settings=settings)
