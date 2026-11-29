"""Framework-independent cooperative cancellation and request budgets."""
from __future__ import annotations

import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from threading import Event
from typing import Callable


class SearchStopped(Exception):
    reason: str


class SearchCancelled(SearchStopped):
    reason = "cancelled"


class SearchDeadlineExceeded(SearchStopped):
    reason = "time_budget"


class SearchBudgetExceeded(Exception):
    """A bounded external request allowance is exhausted; completed facts may commit."""


@dataclass
class SearchControl:
    deadline: float | None = None
    cancel_event: Event | None = None
    commit_lock: object | None = None
    request_guard: Callable[[str], None] | None = None

    def child(self, deadline: float) -> SearchControl:
        return SearchControl(deadline=min(deadline, self.deadline) if self.deadline is not None else deadline,
                             cancel_event=self.cancel_event, commit_lock=self.commit_lock,
                             request_guard=self.request_guard)

    def charge_request(self, kind: str):
        self.check()
        if self.request_guard is not None:
            self.request_guard(kind)

    @contextmanager
    def write_guard(self):
        """Linearize cancellation and a short state commit; allow completed deadline samples."""
        with self.commit_lock if self.commit_lock is not None else nullcontext():
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise SearchCancelled("Cancelled work cannot commit")
            yield

    def check(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise SearchCancelled("Search cancelled")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise SearchDeadlineExceeded("Search time budget exhausted")

    def remaining_timeout(self, default: float) -> float:
        self.check()
        if self.deadline is None:
            return default
        return max(0.001, min(default, self.deadline - time.monotonic()))

    def wait(self, seconds: float) -> None:
        self.check()
        if seconds > 0:
            interval = self.remaining_timeout(seconds)
            if self.cancel_event is not None:
                self.cancel_event.wait(interval)
            else:
                time.sleep(interval)
        self.check()
