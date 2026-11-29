"""Task-scoped binding; the model cannot supply this context as tool arguments."""
from __future__ import annotations

import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Event, RLock

from rent_agent.deerflow_plugin.state import RentalScope, RentalStore
from rent_agent.models.execution import SearchBudgetExceeded, SearchCancelled


class RunLimitExceeded(SearchBudgetExceeded):
    pass


@dataclass
class RunBinding:
    run_id: str
    scope: RentalScope | None = None
    user_text: str = ""
    cancel_event: Event = field(default_factory=Event)
    lock: RLock = field(default_factory=RLock)
    tool_calls: int = 0
    searches: int = 0
    max_tool_calls: int = 8
    max_searches: int = 2
    max_map_requests: int = 20
    max_detail_requests: int = 12
    max_source_queries: int = 6
    request_counts: dict[str, int] = field(default_factory=dict)
    deadline: float | None = None
    workers: list[Event] = field(default_factory=list)
    store: RentalStore | None = None
    allowed_tool_names: set[str] = field(default_factory=set)
    import_sources: dict = field(default_factory=dict)
    bound_upload_messages: set[str] = field(default_factory=set)
    import_warnings: list[str] = field(default_factory=list)
    max_extraction_requests: int = 10
    attempted_import_sources: set[tuple[str, str]] = field(default_factory=set)
    attempted_routes: set[tuple] = field(default_factory=set)
    latest_user_message_id: str = ''
    pending_text_source_refs: set[str] = field(default_factory=set)
    dual_turn: tuple | None = None
    comparison_budget_turn: tuple | None = None
    dual_route_people: tuple | None = None

    @property
    def evidence_only(self):
        return self.dual_route_people == () or bool(re.search(r'(?:用|使用|基于|根据)已有(?:路线|证据|结果|数据).{0,8}(?:重筛|重评|比较|分析)|(?:仅|只)(?:用|使用|基于|根据).{0,6}已有(?:路线|证据|结果|数据)', self.user_text))

    @property
    def resumes_comparison(self):
        return any(
            re.match(r'^(?:请|帮我|麻烦|我想)?\s*(?:继续|接着).*?(?:比较|对比|通勤|刚才|上次)|'
                     r'^(?:请|帮我|麻烦)?\s*(?:重试|重查|重新查)(?:地图|路线|通勤)', clause.strip())
            and not re.search(r'不要|先不|暂不|如果|假设|[?？]', clause)
            for clause in re.split(r'[，,。；;\n]', self.user_text)
        )

    def can_query_route(self, key, previous):
        with self.lock:
            if self.evidence_only or key in self.attempted_routes:
                return False
            if previous is None or previous.expires_at <= time.time():
                return True
            saved_key = (previous.candidate_id, previous.origin_ref, previous.destination_ref,
                         previous.mode, previous.departure)
            if saved_key != key[:5]:
                return True
            return previous.status == 'ok' or (previous.status == 'unavailable' and self.resumes_comparison)

    def charge_route(self, key, previous):
        with self.lock:
            if not self.can_query_route(key, previous):
                return False
            self.charge_request('map_http')
            self.attempted_routes.add(key)
            return True

    def worker_event(self):
        with self.lock:
            event = Event()
            if self.cancel_event.is_set():
                event.set()
            self.workers.append(event)
            return event

    def release_worker(self, event):
        with self.lock:
            if event in self.workers:
                self.workers.remove(event)

    def charge(self, *, search: bool = False):
        with self.lock:
            if self.cancel_event.is_set():
                raise SearchCancelled("Run cancelled")
            if self.tool_calls >= self.max_tool_calls:
                raise RunLimitExceeded("本次任务已达到租房工具调用上限")
            self.tool_calls += 1
            if search:
                if self.searches >= self.max_searches:
                    raise RunLimitExceeded("本次任务已达到搜索次数上限，请使用已有数据或询问用户")
                self.searches += 1

    def cancel(self):
        with self.lock:
            self.cancel_event.set()
            for worker in self.workers:
                worker.set()

    def charge_request(self, kind: str):
        with self.lock:
            if self.cancel_event.is_set():
                raise SearchCancelled('Run cancelled')
            if self.evidence_only:
                raise RunLimitExceeded('本轮用户要求仅复用已有证据，未发送新的外部请求')
            limits = {'map_http': self.max_map_requests, 'detail_http': self.max_detail_requests,
                      'source_queries': self.max_source_queries, 'extraction': self.max_extraction_requests}
            if kind not in limits or self.request_counts.get(kind, 0) >= limits[kind]:
                raise RunLimitExceeded('本轮对应外部请求预算已用尽，请使用已有证据或报告未完成项')
            self.request_counts[kind] = self.request_counts.get(kind, 0) + 1


_binding: ContextVar[RunBinding | None] = ContextVar("rental_run_binding", default=None)


@contextmanager
def bind_run(binding: RunBinding):
    token = _binding.set(binding)
    try:
        yield binding
    finally:
        _binding.reset(token)


def current_binding() -> RunBinding | None:
    return _binding.get()
