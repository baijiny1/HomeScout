"""租房推荐 Agent MVP。

唯一编排入口是 :func:`rent_agent.pipeline.recommend.recommend`；
CLI 与 Web UI 都直接调用它，保证行为字节级一致（NFR-M2）。
"""

from __future__ import annotations

__version__ = "0.1.0"
