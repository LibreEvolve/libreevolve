"""Inert declarations for release claims; no rights or results are verified here."""
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class ReleaseClaim:
    license_statement: str
    rights_status: Literal['unknown', 'confirmed', 'denied']
    evidence_status: Literal['unobserved', 'observed', 'independently_reproduced']

    def __post_init__(self):
        if not isinstance(self.license_statement, str) or not self.license_statement.strip():
            raise ValueError('license statement required')
        if self.rights_status not in ('unknown', 'confirmed', 'denied'):
            raise ValueError('invalid rights status')
        if self.evidence_status not in ('unobserved', 'observed', 'independently_reproduced'):
            raise ValueError('invalid evidence status')

    @property
    def parity_claim_declared_ready(self) -> bool:
        """Evaluate declarations only, never legal permission or proof."""
        return self.rights_status == 'confirmed' and self.evidence_status == 'independently_reproduced'
