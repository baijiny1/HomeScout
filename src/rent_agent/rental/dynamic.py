"""Validate provenance of model semantic judgments; never invent new domain keys.

Source identity is checked by code. Semantic entailment is the main Agent model's
responsibility, and is tested separately from these deterministic guarantees.
"""
import hashlib
import json

from pydantic import ValidationError

from rent_agent.models.dynamic import DynamicAssessment, StoredDynamicAssessment
from rent_agent.rental.intent import IntentRejected


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':')).encode()).hexdigest()


def evidence_bundle(task, item):
    passages = [p.model_dump() for p in getattr(item, 'passages', [])]
    version = getattr(item, 'evidence_version', '')
    if getattr(item, 'origin', 'collected') != 'imported':
        details = task.attributes.get(item.listing_id)
        if details and details.valid() and details.raw:
            passages = [{'source_ref': 'details', 'text': details.raw, 'kind': 'collected'}]
            version = digest(details.model_dump())
    rows = [{'ref': digest([item.listing_id, p])[:32], **p} for p in passages]
    return {'digest': digest([item.listing_id, version, rows]), 'passages': rows}


def current_assessment(task, item, requirement):
    bundle = evidence_bundle(task, item)
    return next((row for row in task.dynamic_assessments
        if row.candidate_id == item.listing_id and row.requirement == requirement.text
        and row.requirement_digest == digest(requirement.model_dump())
        and row.evidence_digest == bundle['digest']), None)


def apply_assessments(task, candidates, proposals):
    """Validate the whole batch before applying any change; caller owns CAS/commit."""
    if not isinstance(proposals, list) or len(proposals) > 100:
        raise IntentRejected('扩展要求判定每批最多100项')
    requirements = {entry.text: entry for entry in task.intent.unsupported}
    items = {item.listing_id: item for item in candidates}
    accepted = {}
    try:
        for value in proposals:
            row = DynamicAssessment.model_validate(value)
            pair = row.candidate_id, row.requirement
            if row.candidate_id not in items or row.requirement not in requirements or pair in accepted:
                raise IntentRejected('判定必须指向当前候选和已保存的用户要求，且不能重复')
            bundle = evidence_bundle(task, items[row.candidate_id])
            refs = {p['ref'] for p in bundle['passages']}
            if row.evidence_digest != bundle['digest'] or not set(row.evidence_refs) <= refs:
                raise IntentRejected('判定引用的资料不属于该房源或资料版本已变化，请重新核验')
            accepted[pair] = StoredDynamicAssessment(**row.model_dump(),
                requirement_digest=digest(requirements[row.requirement].model_dump()))
    except (ValidationError, TypeError) as exc:
        raise IntentRejected('扩展要求判定必须有有效资料引用；缺失、歧义和冲突应保留待核验') from exc
    # Bound storage to current candidates and requirements, replacing each pair.
    task.dynamic_assessments = [row for row in task.dynamic_assessments
        if row.candidate_id in items and row.requirement in requirements
        and (row.candidate_id, row.requirement) not in accepted] + list(accepted.values())


def dynamic_decision(task, item, requirement):
    from rent_agent.rental.evaluate import ConditionDecision
    row = current_assessment(task, item, requirement)
    actual = None
    reasons = {'missing': '资料没有明确说明，需要补充', 'ambiguous': '要求或资料含义有歧义，需要确认',
        'conditional': '资料附带限制条件，尚不能确认适用', 'conflict': '资料之间存在冲突，需要核实',
        'none': '模型依据所引资料作语义判定；资料声明不等于实地核实'}
    if row and row.evidence_refs:
        actual = '；'.join(p['text'] for p in evidence_bundle(task, item)['passages']
                          if p['ref'] in row.evidence_refs)
    return ConditionDecision(key='unsupported', strength=requirement.strength,
        state=row.state if row else 'not_evaluated', expected=requirement.text, actual=actual,
        reason=reasons[row.issue] if row else '扩展要求尚无当前资料版本的判定，需要核验')


def assessment_actions(task, candidates):
    pending = [item.listing_id for item in candidates if any(
        current_assessment(task, item, requirement) is None for requirement in task.intent.unsupported)]
    return [{'tool': 'rent_compare', 'args': {'action': 'inspect', 'candidate_ids': pending[:2]},
        'reason': '根据dynamic_evidence核验扩展要求，提交assessments；缺失或歧义保留not_evaluated',
        'status': 'ready'}] if pending else []
