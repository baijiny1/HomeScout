"""Reusable rental capabilities, with no Agent-framework dependency."""
from __future__ import annotations

from datetime import datetime, timezone

from rent_agent.config import Settings
from rent_agent.models.constraints import UserConstraints
from rent_agent.models.execution import SearchControl
from rent_agent.models.listing import Listing
from rent_agent.models.rental import CandidateBatch
from rent_agent.models.result import Recommendation, SourceFetch
from rent_agent.pipeline.filter import hard_filter
from rent_agent.pipeline.rank import sort_and_truncate
from rent_agent.pipeline.reason import attach_reason
from rent_agent.scraper.multisource import MultiSourceScraper, normalize_platforms
from rent_agent.scraper.scheduling import SchedulingPolicy


def collect_candidates(
    query: UserConstraints,
    *,
    settings: Settings,
    control: SearchControl | None = None,
    source_fetches: dict[str, SourceFetch] | None = None,
    scheduling_policy: SchedulingPolicy | None = None,
    candidate_target: int | None = None,
) -> CandidateBatch:
    if candidate_target is not None and (type(candidate_target) is not int or not 1 <= candidate_target <= 300):
        raise ValueError('Candidate collection target must be 1..300')
    options = {'scheduling_policy': scheduling_policy} if scheduling_policy is not None else {}
    scraper = MultiSourceScraper(settings, control=control, **options)
    try:
        listings, sources, outcome = scraper.run(
            city=query.city, district=query.district, max_rent=query.max_rent,
            room=query.room, top_k=candidate_target if candidate_target is not None else query.top_k,
            platforms=normalize_platforms(settings.sources),
            injected=source_fetches, allow_empty=True,
        )
        return CandidateBatch(
            query=query, listings=listings[:300], sources=sources,
            stop_reason=outcome.stop_reason,
            captured_at=datetime.now(timezone.utc).isoformat(),
        )
    finally:
        scraper.close()


def evaluate_candidates(listings: list[Listing], query: UserConstraints) -> list[Recommendation]:
    return attach_reason(sort_and_truncate(hard_filter(listings, query), query.top_k), query)
