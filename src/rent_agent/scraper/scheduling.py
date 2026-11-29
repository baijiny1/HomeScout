"""Pure sequential budget policy; no Agent dependency or worker pool."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class SchedulingPolicy:
    strategy: Literal['legacy_serial', 'budgeted_serial'] = 'legacy_serial'

    def __post_init__(self):
        if self.strategy not in ('legacy_serial', 'budgeted_serial'):
            raise ValueError('Unknown source scheduling strategy')


def source_deadline(*, now: float, parent_deadline: float, remaining_sources: int,
                    policy: SchedulingPolicy) -> float:
    if remaining_sources < 1:
        raise ValueError('remaining_sources must be positive')
    if policy.strategy == 'legacy_serial':
        return parent_deadline
    return min(parent_deadline, now + max(0.0, parent_deadline - now) / remaining_sources)
