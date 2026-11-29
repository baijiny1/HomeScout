"""Bounded, source-specific rental details. No arbitrary URL capability."""
from __future__ import annotations

import json
import re
import time
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from rent_agent.models.evidence import AttributeEvidence
from rent_agent.models.execution import SearchControl
from rent_agent.models.listing import Listing
from rent_agent.rental.intent import _NUM, number
from rent_agent.scraper.blocks import detect_block

_HOSTS = {'lianjia': ('zu.ke.com', 'lianjia.com'), '58': ('58.com',),
          '5i5j': ('5i5j.com',), 'anjuke': ('anjuke.com',)}
_SECTIONS = ('.content__article__info', '.content__article__info2', '.house-pay-way',
             '.house-desc-item', '.house-basic-info', '.house-detail-desc', '#house-desc')


def _permitted(url: str, platform: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == 'https' and parsed.port in (None, 443)
                and not parsed.username and not parsed.password and not parsed.fragment
                and any(parsed.hostname == host or (parsed.hostname or '').endswith('.' + host)
                        for host in _HOSTS.get(platform, ())))
    except ValueError:
        return False


def extract_attributes(listing: Listing, html: str) -> AttributeEvidence:
    tree = HTMLParser(html)
    for node in tree.css('nav, header, footer, .advertisement, .recommend-list'):
        node.decompose()
    pieces = [node.text(separator=' ', strip=True) for selector in _SECTIONS for node in tree.css(selector)]
    addresses = []
    for node in tree.css('script[type="application/ld+json"]'):
        try:
            payload = json.loads(node.text())
        except (ValueError, TypeError):
            continue
        for obj in payload if isinstance(payload, list) else [payload]:
            if not isinstance(obj, dict) or obj.get('@type') == 'ItemList':
                continue
            ref = obj.get('url') or obj.get('@id')
            if ref != listing.source_url:
                continue
            pieces.append(str(obj.get('description', '')))
            address = obj.get('address')
            if isinstance(address, dict) and isinstance(address.get('streetAddress'), str):
                addresses.append(address['streetAddress'])
    text = '\n'.join(pieces)
    affirmative = '\n'.join(clause for clause in re.split(r'[，,。；;\n]', text)
                            if not re.search(r'不|未|无|拒绝|非押|非整租|非合租', clause))
    values: dict[str, set] = {key: set() for key in ('room_type', 'deposit_months', 'deposit_amount', 'payment_months', 'address')}
    if listing.room_type in ('整租', '合租'):
        values['room_type'].add(listing.room_type)
    values['room_type'].update(re.findall(r'整租|合租', affirmative))
    for deposit, payment in re.findall(rf'押({_NUM})付({_NUM})', affirmative):
        if 0 <= number(deposit) <= 24 and 1 <= number(payment) <= 24:
            values['deposit_months'].add(number(deposit))
            values['payment_months'].add(number(payment))
    if '免押金' in affirmative:
        values['deposit_months'].add(0)
    for amount in re.findall(r'押金\s*[:：]?\s*(\d{1,6})\s*元', affirmative):
        values['deposit_amount'].add(int(amount))
    values['address'].update(addresses)
    found = {key: next(iter(items)) for key, items in values.items() if len(items) == 1}
    conflicts = [key for key, items in values.items() if len(items) > 1]
    return AttributeEvidence(candidate_id=listing.listing_id, status='ok' if found or conflicts else 'missing',
                             source=listing.source_platform, source_url=listing.source_url,
                             raw=text[:1200], expires_at=time.time() + 3600,
                             queried_fields=['room_type', 'deposit_months', 'deposit_amount', 'payment_months', 'address'],
                             conflicts=conflicts, message='来源发布信息，条款需向发布方确认', **found)


class DetailsClient:
    def __init__(self, *, transport=None, respect_robots=True, interval=1.0, max_bytes=262144):
        self.transport = transport
        self.respect_robots = respect_robots
        self.interval = interval
        self.max_bytes = max_bytes
        self.calls = 0
        self._last_call = 0.0
        self._robots: dict[str, RobotFileParser] = {}

    def _read(self, client, url, platform, control):
        for _ in range(3):
            if not _permitted(url, platform):
                raise ValueError('来源链接或跳转不在允许范围')
            control.wait(max(0.0, self.interval - (time.monotonic() - self._last_call)))
            control.charge_request('detail_http')
            self.calls += 1
            self._last_call = time.monotonic()
            with client.stream('GET', url, timeout=control.remaining_timeout(6)) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.headers.get('location', ''))
                    continue
                if response.status_code == 404 and urlsplit(url).path == '/robots.txt':
                    return ''
                if response.status_code != 200:
                    raise ValueError('来源详情不可用')
                body = bytearray()
                for chunk in response.iter_bytes():
                    control.check()
                    body.extend(chunk)
                    if len(body) > self.max_bytes:
                        raise ValueError('来源响应超过大小限制')
                control.check()
                return body.decode(response.encoding or 'utf-8', errors='replace')
        raise ValueError('来源跳转次数超过限制')

    def fetch(self, listing: Listing, control: SearchControl) -> AttributeEvidence:
        control.check()
        missing = dict(candidate_id=listing.listing_id, source=listing.source_platform,
                       source_url=listing.source_url, expires_at=time.time() + 60)
        if not _permitted(listing.source_url, listing.source_platform):
            return AttributeEvidence(**missing, status='unavailable', message='来源链接不在允许范围')
        try:
            with httpx.Client(transport=self.transport, follow_redirects=False, trust_env=False,
                              headers={'User-Agent': 'RentAgent/0.1'}) as client:
                origin = 'https://' + urlsplit(listing.source_url).netloc
                if self.respect_robots:
                    if origin not in self._robots:
                        parser = RobotFileParser(origin + '/robots.txt')
                        parser.parse(self._read(client, origin + '/robots.txt', listing.source_platform, control).splitlines())
                        self._robots[origin] = parser
                    if not self._robots[origin].can_fetch('RentAgent', listing.source_url):
                        return AttributeEvidence(**missing, status='unavailable', message='来源robots规则不允许读取详情')
                html = self._read(client, listing.source_url, listing.source_platform, control)
            if detect_block(html):
                return AttributeEvidence(**missing, status='unavailable', message='来源要求验证或限制访问')
            return extract_attributes(listing, html)
        except httpx.HTTPError:
            return AttributeEvidence(**missing, status='failed', message='来源详情请求失败或超时')
        except ValueError as exc:
            return AttributeEvidence(**missing, status='unavailable', message=str(exc))
