"""反爬 / 人机验证识别（v2.7 新增）。

为什么需要这个模块
------------------
v2.7 起系统支持**多数据源**（贝壳 / 58 / 安居客 / 我爱我家）。
接入第二个平台起，最先撞上的不是"选择器失效"，而是**平台反爬**，
而且各家的拦截形态完全不同：

============  ==========================================================
平台          实测拦截形态（2026-10-22）
============  ==========================================================
58 同城      ``callback.58.com/antibot/verifycode`` 人机验证网关；
              **同一 IP 首次请求 200/838KB，第二次起恒定返回 712B 挑战页**
              （冷却 45s、换移动站 UA 均无效）
安居客        首页即被同一套 antibot 网关拦截
              （``namespace=cloud_zufang_ajkhouselist``），完全无内容
我爱我家      302 → 403；补齐浏览器请求头后返回 1608B
              「请求点击页面或移动鼠标以完成验证」鼠标轨迹挑战
链家 / 贝壳   列表 API 免登录可用；``robots.txt`` 的 ``Disallow`` 为空
============  ==========================================================

如果不识别这些形态，会出现两种都很糟的结果：
  1. 解析器在挑战页上"成功"解析出 0 条 → 用户以为"这个区没房"；
  2. 抛出笼统的解析异常 → 用户完全不知道是**平台拦了他**。

本模块把「被拦」变成一个**一等公民**：既能在 pipeline 里被单独统计，
也能原样透给用户看（产品说明 §9.6「数据源状态透明」）。
"""

from __future__ import annotations

import re

#: (特征串, 中文说明) —— 按"特异性"从高到低排列，命中即返回。
#:
#: 特异性排序很重要：``captcha`` 这种通用词可能出现在正常页面的 JS 里，
#: 必须排在真正无歧义的网关标记（``@@xxzlGatewayUrl``）之后。
_BLOCK_SIGNATURES: tuple[tuple[str, str], ...] = (
    # 58 系通用的 JS 跳转挑战页：正文里就是一个 callback.58.com 验证 URL
    ("@@xxzlGatewayUrl", "反爬人机验证网关（antibot/verifycode，需人工点验证码）"),
    ("antibot/verifycode", "反爬人机验证网关（antibot/verifycode）"),
    # 我爱我家：鼠标轨迹挑战
    ("请点击页面或移动鼠标", "鼠标轨迹人机验证（需移动鼠标/点击页面）"),
    ("onMouseMove=\"kjdksgf", "鼠标轨迹人机验证（onMouseMove 挑战脚本）"),
    # 通用验证码 / WAF
    ("请输入验证码", "验证码拦截（需人工输入验证码）"),
    ("captcha-verify", "验证码拦截（captcha-verify）"),
    ("/cdn-cgi/challenge-platform", "Cloudflare 人机验证（challenge-platform）"),
    ("Just a moment...", "Cloudflare 人机验证（Just a moment...）"),
    ("_waf_ticket", "WAF 拦截（_waf_ticket）"),
    ("访问过于频繁", "频率限制（访问过于频繁）"),
    ("抱歉，您访问的页面", "平台访问限制页"),
    # 拒访页（v2.7 实测：360 智慧居/I5i5j 在链路上会直接给 403 页面）
    ("<title>403 Forbidden</title>", "平台直接拒绝（403 Forbidden）"),
    ("<title>404 Not Found</title>", "路径已失效（404）"),
    # 未跟随重定向时会拿到的 nginx 302/301 裸文本（v2.6 真实 Bug 的产物）
    ("<title>302 Found</title>", "被重定向（未取到真实页面）"),
    ("<title>301 Moved Permanently</title>", "被重定向（未取到真实页面）"),
)

#: 挑战页通常是几百字节的瘦 HTML；正文 < 该阈值且命中上面任一特征时更可信。
_CHALLENGE_MAX_BYTES = 4000

#: ``<meta keywords>`` / ``<title>`` 里抽页面自述的租房类型（整租 / 合租）。
_ROOM_RE = re.compile(r"(整租|合租)")


def detect_block(text: str, *, http_status: int | None = None) -> str | None:
    """识别响应是否被反爬/人机验证拦截；被拦则返回中文原因，否则 ``None``。

    Args:
        text: 响应正文。
        http_status: HTTP 状态码（可选，仅用于让原因更精确）。

    Returns:
        被拦截时返回可直接展示给用户的中文说明；正常页面返回 ``None``。

    >>> detect_block("<div id=\"@@xxzlGatewayUrl\">...")
        '反爬人机验证网关（antibot/verifycode，需人工点验证码）'
    >>> detect_block("<ul class=\\"house-list\\"></ul>") is None
        True
    """
    if not text:
        return None
    head = text[:_CHALLENGE_MAX_BYTES]
    for signature, reason in _BLOCK_SIGNATURES:
        if signature in head or signature in text:
            detail = reason
            if http_status is not None and http_status >= 400:
                detail = f"{reason}（HTTP {http_status}）"
            return detail
    return None


def detect_room_type(text: str) -> str:
    """从页面自述里抽「整租 / 合租」；识别不出返回 ``"unknown"``。

    58 的 JSON-LD 里只有户型（``1室`` / ``2室``），**没有**整租/合租字段；
    但它自己页面的 ``<meta keywords>`` 明确写着"杭州**整租**房信息"——
    那是页面自述的**事实**，不是猜测，所以可以用。

    >>> detect_room_type("<meta name=\\"keywords\\" content=\\"杭州整租房信息\\">")
    '整租'
    >>> detect_room_type("<title>杭州合租</title>")
    '合租'
    >>> detect_room_type("<title>杭州租房</title>")
    'unknown'
    """
    m = _ROOM_RE.search(text[:6000])
    return m.group(1) if m else "unknown"


__all__ = ["detect_block", "detect_room_type"]
