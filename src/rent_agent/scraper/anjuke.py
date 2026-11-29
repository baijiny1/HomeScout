"""安居客数据源适配器（v2.7 新增 · **默认关闭**）。

实测结论（2026-10-22，杭州 ``hz.zu.anjuke.com``）
--------------------------------------------------
============================  ==================================================
请求                          结果
============================  ==================================================
``/``（首页）                  **HTTP 200 但仅 709B**，内容就是 antibot 跳转脚本
``/fangxihuqu/``（区级）      HTTP 200 / 722B，同一套挑战
============================  ==================================================

挑战页原文（已核对）::

    <div id="@@xxzlGatewayUrl" style="visibility: hidden">
    https://callback.58.com/antibot/verifycode?...&namespace=cloud_zufang_ajkhouselist...
    </div>

即：**安居客与 58 同属一个反爬体系**，安居客侧连首页都拿不到。

为什么默认关闭（而不是直接上线）
--------------------------------
``hz.zu.anjuke.com/robots.txt`` 对一般 ``User-agent: *`` 是 ``Allow: /``，
但**显式**对一批 AI / Agent 类 UA 写了 ``Disallow: /``：

.. code-block:: text

    User-agent: ClaudeBot     Disallow: /
    User-agent: GPTBot        Disallow: /
    User-agent: Ninja         Disallow: /
    User-agent: okhttp        Disallow: /
    ...

本项目就是一个租房 Agent，把它的 UA 藏成普通浏览器去绕开这条规则，
**说好听点是不诚实，说难听点是在规避对方明确的拒绝意愿**。
所以默认 ``RENT_AGENT_SOURCES`` 不含 ``anjuke``；适配器保留在此，
需要时可显式 opt-in（``RENT_AGENT_SOURCES=lianjia,58,anjuke``），
**但无论开关如何，抓取结果都会如实回报"被拦截"**。

这个取舍写在 ``docs/known-limitations.md §3.4``，不藏。
"""

from __future__ import annotations

from rent_agent.config import Settings, load_settings
from rent_agent.models.result import SourceFetch
from rent_agent.scraper.base import HttpClient, HttpError, looks_like_login_redirect
from rent_agent.scraper.blocks import detect_block


def build_list_url(city: str) -> str | None:
    """安居客站点码；**只收录实测过的城市**，认不出来返回 ``None``。"""
    sites = {
        "北京": "bj",
        "上海": "sh",
        "广州": "gz",
        "深圳": "sz",
        "杭州": "hz",
        "南京": "nj",
        "成都": "cd",
        "武汉": "wh",
        "西安": "xa",
    }
    s = city.strip()
    site = sites.get(s) or sites.get(s.lower())
    return f"https://{site}.zu.anjuke.com/" if site else None


class AnjukeAdapter:
    """安居客适配器。

    保留它不是为了"能抓到数据"（实测抓不到），而是为了让用户**看到一个
    明确的、带原因的失败**，而不是"这个区就是没房"。
    """

    platform = "anjuke"
    label = "安居客"
    robots_note = (
        "robots.txt 对 User-agent:* 为 Allow:/，但显式对 GPTBot/ClaudeBot/Ninja 等 "
        "AI Agent UA 为 Disallow:/ → 本项目默认不启用，需显式 opt-in"
    )

    def __init__(
        self, client: HttpClient | None = None, *, settings: Settings | None = None
    ) -> None:
        self.settings = settings or load_settings()
        self.client = client or HttpClient(self.settings)

    @classmethod
    def default(cls) -> AnjukeAdapter:
        return cls()

    def supports(self, city: str) -> bool:
        return build_list_url(city) is not None

    def fetch(self, *, city: str, html: str | None = None) -> SourceFetch:
        url = build_list_url(city)
        if url is None:
            return SourceFetch(
                platform=self.platform,
                status="unsupported",
                detail=f"安居客未收录该城市站点码：{city}",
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
                detail=f"{blocked}（与 58 同属 antibot 体系）",
                http_status=200,
            )
        return SourceFetch(
            platform=self.platform,
            status="empty",
            detail="页面可达但未实现解析（安居客为 JS 渲染 + 强反爬）",
        )

    def close(self) -> None:
        self.client.close()


__all__ = ["AnjukeAdapter", "build_list_url"]
