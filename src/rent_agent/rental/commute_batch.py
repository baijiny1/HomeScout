"""Bounded route queries for one imported comparison tool call."""
import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from threading import BoundedSemaphore, Lock
from weakref import WeakValueDictionary

from rent_agent.models.evidence import RouteEvidence
from rent_agent.models.execution import SearchBudgetExceeded, SearchCancelled, SearchDeadlineExceeded
from rent_agent.rental.maps import MapBudgetExceeded, MapTimeout, MapUnavailable

MAX_IN_FLIGHT = 2


def _gap(key, attempt, message):
    candidate, origin, destination, mode, departure = key[:5]
    return RouteEvidence(candidate_id=candidate, origin_ref=origin, destination_ref=destination,
                         mode=mode, departure=departure, status='unavailable', attempt=attempt,
                         message=message, expires_at=0 if attempt == 'not_started' else time.time() + 60)


_slot_groups = WeakValueDictionary()
_slot_lock = Lock()


def physical_slots(scope_key):
    with _slot_lock:
        slots = _slot_groups.get(scope_key)
        if slots is None:
            slots = BoundedSemaphore(MAX_IN_FLIGHT)
            _slot_groups[scope_key] = slots
        return slots


def query_routes(maps, task, keys, control, charge_route, checkpoint, *, slots=None):
    work = {key: (task.locations[key[0]], task.destination, task.routes.get(key[0])) for key in keys}

    def save(outcomes):
        checkpoint([(route, count) for _, route, count in outcomes])

    query_route_work(maps, work, control, charge_route, save, slots=slots)


def query_route_work(maps, work, control, charge_route, checkpoint, *, slots=None):
    """Only the coordinator checkpoints. Workers may outlive the tool deadline."""
    queue = deque(work)
    active = {}
    sent = Counter()
    claimed_elsewhere = set()
    gate = Lock()
    closed = False
    budget_exhausted = False
    pool = ThreadPoolExecutor(max_workers=MAX_IN_FLIGHT)

    def fetch(key):
        candidate, _, _, mode, departure = key[:5]
        origin, destination, previous = work[key]

        def charge(kind):
            with gate:
                if closed:
                    raise SearchCancelled('通勤批次已结束')
                with control.write_guard():
                    control.check()
                    if charge_route is None:
                        control.charge_request(kind)
                    elif not charge_route(key, previous):
                        claimed_elsewhere.add(key)
                        raise _RouteAlreadyClaimed
                    sent[key] += 1

        try:
            route = maps.route(candidate, origin, destination, mode, departure,
                               replace(control, request_guard=charge))
        except (SearchBudgetExceeded, MapBudgetExceeded):
            return time.monotonic(), None, 'budget'
        except (MapTimeout, SearchDeadlineExceeded):
            return time.monotonic(), None, 'timeout'
        except _RouteAlreadyClaimed:
            return time.monotonic(), None, 'claimed'
        except SearchCancelled:
            raise
        except Exception as exc:
            # Keep one adapter failure local. Only adapter-sanitized messages are user-visible.
            detail = str(exc) if isinstance(exc, MapUnavailable) else '地图服务返回异常'
            if sent[key]:
                route = _gap(key, 'failed', f'路线查询失败：{detail}')
            else:
                route = _gap(key, 'not_started', f'尚未开始：{detail}')
        return time.monotonic(), route, None

    def stopped(key, reason):
        if sent[key]:
            if reason == 'timeout':
                return _gap(key, 'timed_out', '已发出地图请求，路线查询超时')
            return _gap(key, 'failed', '已发出地图请求，后续请求预算已用尽')
        why = '请求预算用尽' if reason == 'budget' else '到达截止时间'
        gap = _gap(key, 'not_started', why + '，尚未开始')
        prior = work[key][2]
        if (prior and prior.status != 'ok'
                and (prior.candidate_id, prior.origin_ref, prior.destination_ref, prior.mode, prior.departure) == key[:5]):
            # An unsent retry must not shorten the prior attempt's retry window.
            gap.status, gap.expires_at = prior.status, prior.expires_at
        return gap

    def fill_slots():
        while queue and len(active) < MAX_IN_FLIGHT and not budget_exhausted:
            if control.cancel_event and control.cancel_event.is_set():
                raise SearchCancelled('通勤查询已取消')
            if control.deadline is not None and time.monotonic() >= control.deadline:
                break
            if slots is not None and not slots.acquire(blocking=False):
                break
            key = queue.popleft()
            future = pool.submit(fetch, key)
            if slots is not None:
                # The HTTP worker can outlive this batch and must retain its physical seat.
                future.add_done_callback(lambda _: slots.release())
            active[future] = key

    try:
        fill_slots()
        while queue or active:
            if control.cancel_event and control.cancel_event.is_set():
                raise SearchCancelled('通勤查询已取消')
            expired = control.deadline is not None and time.monotonic() >= control.deadline

            # Poll for host cancellation even when the transport ignores its timeout.
            timeout = .05
            if control.deadline is not None:
                timeout = max(0, min(timeout, control.deadline - time.monotonic()))
            done = wait(active, timeout=timeout, return_when=FIRST_COMPLETED).done if active else ()
            if not active and queue and not expired and not budget_exhausted:
                time.sleep(min(.02, timeout))
            outcomes = []
            for future in done:
                key = active.pop(future)
                finished, route, reason = future.result()
                if reason == 'claimed':
                    continue
                if control.deadline is not None and finished >= control.deadline:
                    reason = 'timeout'
                if reason == 'budget':
                    budget_exhausted = True
                outcomes.append((key, stopped(key, reason) if reason else route, sent[key]))
            fill_slots()
            if outcomes:
                checkpoint(outcomes)
            if expired or (budget_exhausted and not active):
                with gate:
                    closed = True
                    outstanding = [(key, stopped(key, 'timeout'), sent[key]) for key in active.values()
                                   if key not in claimed_elsewhere]
                    why = 'budget' if budget_exhausted else 'timeout'
                    outstanding.extend((key, stopped(key, why), 0) for key in queue)
                if outstanding:
                    checkpoint(outstanding)
                break
    finally:
        with gate:
            closed = True
        pool.shutdown(wait=False, cancel_futures=True)


class _RouteAlreadyClaimed(Exception):
    pass
