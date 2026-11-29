"""Two-person imported commute evidence, with independently versioned route attempts."""
from __future__ import annotations

import time
from threading import Lock
from uuid import uuid4

from rent_agent.models.imported import DualCommute
from rent_agent.rental.commute_batch import physical_slots, query_route_work
from rent_agent.rental.intent import IntentRejected, station_only_address


# Tokens are persisted on the comparison. Only a live coordinator owns a token.
# After a restart, unfinished tokens become eligible for another attempt.
_live_lock = Lock()
_live = {}


def attempt_status(person, candidate_id):
    with _live_lock:
        return _live.get(person.attempts.get(candidate_id))


def forget_origin(comparison, candidate_id):
    if comparison.dual_commute:
        for person in comparison.dual_commute.people.values():
            person.routes.pop(candidate_id, None)
            person.attempts.pop(candidate_id, None)


def route_inputs(comparison, person_id, candidate_id):
    candidate = comparison.candidates.get(candidate_id)
    if not candidate or not candidate.active or not comparison.dual_commute:
        return None
    address = candidate.fields.get('address')
    if address and address.status in ('stated', 'corrected') and station_only_address(str(address.value)):
        return None
    person = comparison.dual_commute.people[person_id]
    origin = comparison.task.locations.get(candidate_id)
    destination = person.destination
    if (not person.mode or person.unsupported_mode or not origin or not destination
            or not origin.confirmed or not destination.confirmed
            or origin.precision == 'district' or destination.precision == 'district'
            or not origin.valid() or not destination.valid()):
        return None
    return candidate_id, origin.ref, destination.ref, person.mode, person.departure


def evidence_key(route):
    return route.candidate_id, route.origin_ref, route.destination_ref, route.mode, route.departure


def current_route(comparison, person_id, candidate_id):
    route = comparison.dual_commute.people[person_id].routes.get(candidate_id)
    if (route and route.valid() and route.duration_seconds is not None
            and evidence_key(route) == route_inputs(comparison, person_id, candidate_id)):
        return route
    return None


def migrate_legacy(comparison, person_id):
    """Called inside the host's ownership-confirmation transaction."""
    if comparison.dual_commute is None:
        comparison.dual_commute = DualCommute()
    person = comparison.dual_commute.people[person_id]
    task = comparison.task
    legacy_anchor = task.intent.anchor_text or (task.destination.name if task.destination else '')
    if not person.anchor_text or person.anchor_text in (legacy_anchor, getattr(task.destination, 'name', None)):
        person.anchor_text = person.anchor_text or legacy_anchor
        person.destination = person.destination or task.destination
        if not person.destination and not person.location_options:
            person.location_options = list(task.location_options.get('destination', []))
    mode, limit = task.intent.get('commute_mode'), task.intent.get('commute_seconds')
    if person.mode is None and not person.unsupported_mode and mode:
        person.mode = mode.value
    if person.limit_seconds is None and limit:
        person.limit_seconds = limit.value
    person.departure = person.departure or task.departure
    for cid, route in task.routes.items():
        if (cid not in person.routes and evidence_key(route) == route_inputs(comparison, person_id, cid)
                and route.expires_at > time.time() and (route.status != 'ok' or route.duration_seconds is not None)):
            person.routes[cid] = route
            person.attempts[cid] = uuid4().hex
    task.intent.conditions = [c for c in task.intent.conditions if c.key not in ('commute_mode', 'commute_seconds')]
    task.intent.anchor_text = task.intent.departure = task.intent.departure_quote = None
    task.destination = None
    task.departure = ''
    task.routes.clear()
    task.location_options.pop('destination', None)
    comparison.dual_commute.pending_legacy_owner = False


def run_dual_routes(service, scope, snapshot, ids, control, can_query_route, charge_route, people):
    selected = ('甲', '乙') if people is None else tuple(people)
    if not selected or len(selected) != len(set(selected)) or not set(selected) <= {'甲', '乙'}:
        raise IntentRejected('请选择甲或乙的通勤路线')
    dual = snapshot.comparison.dual_commute
    if dual.pending_move_owner or dual.pending_legacy_owner:
        return snapshot
    requested = {}
    for cid in ids:
        for pid in selected:
            person = dual.people[pid]
            inputs = route_inputs(snapshot.comparison, pid, cid)
            if inputs and not current_route(snapshot.comparison, pid, cid):
                key = (*inputs, pid, person.revision)
                if can_query_route is None or can_query_route(key, person.routes.get(cid)):
                    requested[key] = person.attempts.get(cid)
    if not requested:
        return snapshot

    tokens, work = {}, {}

    def current_person(comparison, key):
        cid, pid, version = key[0], key[5], key[6]
        if not comparison.dual_commute or route_inputs(comparison, pid, cid) != key[:5]:
            return None
        person = comparison.dual_commute.people[pid]
        return person if person.revision == version else None

    def reserve(comparison):
        dual = comparison.dual_commute
        if not dual or dual.pending_move_owner or dual.pending_legacy_owner:
            return False
        for key, prior_token in requested.items():
            cid = key[0]
            person = current_person(comparison, key)
            if (not person or person.attempts.get(cid) != prior_token
                    or current_route(comparison, key[5], cid)):
                continue
            with _live_lock:
                if prior_token in _live:
                    continue
                token = uuid4().hex
                _live[token] = 'queued'
            tokens[key] = person.attempts[cid] = token
            work[key] = (comparison.task.locations[cid], person.destination, person.routes.get(cid))
        return bool(work)

    def charge(key, previous):
        allowed = False

        def claim(comparison):
            nonlocal allowed
            person = current_person(comparison, key)
            if not person or person.attempts.get(key[0]) != tokens[key]:
                return False
            control.check()
            if charge_route is not None:
                if not charge_route(key, previous):
                    return False
            else:
                control.charge_request('map_http')
            with _live_lock:
                _live[tokens[key]] = 'running'
            counts = comparison.task.counters
            counts['map_http'] = counts.get('map_http', 0) + 1
            allowed = True
            return True

        # The batch sender holds control.write_guard(); serialize against changes
        # to the person/origin in the same SQLite transaction as this claim.
        service.store.patch_comparison(scope, claim)
        return allowed

    def checkpoint(outcomes):
        def merge(comparison):
            changed = False
            for key, route, _ in outcomes:
                cid = key[0]
                person = current_person(comparison, key)
                if (not person or person.attempts.get(cid) != tokens[key]
                        or evidence_key(route) != key[:5]):
                    continue
                person.routes[cid] = route
                with _live_lock:
                    _live.pop(tokens[key], None)
                changed = True
            return changed

        with control.write_guard():
            service.store.patch_comparison(scope, merge)

    try:
        with control.write_guard():
            snapshot = service.store.patch_comparison(scope, reserve)
        if work:
            slots = physical_slots((service.store.path, scope.owner, scope.thread_id))
            query_route_work(service.maps_factory(), work, control, charge, checkpoint, slots=slots)
    finally:
        with _live_lock:
            for token in tokens.values():
                _live.pop(token, None)
    return service.store.load(scope)
