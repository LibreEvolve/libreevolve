"""Validity, archive retention and sampling eligibility (#325)."""

from __future__ import annotations

import pytest

from tests.population.archive_admission_scenario import (
    SCENARIO_VARIANTS,
    canonical_sha256,
    load_golden,
    redact_digests,
    run_scenario,
)

# canonical_sha256 of each unredacted scenario result on origin/main
# c87e7b62, before the separation. It pins the RNG-state digests that the
# golden JSON file shows as placeholders.
GOLDEN_SHA256 = {
    "default": "44c4fc314dfec520b6030bf35a61901896180bcdb8d9358a093260be3448be8f",  # pragma: allowlist secret
    "single_island": "7e5b8a91ba82216e8fff54800145a6d42fe0680cf6153cdaf26e99932a645bdd",  # pragma: allowlist secret
}


@pytest.mark.parametrize("variant", sorted(SCENARIO_VARIANTS))
def test_default_policy_reproduces_golden_admission_and_sampling(tmp_path, variant):
    _, observed = run_scenario(tmp_path, **SCENARIO_VARIANTS[variant])
    golden = load_golden()[variant]
    redacted = redact_digests(observed)
    assert redacted["admissions"] == golden["admissions"]
    assert redacted["archive_state"] == golden["archive_state"]
    assert redacted["parents"] == golden["parents"]
    assert redacted["inspirations"] == golden["inspirations"]
    assert redacted == golden
    assert canonical_sha256(observed) == GOLDEN_SHA256[variant]
