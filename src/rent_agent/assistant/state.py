"""SQLite-owned business snapshots, isolated by host owner and thread."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from rent_agent.models.constraints import UserConstraints
from rent_agent.models.listing import Listing
from rent_agent.models.rental import CandidateBatch, RentalSnapshot
from rent_agent.models.rental_task import RentalTaskState


class RevisionConflict(Exception):
    """A newer user request makes the operation obsolete."""


class CandidateUnavailable(Exception):
    """The requested candidate is not available in this identity scope."""


@dataclass(frozen=True)
class RentalScope:
    owner: str
    thread_id: str

    def __post_init__(self):
        for value in (self.owner, self.thread_id):
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError("Host owner and thread identity are required")


class RentalStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        if not self.path.is_absolute():
            raise ValueError("Storage path must be deployment-owned and absolute")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS rental_state (
                owner TEXT NOT NULL, thread_id TEXT NOT NULL,
                revision INTEGER NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(owner, thread_id))""")

    def _connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def _current(db, scope: RentalScope) -> RentalSnapshot:
        row = db.execute(
            "SELECT revision, payload FROM rental_state WHERE owner=? AND thread_id=?",
            (scope.owner, scope.thread_id),
        ).fetchone()
        if row is None:
            return RentalSnapshot()
        snapshot = RentalSnapshot.model_validate_json(row[1])
        if snapshot.revision != row[0]:
            raise ValueError("Stored rental revision is inconsistent")
        return snapshot

    @staticmethod
    def _save(db, scope: RentalScope, expected_revision: int, snapshot: RentalSnapshot):
        cursor = db.execute(
            """INSERT INTO rental_state(owner,thread_id,revision,payload) VALUES(?,?,?,?)
            ON CONFLICT(owner,thread_id) DO UPDATE SET revision=excluded.revision,
            payload=excluded.payload WHERE rental_state.revision=?""",
            (scope.owner, scope.thread_id, snapshot.revision,
             snapshot.model_dump_json(), expected_revision),
        )
        if cursor.rowcount != 1:
            raise RevisionConflict("Rental requirements changed; reload current state")

    @staticmethod
    def _check_revision(snapshot: RentalSnapshot, expected_revision: int):
        if type(expected_revision) is not int or expected_revision != snapshot.revision:
            raise RevisionConflict("Rental requirements changed; reload current state")

    def load(self, scope: RentalScope) -> RentalSnapshot:
        with closing(self._connect()) as db:
            return self._current(db, scope)

    def save_task(
        self, scope: RentalScope, expected_revision: int, task: RentalTaskState,
        candidates: list[Listing] | None = None,
    ) -> RentalSnapshot:
        """CAS every task mutation, including evidence, so concurrent results cannot win late."""
        task = RentalTaskState.model_validate(task.model_dump())
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            snapshot = self._current(db, scope)
            self._check_revision(snapshot, expected_revision)
            updated = snapshot.model_copy(deep=True, update={
                'revision': snapshot.revision + 1, 'task': task,
                'candidates': list({item.listing_id: item for item in candidates}.values())[:300]
                if candidates is not None else snapshot.candidates,
            })
            self._save(db, scope, expected_revision, updated)
            return updated

    def save_comparison(self, scope, expected_revision, comparison):
        from rent_agent.models.imported import ImportedComparison
        comparison = ImportedComparison.model_validate(comparison.model_dump())
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            snapshot = self._current(db, scope)
            self._check_revision(snapshot, expected_revision)
            updated = snapshot.model_copy(deep=True, update={
                'revision': snapshot.revision + 1, 'comparison': comparison,
                'active_mode': 'user_comparison'})
            self._save(db, scope, expected_revision, updated)
            return updated

    def patch_comparison(self, scope, mutate):
        """Apply a conditional mutation to the latest active workspace in one transaction."""
        from rent_agent.models.imported import ImportedComparison

        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            snapshot = self._current(db, scope)
            if snapshot.active_mode != 'user_comparison' or snapshot.comparison is None:
                return snapshot
            if not mutate(snapshot.comparison):
                return snapshot
            validated = ImportedComparison.model_validate(snapshot.comparison.model_dump())
            updated = snapshot.model_copy(update={'comparison': validated, 'revision': snapshot.revision + 1})
            self._save(db, scope, snapshot.revision, updated)
            return updated

    def activate_search(self, scope, expected_revision):
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            snapshot = self._current(db, scope)
            self._check_revision(snapshot, expected_revision)
            updated = snapshot.model_copy(update={'revision': snapshot.revision + 1, 'active_mode': 'search'})
            self._save(db, scope, expected_revision, updated)
            return updated

    def update_requirements(
        self, scope: RentalScope, expected_revision: int, query: UserConstraints
    ) -> RentalSnapshot:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._current(db, scope)
            self._check_revision(snapshot, expected_revision)
            previous = snapshot.requirements
            same_geography = previous is not None and (
                previous.city, previous.district
            ) == (query.city, query.district)
            updated = RentalSnapshot(
                revision=snapshot.revision + 1, requirements=query,
                candidates=snapshot.candidates if same_geography else [],
                batch=snapshot.batch if same_geography else None,
                comparison=snapshot.comparison,
            )
            self._save(db, scope, expected_revision, updated)
            return updated

    def save_pending(self, scope: RentalScope, expected_revision: int, pending: dict) -> RentalSnapshot:
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            snapshot = self._current(db, scope)
            self._check_revision(snapshot, expected_revision)
            if snapshot.requirements is not None:
                raise RevisionConflict('Completed requirements cannot become partial')
            updated = snapshot.model_copy(update={'revision': snapshot.revision + 1, 'pending': pending})
            self._save(db, scope, expected_revision, updated)
            return updated

    def save_batch(
        self, scope: RentalScope, expected_revision: int, batch: CandidateBatch
    ) -> RentalSnapshot:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._current(db, scope)
            self._check_revision(snapshot, expected_revision)
            if snapshot.requirements is None or batch.query != snapshot.requirements:
                raise RevisionConflict("Candidate query differs from current requirements")
            candidates = list({item.listing_id: item for item in batch.listings}.values())[:300]
            bounded = batch.model_copy(update={"listings": candidates}, deep=True)
            updated = RentalSnapshot(
                revision=snapshot.revision, requirements=snapshot.requirements,
                candidates=candidates, batch=bounded,
                comparison=snapshot.comparison,
            )
            self._save(db, scope, expected_revision, updated)
            return updated

    def read_candidates(self, scope: RentalScope, ids: list[str]) -> list[Listing]:
        return self.read_selection(scope, ids)[1]

    def read_selection(
        self, scope: RentalScope, ids: list[str]
    ) -> tuple[RentalSnapshot, list[Listing]]:
        snapshot = self.load(scope)
        available = {item.listing_id: item for item in snapshot.candidates}
        if any(not isinstance(item, str) or item not in available for item in ids):
            raise CandidateUnavailable("Candidate unavailable in this conversation")
        if len(ids) != len(set(ids)):
            raise CandidateUnavailable("Choose distinct candidates")
        return snapshot, [available[item] for item in ids]
