"""Rental operations; host adapters only supply identity, text and execution control."""
from __future__ import annotations

from rent_agent.application import collect_candidates, evaluate_candidates
from rent_agent.config import Settings
from rent_agent.deerflow_plugin.grounding import (
    NeedsClarification,
    validate_partial_patch,
    validate_user_patch,
)
from rent_agent.deerflow_plugin.state import RentalScope, RentalStore, RevisionConflict
from rent_agent.models.constraints import UserConstraints
from rent_agent.models.execution import SearchCancelled, SearchControl
from rent_agent.models.rental import RentalSnapshot
from rent_agent.pipeline.filter import district_pool, hard_filter, suggest_budget
from rent_agent.scraper.scheduling import SchedulingPolicy

LIMITATIONS = [
    "仅代表本次采样候选，不保证全区或全平台最低价；存量和价格需向来源核实。",
    "租住类型未知的房源仍需确认；押金、地铁和通勤没有可核验数据。",
]


def sample_analysis(snapshot: RentalSnapshot) -> dict:
    query = snapshot.requirements
    result = {'sample_count': len(snapshot.candidates), 'after_filter': 0, 'budget_hint': None}
    if query:
        pool = district_pool(snapshot.candidates, query.district)
        distinct = {item.fingerprint: item for item in pool
                    if not query.room or item.room_type in (query.room, 'unknown')}
        result['budget_hint'] = suggest_budget(list(distinct.values()), query)
        result['after_filter'] = len(hard_filter(snapshot.candidates, query))
    return result


class RentalService:
    def __init__(self, store: RentalStore, settings: Settings, *, scheduling_policy: SchedulingPolicy | None = None):
        self.store = store
        self.settings = settings
        self.scheduling_policy = scheduling_policy or SchedulingPolicy()

    def _result(self, snapshot: RentalSnapshot) -> dict:
        if snapshot.active_mode == 'user_comparison' and snapshot.comparison is not None:
            from rent_agent.rental.comparison import comparison_result
            return comparison_result(snapshot)
        if snapshot.task is not None:
            from rent_agent.rental.projection import task_result
            return task_result(snapshot)
        recommendations = []
        if snapshot.requirements is not None:
            for item in evaluate_candidates(snapshot.candidates, snapshot.requirements):
                row = item.model_dump()
                row["reason"] = f"月租 {item.monthly_rent} 元，不超过预算 {snapshot.requirements.max_rent} 元"
                row["room_confirmation"] = next(
                    x.room_type for x in snapshot.candidates if x.listing_id == item.listing_id
                )
                recommendations.append(row)
        status = "ok" if recommendations else "empty"
        if snapshot.batch is None:
            status = "needs_search"
        elif snapshot.batch.stop_reason == "source_failed":
            status = "unavailable"
        return {
            "status": status, "revision": snapshot.revision,
            "requirements": snapshot.requirements.model_dump() if snapshot.requirements else None,
            "pending": snapshot.pending,
            "sample_query": snapshot.batch.query.model_dump() if snapshot.batch else None,
            "sample_requires_search": bool(snapshot.batch and snapshot.requirements and (
                snapshot.requirements.max_rent > snapshot.batch.query.max_rent
                or snapshot.requirements.top_k > snapshot.batch.query.top_k
                or (snapshot.batch.query.room is not None and snapshot.requirements.room != snapshot.batch.query.room))),
            "recommendations": recommendations,
            "sources": [item.model_dump() for item in snapshot.batch.sources] if snapshot.batch else [],
            "captured_at": snapshot.batch.captured_at if snapshot.batch else None,
            "stop_reason": snapshot.batch.stop_reason if snapshot.batch else None,
            "limitations": list(LIMITATIONS),
        }

    def search(
        self, scope: RentalScope, query: UserConstraints, *, expected_revision: int,
        user_text: str, control: SearchControl,
    ) -> dict:
        control.check()
        current = self.store.load(scope)
        if current.revision != expected_revision:
            raise RevisionConflict("Reload current requirements before searching")
        verified = validate_user_patch(current.requirements, query.model_dump(), user_text=user_text, confirmed=current.pending)
        with control.write_guard():
            snapshot = self.store.update_requirements(scope, expected_revision, verified)
        batch = collect_candidates(verified, settings=self.settings, control=control,
                                   scheduling_policy=self.scheduling_policy)
        if batch.stop_reason == "cancelled" or (control.cancel_event is not None and control.cancel_event.is_set()):
            raise SearchCancelled("Cancelled collection cannot replace current candidates")
        # A completed partial sample at the deadline is useful, but a cancelled sample is not.
        with control.write_guard():
            saved = self.store.save_batch(scope, snapshot.revision, batch)
        return self._result(saved)

    def prepare_query(self, scope, patch, *, expected_revision, user_text, control):
        snapshot = self.store.load(scope)
        if snapshot.revision != expected_revision:
            raise RevisionConflict('Requirements changed')
        if snapshot.requirements is not None:
            return validate_user_patch(snapshot.requirements, patch, user_text=user_text)
        pending = validate_partial_patch(snapshot.pending, patch, user_text=user_text)
        missing = [key for key in ('city', 'district', 'max_rent') if not pending.get(key)]
        if missing:
            if pending != snapshot.pending:
                with control.write_guard():
                    self.store.save_pending(scope, expected_revision, pending)
            raise NeedsClarification(missing, '请补充缺少的条件，已经明确的条件已保存')
        return validate_user_patch(None, patch, user_text=user_text, confirmed=snapshot.pending)

    def refine(
        self, scope: RentalScope, patch: dict, *, expected_revision: int, user_text: str,
        control: SearchControl | None = None,
    ) -> dict:
        current = self.store.load(scope)
        if current.revision != expected_revision:
            raise RevisionConflict("Reload current requirements before refining")
        query = validate_user_patch(current.requirements, patch, user_text=user_text)
        with (control or SearchControl()).write_guard():
            snapshot = self.store.update_requirements(scope, expected_revision, query)
        return self._result(snapshot)

    def compare(self, scope: RentalScope, ids: list[str]) -> dict:
        if not 2 <= len(ids) <= 5:
            raise NeedsClarification(["candidate_ids"], "请选择当前会话中 2～5 套不同房源")
        snapshot, items = self.store.read_selection(scope, ids)
        return {"status": "ok", "revision": snapshot.revision,
                "items": [item.model_dump() for item in items], "limitations": list(LIMITATIONS)}

    def analyze(self, scope: RentalScope, *, expected_revision: int) -> dict:
        snapshot = self.store.load(scope)
        if snapshot.revision != expected_revision:
            raise RevisionConflict("Reload current requirements before analysis")
        result = self._result(snapshot)
        result.update(sample_analysis(snapshot))
        return result
