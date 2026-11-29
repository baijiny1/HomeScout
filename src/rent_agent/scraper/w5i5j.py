"""我爱我家数据源适配器（v2.7 新增）。

实测结论（2026-10-22，杭州 ``hz.5i5j.com``）
-------------------------------------------
=====================  ==========================================================
请求                    结果
=====================  ==========================================================
``/zufang/``            **HTTP 302 → 403**
补齐浏览器请求头后       HTTP 200 但仅 **1608B**，内容为鼠标轨迹人机验证：
                       「请求点击页面或移动鼠标以完成验证」+ ``onMouseMove`` 脚本
``/zufang/xihuqu/``     同上（区级 URL 不可用）
=====================  ==========================================================

挑战页原文（已核对）::

    <body onMouseMove="kjdksgf(event)" ontouchmove="kjdksgf(event)">
      <p id="zh">请求点击页面或移动鼠标以完成验证。</p>
      <p id="en">Please click on the screen or move mouse for authentication.</p>

需要真实鼠标轨迹事件才能通过，纯 HTTP 客户端无解；**不实现任何绕过**
（伪造轨迹属于规避技术措施，既不道德也易封禁）。

合规
----
``hz.5i5j.com/robots.txt`` 允许 ``/zufang/``（只禁止 ``/zufang/person/*.html``
与一批 ``c1*``/``z3*`` 等参数化路径），因此请求 ``/zufang/`` 本身合规。

本适配器的价值：**如实告诉用户"我爱我家这一路被鼠标轨迹验证拦住了"**，
而不是让它静默消失、或被误读成"这个区没房"。
"""

from __future__ import annotations

from rent_agent.config import Settings, load_settings
from rent_agent.models.result import SourceFetch
from rent_agent.scraper.base import HttpClient, HttpError, looks_like_login_redirect
from rent_agent.scraper.blocks import detect_block

#: 我爱我家城市站点码（``{city}.5i5j.com``），只收录实测过的。
CITY_NAME_TO_SITE: dict[str, str] = {
    "北京": "bj",
    "上海": "sh",
    "杭州": "hz",
    "南京": "nj",
    "深圳": "sz",
    "成都": "cd",
    "武汉": "wh",
    "西安": "xa",
    "苏州": "su",
    "天津": "tj",
}


def build_list_url(city: str) -> str | None:
    s = city.strip()
    site = CITY_NAME_TO_SITE.get(s) or CITY_NAME_TO_SITE.get(s.lower())
    return f"https://{site}.5i5j.com/zufang/" if site else None


class W5i5jAdapter:
    """我爱我家适配器（尽力而为 + 诚实回报拦截原因）。"""

    platform = "5i5j"
    label = "我爱我家"
    robots_note = "robots.txt 允许 /zufang/（仅禁止 /zufang/person/*.html 与参数化路径）"

    def __init__(
        self, client: HttpClient | None = None, *, settings: Settings | None = None
    ) -> None:
        self.settings = settings or load_settings()
        self.client = client or HttpClient(self.settings)

    @classmethod
    def default(cls) -> W5i5jAdapter:
        return cls()

    def supports(self, city: str) -> bool:
        return build_list_url(city) is not None

    def fetch(self, *, city: str, html: str | None = None) -> SourceFetch:
        url = build_list_url(city)
        if url is None:
            return SourceFetch(
                platform=self.platform,
                status="unsupported",
                detail=f"我爱我家未收录该城市站点码：{city}",
            )

        if html is None:
            try:
                resp = self.client.get_meta(url)
            except HttpError as e:
                return SourceFetch(
                    platform=self.platform,
                    status="failed",
                    detail=f"请求失败：{e}",
                )
            if looks_like_login_redirect(resp.final_url):
                return SourceFetch(
                    platform=self.platform,
                    status="blocked",
                    detail=f"跳转到登录页后才给列表（{resp.final_url}），免登录不可用",
                    http_status=resp.status_code,
                )
            html = resp.text

        blocked = detect_block(html)
        if blocked:
            return SourceFetch(
                platform=self.platform,
                status="blocked",
                detail=blocked,
                http_status=200,
            )
        return SourceFetch(
            platform=self.platform,
            status="empty",
            detail="页面可达但未实现解析（我爱我家为 JS 渲染 + 鼠标轨迹验证）",
        )

    def close(self) -> None:
        self.client.close()


__all__ = ["CITY_NAME_TO_SITE", "W5i5jAdapter", "build_list_url"]
