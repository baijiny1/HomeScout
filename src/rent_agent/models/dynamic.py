"""Open-vocabulary requirements use a closed evidence and verdict protocol."""
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class SourcePassage(BaseModel):
    source_ref: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=12000)
    kind: Literal['text', 'image', 'correction', 'collected'] = 'text'
    model_config = {'extra': 'forbid'}


class DynamicAssessment(BaseModel):
    candidate_id: str = Field(min_length=1, max_length=64)
    requirement: str = Field(min_length=1, max_length=300)
    evidence_digest: str = Field(pattern=r'^[a-f0-9]{64}$')
    state: Literal['satisfied', 'not_satisfied', 'not_evaluated']
    evidence_refs: list[str] = Field(default_factory=list, max_length=30)
    issue: Literal['none', 'missing', 'ambiguous', 'conditional', 'conflict'] = 'none'
    model_config = {'extra': 'forbid'}

    @model_validator(mode='after')
    def evidence_required(self):
        if len(self.evidence_refs) != len(set(self.evidence_refs)):
            raise ValueError('Duplicate evidence reference')
        if self.state != 'not_evaluated' and (not self.evidence_refs or self.issue != 'none'):
            raise ValueError('Definite verdict needs evidence and no unresolved issue')
        if self.state == 'not_evaluated' and self.issue == 'none':
            raise ValueError('Unknown verdict needs an explicit gap')
        return self


class StoredDynamicAssessment(DynamicAssessment):
    requirement_digest: str
