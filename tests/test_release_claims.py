import pytest

from libreevolve.release_claims import ReleaseClaim


def test_fictional_ready_declaration():
    claim = ReleaseClaim('Fictional license', 'confirmed', 'independently_reproduced')
    assert claim.parity_claim_declared_ready


@pytest.mark.parametrize('rights,evidence', [
    ('unknown', 'independently_reproduced'), ('denied', 'independently_reproduced'),
    ('confirmed', 'observed'), ('confirmed', 'unobserved'),
])
def test_incomplete_declarations_are_not_ready(rights, evidence):
    assert not ReleaseClaim('Fictional license', rights, evidence).parity_claim_declared_ready


@pytest.mark.parametrize('license_statement,rights,evidence', [
    ('', 'confirmed', 'independently_reproduced'),
    ('Fictional', 'yes', 'independently_reproduced'),
    ('Fictional', 'confirmed', 'reproduced'),
])
def test_invalid_declarations_rejected(license_statement, rights, evidence):
    with pytest.raises(ValueError):
        ReleaseClaim(license_statement, rights, evidence)
