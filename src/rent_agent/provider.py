"""Environment-configured OpenAI-compatible chat and extraction."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import partial
from urllib.parse import urlsplit

import httpx

from rent_agent.rental.intent import IntentRejected


class ModelUnavailable(Exception):
    pass


@dataclass(frozen=True)
class ChatProvider:
    base_url: str
    model: str
    key: str = field(repr=False)

    async def complete(self, messages, tools=()):
        parsed = urlsplit(self.base_url)
        if not self.key:
            raise ModelUnavailable('请在服务端配置 HOMESCOUT_API_KEY，重启后可重试本轮。')
        if (parsed.scheme != 'https' and not (
                parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1', '::1'))
                or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or parsed.query):
            raise ModelUnavailable('模型服务地址无效，请检查 HOMESCOUT_API_BASE。')
        request = {'model': self.model, 'messages': messages, 'stream': False,
                   'temperature': 0, 'max_tokens': 4096}
        if tools:
            request['tools'] = tools
        if parsed.hostname == 'api.deepseek.com':
            request['thinking'] = {'type': 'disabled'}
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10)) as client:
                response = await client.post(
                    self.base_url.rstrip('/') + '/chat/completions',
                    headers={'Authorization': 'Bearer ' + self.key}, json=request,
                )
                response.raise_for_status()
                message = response.json()['choices'][0]['message']
            if not isinstance(message, dict):
                raise ValueError('Expected message')
            return message
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (401, 403):
                raise ModelUnavailable('模型服务拒绝了请求，请检查凭据与模型权限。') from None
            if status == 429:
                raise ModelUnavailable('模型服务暂时限流，请稍后重试。') from None
            raise ModelUnavailable(f'模型服务暂不可用（HTTP {status}），请稍后重试。') from None
        except (httpx.RequestError, ValueError, KeyError, IndexError, TypeError):
            raise ModelUnavailable('模型服务未返回有效响应，请检查服务配置后重试。') from None

    async def extract(self, messages):
        return (await self.complete(messages)).get('content')


def configured_providers():
    base = os.getenv('HOMESCOUT_API_BASE', 'https://api.deepseek.com').strip()
    key = os.getenv('HOMESCOUT_API_KEY', '').strip()
    name = os.getenv('HOMESCOUT_MODEL', 'deepseek-flash').strip()
    chat = ChatProvider(base, name, key)
    text = ChatProvider(base, os.getenv('HOMESCOUT_EXTRACT_MODEL') or name, key)
    vision_name = os.getenv('HOMESCOUT_VISION_MODEL', '').strip()
    vision_base = os.getenv('HOMESCOUT_VISION_API_BASE', '').strip()
    vision_key = os.getenv('HOMESCOUT_VISION_API_KEY', '').strip()
    vision = ChatProvider(vision_base or base, vision_name,
                          vision_key or (key if not vision_base or vision_base == base else ''))

    def extractor(source):
        if source.kind == 'image':
            if not vision_name:
                raise IntentRejected('截图识别需要配置 HOMESCOUT_VISION_MODEL。')
            return vision.extract
        return text.extract

    return chat, extractor
