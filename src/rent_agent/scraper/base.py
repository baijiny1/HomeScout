from __future__ import annotations

import time
from contextlib import contextmanager
from dataclasses import dataclass

import httpx

from rent_agent.config import Settings, load_settings
from rent_agent.models.execution import SearchControl


class HttpError(Exception):
    """网络层错误（403 / 5xx / timeout）。"""


def _resolve_verify() -> bool | str:
    """解析 httpx ``verify`` 参数。

    优先使用 :mod:`certifi` 的 CA bundle（macOS CommandLineTools 自带
    Python 3.9 没有 ``certifi`` 包，会触发 ``FileNotFoundError``）；
    若 ``certifi`` 未安装，回退到 httpx 默认（系统 CA store）。
    详见 :doc:`docs/known-limitations` §1.3。
    """
    try:
        import certifi  # type: ignore[import-not-found]

        return certifi.where()
    except ImportError:
        return True


@dataclass(frozen=True)
class HttpResponse:
    """带元信息的响应体。

    v2.7 新增：只要**最终 URL 与状态码**，才能区分下面三种完全不同的情况：

      * 列表页真内容（200 + 正常 HTML）
      * 被 302 到登录页（链家区域 slug / 我爱我家全部路径）→ **blocked**
      * 被反爬网关拦截（200 + 挑战页）→ **blocked**

    没有这三者就只能统一报"无数据"，那是**谎报**。
    """

    text: str
    status_code: int
    final_url: str
    redirected: bool


#: 跳到这些地方 = 平台要求登录才能看列表页（属于 blocked，不是 empty）。
_LOGIN_HOSTS = ("clogin.lianjia.com", "passport.lianjia.com", "hz.login.anjuke.com")


def looks_like_login_redirect(final_url: str) -> bool:
    """最终 URL 是否落在登录域名上。"""
    return any(host in final_url for host in _LOGIN_HOSTS)


class HttpClient:
    """轻量 httpx 同步客户端（系统框架 §9.4）。"""

    def __init__(self, settings: Settings | None = None, *, control: SearchControl | None = None) -> None:
        self.settings = settings or load_settings()
        self.control = control
        self._client = httpx.Client(
            headers={
                "User-Agent": self.settings.user_agent,
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
            timeout=self.settings.request_timeout_sec,
            verify=_resolve_verify(),
            # v2.7：**必须跟随重定向**。之前默认 False，于是链家/我爱我家那种
            # 「302 → clogin / 403」的链路会直接把 138 字节的 "302 Found"
            # 文本当成列表页返回，适配器解析不出东西 → 谎报成"该平台无数据"。
            follow_redirects=True,
            max_redirects=self.settings.max_redirects,
        )

    def get_meta(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> HttpResponse:
        """GET 并返回 ``(正文, 最终状态码, 最终 URL)``；非 2xx 抛 :class:`HttpError`。"""
        last_err: Exception | None = None
        for attempt in range(self.settings.retry_max + 1):
            try:
                options = {}
                if self.control is not None:
                    options["timeout"] = self.control.remaining_timeout(self.settings.request_timeout_sec)
                # Follow one hop at a time: HTTPX automatic redirects reuse the original
                # timeout and do not consult our cooperative deadline/cancellation signal.
                r = self._client.get(url, headers=headers, follow_redirects=False, **options)
                if self.control is not None:
                    self.control.check()
                redirects = 0
                while r.next_request is not None:
                    if redirects >= self.settings.max_redirects:
                        raise httpx.TooManyRedirects('Maximum allowed redirects exceeded', request=r.request)
                    request = r.next_request
                    if self.control is not None:
                        timeout = self.control.remaining_timeout(self.settings.request_timeout_sec)
                        request.extensions['timeout'] = httpx.Timeout(timeout).as_dict()
                    r = self._client.send(request, follow_redirects=False)
                    redirects += 1
                    if self.control is not None:
                        self.control.check()
                if r.status_code >= 400:
                    raise HttpError(f"HTTP {r.status_code} for {url}")
                return HttpResponse(
                    text=r.text,
                    status_code=r.status_code,
                    final_url=str(r.url),
                    redirected=redirects > 0,
                )
            except httpx.HTTPError as e:
                last_err = e
                if attempt < self.settings.retry_max:
                    if self.control is not None:
                        self.control.wait(self.settings.retry_backoff_sec)
                    else:
                        time.sleep(self.settings.retry_backoff_sec)
        raise HttpError(f"retry exhausted: {last_err}")

    @contextmanager
    def use_control(self, control: SearchControl | None):
        """Owner-only sequential scope; not for concurrent use of this client."""
        previous = self.control
        self.control = control
        try:
            yield
        finally:
            self.control = previous

    def get(self, url: str, *, headers: dict[str, str] | None = None) -> str:
        """GET 请求，含重试；非 2xx 抛 :class:`HttpError`。

        Args:
            headers: 单次请求的额外请求头（例：API 网关校验 ``Referer``）。
        """
        return self.get_meta(url, headers=headers).text

    def close(self) -> None:
        self._client.close()
