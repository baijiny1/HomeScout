"""AMap REST adapter. Coordinates and metrics originate here, not in tool args."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime
from threading import Lock

import httpx
from pydantic import ValidationError

from rent_agent.models.evidence import LocationEvidence, RouteEvidence
from rent_agent.models.execution import SearchControl


class MapUnavailable(ValueError):
    pass


class MapBudgetExceeded(MapUnavailable):
    pass


class MapTimeout(MapUnavailable):
    pass


class _RedactMapKey(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        record.msg = re.sub(r'([?&]key=)[^&\s"\]]+', r'\1[REDACTED]', message)
        record.args = ()
        return True


def _text(value) -> str:
    return value if isinstance(value, str) else ''


def _integer(value):
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return value if type(value) is int and value >= 0 else None


def _route_summary(mode, choice, taxi):
    """Summarize only the selected provider plan; buslines within a segment are alternatives."""
    label = {'transit': '公共交通', 'walking': '步行', 'bicycling': '骑行'}[mode]
    parts = []
    if mode == 'transit':
        segments = choice.get('segments')
        for segment in segments if isinstance(segments, list) else ():
            bus = segment.get('bus') if isinstance(segment, dict) else None
            lines = bus.get('buslines') if isinstance(bus, dict) else None
            line = lines[0] if isinstance(lines, list) and lines else None
            if not isinstance(line, dict) or not _text(line.get('name')):
                continue
            name = _text(line['name'])
            for field, verb in [('departure_stop', '上车'), ('arrival_stop', '下车')]:
                stop = line.get(field)
                if isinstance(stop, dict) and _text(stop.get('name')):
                    name += f'，{stop["name"]}{verb}'
            parts.append(name)
    else:
        steps = choice.get('steps')
        for step in steps if isinstance(steps, list) else ():
            road = _text(step.get('road_name')) if isinstance(step, dict) else ''
            if road and (not parts or road != parts[-1]):
                parts.append(road)
    if taxi:
        label += '（含打车段）'
    return (label + ('，途经' + ' → '.join(parts[:5]) if parts else ''))[:300]


class AMapClient:
    base_url = 'https://restapi.amap.com'

    def __init__(self, key: str = '', *, transport=None, interval=0.25, max_calls=20):
        self._key = key
        self.transport = transport
        self.interval = interval
        self.max_calls = max_calls
        self.calls = 0
        self._last_call = 0.0
        self._send_lock = Lock()
        for name in ('httpx', 'httpcore'):
            logger = logging.getLogger(name)
            if not any(isinstance(item, _RedactMapKey) for item in logger.filters):
                logger.addFilter(_RedactMapKey())

    def _get(self, path, params, control):
        control.check()
        if not self._key:
            raise MapUnavailable('未配置高德Web服务凭据')

        def before_send(request):
            # Admit at the HTTP dispatch boundary, after constructing the client/request.
            with self._send_lock:
                if self.calls >= self.max_calls:
                    raise MapBudgetExceeded('本批地图请求预算已用尽')
                control.wait(max(0.0, self.interval - (time.monotonic() - self._last_call)))
                timeout = control.remaining_timeout(6)
                request.extensions['timeout'] = httpx.Timeout(timeout).as_dict()
                control.charge_request('map_http')
                self.calls += 1
                self._last_call = time.monotonic()

        try:
            with httpx.Client(transport=self.transport, follow_redirects=False, trust_env=False,
                              event_hooks={'request': [before_send]}) as client:
                with client.stream('GET', self.base_url + path, params={**params, 'key': self._key}) as response:
                    if response.status_code != 200:
                        raise MapUnavailable('地图HTTP请求不可用或被限流')
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        control.check()
                        body.extend(chunk)
                        if len(body) > 512000:
                            raise MapUnavailable('地图响应超过大小限制')
            control.check()
            payload = json.loads(body)
            if not isinstance(payload, dict) or payload.get('status') != '1':
                code = str(payload.get('infocode', '')) if isinstance(payload, dict) else ''
                suffix = f'（提供方错误码{code}）' if re.fullmatch(r'\d{5}', code) else ''
                raise MapUnavailable('地图接口未成功，请检查权限、额度或参数' + suffix)
            return payload
        except httpx.TimeoutException:
            raise MapTimeout('地图请求超时') from None
        except (httpx.HTTPError, json.JSONDecodeError, UnicodeDecodeError):
            raise MapUnavailable('地图请求失败或超时') from None

    def _places(self, rows, query, *, geocode=False, stations=False):
        result = []
        if not isinstance(rows, list):
            return result
        for row in rows[:10]:
            if not isinstance(row, dict):
                continue
            kind = _text(row.get('type'))
            name = _text(row.get('formatted_address' if geocode else 'name'))
            if stations and '地铁' not in kind + name:
                continue
            raw_location = _text(row.get('location'))
            try:
                longitude, latitude = map(float, raw_location.split(','))
                level = _text(row.get('level'))
                precision = ('district' if geocode and level not in ('门牌号', '兴趣点', '建筑物', '小区')
                             else 'entrance' if stations and '出入口' in kind + name
                             else 'community' if geocode and level == '小区'
                             else 'address' if geocode else 'poi')
                ref = hashlib.sha256((str(row.get('id', '')) + name + raw_location).encode()).hexdigest()[:24]
                result.append(LocationEvidence(
                    ref=ref, query=query[:200], name=name[:200], city=_text(row.get('cityname' if not geocode else 'city')),
                    district=_text(row.get('adname' if not geocode else 'district')),
                    citycode=_text(row.get('citycode')), adcode=_text(row.get('adcode')),
                    longitude=longitude, latitude=latitude, precision=precision,
                    confirmed=stations, status='ok', source='amap',
                    source_url=self.base_url + ('/v3/geocode/geo' if geocode else '/v5/place/text'),
                    raw=(name + ' ' + _text(row.get('address')))[:1200], expires_at=time.time() + 86400,
                ))
            except (ValueError, ValidationError):
                continue
        return result[:5]

    def find(self, query: str, city: str | None, control: SearchControl) -> list[LocationEvidence]:
        if not query or len(query) > 80:
            raise MapUnavailable('地点检索词需为1至80字')
        params = {'keywords': query, 'page_size': 5, 'page_num': 1}
        if city:
            params.update(region=city, city_limit='true')
        return self._places(self._get('/v5/place/text', params, control).get('pois', []), query)

    def geocode(self, address: str, city: str | None, control: SearchControl) -> list[LocationEvidence]:
        if not address or len(address) > 200:
            raise MapUnavailable('地址长度不符合要求')
        params = {'address': address}
        if city:
            params['city'] = city
        return self._places(self._get('/v3/geocode/geo', params, control).get('geocodes', []), address, geocode=True)

    @staticmethod
    def _coord(location):
        return f'{location.longitude:.6f},{location.latitude:.6f}'

    def stations(self, origin: LocationEvidence, control: SearchControl) -> list[LocationEvidence]:
        data = self._get('/v5/place/around', {'location': self._coord(origin), 'keywords': '地铁站',
                                          'radius': 3000, 'page_size': 5, 'page_num': 1,
                                          'show_fields': 'children'}, control)
        pois = data.get('pois', [])
        rows = []
        for poi in pois if isinstance(pois, list) else []:
            if isinstance(poi, dict):
                rows.append(poi)
                for child in poi.get('children', []) if isinstance(poi.get('children'), list) else []:
                    if isinstance(child, dict):
                        rows.append({**poi, **child, 'type': _text(poi.get('type')) + _text(child.get('subtype'))})
        result = self._places(rows, '地铁站', stations=True)
        for item in result:
            item.source_url = self.base_url + '/v5/place/around'
        return sorted(result, key=lambda item: item.precision != 'entrance')[:3]

    def regions(self, origin: LocationEvidence, control: SearchControl) -> list[str]:
        """Bounded discovery, not a claimed administrative adjacency/isochrone index."""
        from rent_agent.region import is_unknown_district

        data = self._get('/v5/place/around', {'location': self._coord(origin), 'keywords': '住宅小区',
                                            'radius': 8000, 'page_size': 10, 'page_num': 1}, control)
        names = [origin.district] if origin.district else []
        for row in data.get('pois', []):
            if not isinstance(row, dict):
                continue
            district = _text(row.get('adname'))
            if (_text(row.get('cityname')).removesuffix('市') == origin.city.removesuffix('市')
                    and not is_unknown_district(district) and district not in names):
                names.append(district)
        return names[:3]

    def route(self, candidate_id: str, origin: LocationEvidence, destination: LocationEvidence,
              mode: str, departure: str, control: SearchControl) -> RouteEvidence:
        if (not origin.confirmed or not destination.confirmed or not origin.valid() or not destination.valid()
                or origin.precision == 'district' or destination.precision == 'district'):
            raise MapUnavailable('需要有效、已确认且精度足够的起终点')
        if mode not in ('transit', 'walking', 'bicycling'):
            raise MapUnavailable('当前支持公共交通、步行和骑行')
        params = {'origin': self._coord(origin), 'destination': self._coord(destination), 'show_fields': 'cost'}
        path = f'/v5/direction/{mode}'
        if mode == 'transit':
            if not origin.citycode or not destination.citycode:
                raise MapUnavailable('公交查询需要起终点citycode，不能使用adcode替代')
            path = '/v5/direction/transit/integrated'
            params.update(city1=origin.citycode, city2=destination.citycode)
            if departure:
                try:
                    when = datetime.fromisoformat(departure)
                except ValueError:
                    raise MapUnavailable('出发时点格式不正确') from None
                params.update(date=when.strftime('%Y-%m-%d'), time=when.strftime('%H:%M'))
        data = self._get(path, params, control)
        route = data.get('route')
        choices = route.get('transits' if mode == 'transit' else 'paths', []) if isinstance(route, dict) else []
        usable = []
        for choice in choices if isinstance(choices, list) else []:
            if not isinstance(choice, dict):
                continue
            cost = choice.get('cost')
            duration = _integer(cost.get('duration')) if isinstance(cost, dict) else None
            if mode == 'bicycling' and duration is None:
                # The live v5 cycling service also returns duration directly on the path.
                duration = _integer(choice.get('duration'))
            if duration is None or duration > 864000:
                continue
            segments = choice.get('segments', [])
            taxi = any(bool(segment.get('taxi')) for segment in segments if isinstance(segment, dict)) if isinstance(segments, list) else False
            usable.append((taxi, duration, choice))
        args = dict(candidate_id=candidate_id, origin_ref=origin.ref, destination_ref=destination.ref,
                    mode=mode, departure=departure, source='amap', source_url=self.base_url + path,
                    expires_at=time.time() + 1800)
        if not usable:
            return RouteEvidence(**args, status='missing', message='没有可核实的完整路线耗时')
        taxi, duration, choice = min(usable, key=lambda item: (item[0], item[1]))
        return RouteEvidence(**args, status='ok', duration_seconds=duration,
                             distance_meters=_integer(choice.get('distance')), includes_taxi=taxi,
                             summary=_route_summary(mode, choice, taxi),
                             message='按高德返回的方案总耗时估算')
