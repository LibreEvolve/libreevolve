"""Offline tests for the adaptive operator-family selector (#365, Part 1)."""

from __future__ import annotations

import copy
import dataclasses
import itertools
import json
from types import SimpleNamespace

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.mutation_mode_selection import select_mutation_mode
from libreevolve.core.mutation_operators import (
    CrossoverFallbackReason,
    CrossoverPolicy,
    SemanticCrossoverSampler,
)
from libreevolve.core.operator_selector import (
    OPERATOR_SELECTOR_STATE_SCHEMA,
    OPERATOR_TELEMETRY_SCHEMA,
    OperatorCounts,
    OperatorFamily,
    OperatorOutcome,
    OperatorSelector,
    OperatorSelectorConfigError,
    OperatorSelectorError,
    OperatorSelectorPolicy,
    OperatorSelectorStateError,
    OperatorTelemetryRecord,
)
from libreevolve.population.program import Program

D, F, B, X, T = (
    OperatorFamily.DIFF,
    OperatorFamily.FULL,
    OperatorFamily.BLOCK_TARGETED,
    OperatorFamily.CROSSOVER,
    OperatorFamily.TOPOLOGY,
)
SMALL = CandidateWorkspace.from_code("x = 1\n")
LARGE = CandidateWorkspace(
    files={"main.py": "x = 1\n" * 100, "helper.py": "y = 2\n"},
    primary_file="main.py",
)
BLOCKS = CandidateWorkspace.from_code(
    "# EVOLVE-BLOCK-START\na = 1\n# EVOLVE-BLOCK-END\n"
    "# EVOLVE-BLOCK-START\nb = 2\n# EVOLVE-BLOCK-END\n"
)


def _settings(**overrides):
    values = {
        "mutation_mode": "adaptive",
        "adaptive_mutation_full_max_chars": 200,
        "adaptive_mutation_full_max_files": 1,
        "adaptive_mutation_full_max_evolve_blocks": 1,
        "adaptive_mutation_task_preference": "auto",
        "adaptive_mutation_failure_switch_count": 2,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _adaptive(**overrides) -> OperatorSelectorPolicy:
    values = {"strategy": "adaptive", "exploration_bps": 0, "seed": 7}
    values.update(overrides)
    return OperatorSelectorPolicy(**values)


def _failure(parent, mode, error="search_text_not_found"):
    return {"parent_id": parent, "mutation_mode": mode, "diff_error": error}


# Counters -----------------------------------------------------------------


def test_counters_track_each_outcome_per_scope_with_bps_rates():
    selector = OperatorSelector(_adaptive())
    outcomes = [
        OperatorOutcome.PARSE_FAILURE,
        OperatorOutcome.APPLICATION_FAILURE,
        OperatorOutcome.INVALID_EVALUATION,
        OperatorOutcome.VALID_NO_IMPROVEMENT,
        OperatorOutcome.IMPROVEMENT,
    ]
    for outcome in outcomes:
        selection = selector.select(_settings(mutation_mode="diff"), LARGE, "p1", lineage_id="L", phase="early")
        # Cold start keeps the static pick; later picks depend on scores, so
        # record against whatever was effective.
        selector.record_outcome(selection, outcome)
    totals = OperatorCounts()
    for op in OperatorFamily:
        counts = selector.counts(op)
        assert counts == selector.counts(op, parent_id="p1")
        assert counts == selector.counts(op, lineage_id="L")
        assert counts == selector.counts(op, phase="early")
        for name in OperatorCounts.FIELDS:
            setattr(totals, name, getattr(totals, name) + getattr(counts, name))
    assert totals.to_record() == {
        "attempts": 5,
        "parse_failures": 1,
        "application_failures": 1,
        "invalid_evaluations": 1,
        "valid_evaluations": 2,
        "improvements": 1,
        "reward_bps_total": 2_500 + 10_000,
    }
    assert totals.rates_bps() == {
        "parse_success_rate_bps": 8_000,
        "application_success_rate_bps": 7_500,
        "valid_evaluation_rate_bps": 4_000,
        "improvement_rate_bps": 2_000,
        "mean_reward_bps": 2_500,
    }
    assert OperatorCounts().rates_bps()["mean_reward_bps"] is None
    assert selector.counts(D, parent_id="unknown") == OperatorCounts()


def test_record_outcome_returns_versioned_telemetry_and_rejects_replays():
    selector = OperatorSelector()
    selection = selector.select(_settings(mutation_mode="full"), SMALL, "p")
    record = selector.record_outcome(selection, "improvement")
    assert record.selected_operator is F and record.effective_operator is F
    assert record.operator_reward == 10_000
    payload = record.to_record()
    assert payload["schema"] == OPERATOR_TELEMETRY_SCHEMA
    assert {"selected_operator", "effective_operator", "operator_reward"} <= set(payload)
    assert OperatorTelemetryRecord.from_record(json.loads(json.dumps(payload))) == record
    with pytest.raises(OperatorSelectorError, match="not pending"):
        selector.record_outcome(selection, "improvement")
    with pytest.raises(OperatorSelectorError, match="unknown operator outcome"):
        selector.record_outcome(selector.select(_settings(), SMALL, "p"), "great")


def test_discarded_selection_is_not_counted():
    selector = OperatorSelector()
    selection = selector.select(_settings(), SMALL, "p")
    selector.discard(selection)
    with pytest.raises(OperatorSelectorError):
        selector.record_outcome(selection, "improvement")
    assert selector.counts(F).attempts == 0


@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda r: r.update(schema="libreevolve.operator_telemetry.v0"), "schema_mismatch"),
        (lambda r: r.update(operator_reward=10_001), "malformed"),
        (lambda r: r.update(outcome="great"), "malformed"),
        (lambda r: r.update(effective_operator="mystery"), "malformed"),
        (lambda r: r.pop("phase"), "malformed"),
    ],
)
def test_telemetry_record_rejects_corrupt_payloads(mutate, reason):
    selector = OperatorSelector()
    record = selector.record_outcome(selector.select(_settings(), SMALL, "p"), "parse_failure").to_record()
    mutate(record)
    with pytest.raises(OperatorSelectorStateError) as excinfo:
        OperatorTelemetryRecord.from_record(record)
    assert excinfo.value.reason == reason


# Diff-failure switch --------------------------------------------------------


def _force(selector, settings, parent, op, outcome, **kwargs):
    """Record ``outcome`` as if ``op`` had been the effective operator."""
    selection = selector.select(settings, LARGE, parent, **kwargs)
    forced = dataclasses.replace(selection, effective_operator=op)
    selector._pending[selection.selection_index] = forced
    return selector.record_outcome(forced, outcome)


@pytest.mark.parametrize("threshold", [1, 2, 3])
@pytest.mark.parametrize("fallback", [F, B])
def test_parent_switches_from_diff_after_threshold_failures(threshold, fallback):
    selector = OperatorSelector(
        _adaptive(
            operators=(D, F, B),
            diff_failure_switch_threshold=threshold,
            diff_failure_fallback=fallback,
            min_scope_attempts=1,
        )
    )
    settings = _settings(mutation_mode="diff")
    # Make diff the best global scorer, on other parents.
    for parent in ("a", "b", "c"):
        _force(selector, settings, parent, D, OperatorOutcome.IMPROVEMENT)
    for op in (F, B):
        _force(selector, settings, f"warm-{op.value}", op, OperatorOutcome.INVALID_EVALUATION)
    for i in range(threshold):
        selection = selector.select(settings, LARGE, "p", lineage_id=f"fresh-{i}", phase=f"fresh-{i}")
        assert selection.stats_scope == "global"
        assert selection.effective_operator is D
        selector.record_outcome(
            selection,
            OperatorOutcome.PARSE_FAILURE if i % 2 else OperatorOutcome.APPLICATION_FAILURE,
        )
    assert selector.counts(D, parent_id="p").format_failures == threshold
    selection = selector.select(settings, LARGE, "p", lineage_id="fresh-z", phase="fresh-z")
    assert selection.selected_operator is D
    assert selection.effective_operator is fallback
    assert selection.effective_reason == "parent_diff_failure_threshold_switch"
    assert selection.mutation_mode == ("full" if fallback is F else None)
    # A different parent is unaffected by p's diff failures.
    other = selector.select(settings, LARGE, "other", lineage_id="fresh-o", phase="fresh-o")
    assert other.effective_operator is D


def test_valid_outcomes_do_not_count_towards_the_diff_switch():
    selector = OperatorSelector(_adaptive(diff_failure_switch_threshold=1, min_scope_attempts=1))
    settings = _settings(mutation_mode="diff")
    _force(selector, settings, "p", D, OperatorOutcome.INVALID_EVALUATION)
    _force(selector, settings, "p", D, OperatorOutcome.VALID_NO_IMPROVEMENT)
    assert selector.counts(D, parent_id="p").format_failures == 0


# Deterministic selection ----------------------------------------------------


def _run_sequence(seed: int, steps: int = 40) -> list[tuple[str, str, str]]:
    selector = OperatorSelector(
        _adaptive(operators=(D, F, B, T), exploration_bps=3_000, seed=seed, min_scope_attempts=2)
    )
    outcomes = list(OperatorOutcome)
    trace = []
    for step in range(steps):
        selection = selector.select(
            _settings(), SMALL if step % 3 else LARGE, f"p{step % 4}",
            lineage_id=f"L{step % 2}", phase="early" if step < 20 else "late",
        )
        trace.append((selection.selected_operator.value, selection.effective_operator.value, selection.selection_reason))
        selector.record_outcome(selection, outcomes[(step * 7 + seed) % len(outcomes)])
    return trace


def test_selection_is_deterministic_under_a_seed():
    assert _run_sequence(11) == _run_sequence(11)
    reasons = {reason for _, _, reason in _run_sequence(11)}
    assert {"cold_start_static_heuristic", "untried_in_scope"} <= reasons
    assert reasons & {"exploration", "highest_mean_reward"}
    traces = {tuple(_run_sequence(seed)) for seed in range(6)}
    assert len(traces) > 1


def test_highest_mean_reward_wins_without_exploration():
    selector = OperatorSelector(_adaptive(min_scope_attempts=1))
    settings = _settings(mutation_mode="diff")
    for op, outcome in ((D, OperatorOutcome.VALID_NO_IMPROVEMENT), (F, OperatorOutcome.IMPROVEMENT)):
        _force(selector, settings, "q", op, outcome)
    selection = selector.select(settings, LARGE, "q2")
    assert selection.selection_reason == "highest_mean_reward"
    assert selection.selected_operator is F
    assert selection.scores_bps == {"diff": 2_500, "full": 10_000}


def test_lineage_scope_is_used_once_it_has_enough_attempts():
    selector = OperatorSelector(_adaptive(min_scope_attempts=2))
    settings = _settings(mutation_mode="diff")
    for op, lineage, outcome in (
        (D, "L1", OperatorOutcome.IMPROVEMENT),
        (F, "L1", OperatorOutcome.INVALID_EVALUATION),
        (D, "L2", OperatorOutcome.INVALID_EVALUATION),
        (F, "L2", OperatorOutcome.IMPROVEMENT),
    ):
        _force(selector, settings, f"{lineage}-{op.value}", op, outcome, lineage_id=lineage)
    first = selector.select(settings, LARGE, "n1", lineage_id="L1")
    second = selector.select(settings, LARGE, "n2", lineage_id="L2")
    assert (first.stats_scope, first.selected_operator) == ("lineage", D)
    assert (second.stats_scope, second.selected_operator) == ("lineage", F)


# Equivalence with the static heuristic ---------------------------------------


_SETTING_GRID = [
    _settings(mutation_mode=mode, adaptive_mutation_task_preference=pref,
              adaptive_mutation_failure_switch_count=threshold)
    for mode, pref, threshold in itertools.product(
        ("diff", "full", "adaptive"), ("auto", "diff", "full"), (1, 2, 3)
    )
]
_FAILURE_GRID = [
    [],
    [_failure("p", "diff")],
    [_failure("p", "full"), _failure("p", "full")],
    [_failure("p", "diff"), _failure("p", "diff"), _failure("q", "full")],
    [_failure("p", "full", error="llm_mutation_failed")] * 3,
    [{"parent_id": "p", "mutation_mode_selection": {"selected_mode": "diff"}, "error": "x"}] * 3,
]


@pytest.mark.parametrize("settings", _SETTING_GRID)
def test_default_policy_reproduces_the_static_heuristic_exactly(settings):
    selector = OperatorSelector()
    assert selector.policy == OperatorSelectorPolicy()
    for workspace, failures in itertools.product((SMALL, LARGE, BLOCKS), _FAILURE_GRID):
        expected_mode, expected_record = select_mutation_mode(
            settings, workspace, "p", copy.deepcopy(failures)
        )
        selection = selector.select(settings, workspace, "p", copy.deepcopy(failures))
        assert selection.mutation_mode == expected_mode
        assert selection.selected_operator.value == expected_mode
        assert selection.effective_operator.value == expected_mode
        assert selection.mutation_mode_selection == expected_record
        assert selection.selection_reason == expected_record["selection_reason"]
        # Recorded outcomes never change the static decision.
        selector.record_outcome(selection, OperatorOutcome.PARSE_FAILURE)


def test_default_policy_matches_the_real_config_defaults():
    config = Config()
    expected_mode, expected_record = select_mutation_mode(config, LARGE, "p", [])
    selection = OperatorSelector().select(config, LARGE, "p")
    assert selection.mutation_mode == expected_mode == config.mutation_mode
    assert selection.mutation_mode_selection == expected_record


def test_static_strategy_still_rejects_unsupported_mode():
    with pytest.raises(ValueError, match="unsupported mutation_mode"):
        OperatorSelector().select(_settings(mutation_mode="crossover"), SMALL, "p")


# Crossover enabled / disabled -----------------------------------------------


def test_crossover_is_unavailable_unless_enabled():
    assert X not in OperatorSelectorPolicy(strategy="adaptive").enabled_operators
    with pytest.raises(OperatorSelectorConfigError, match="crossover_enabled"):
        OperatorSelectorPolicy(operators=(D, F, X))
    selector = OperatorSelector(_adaptive(seed=3, exploration_bps=10_000))
    seen = set()
    for step in range(60):
        selection = selector.select(_settings(), SMALL, f"p{step}", crossover_partner_available=True)
        seen.update({selection.selected_operator, selection.effective_operator})
        selector.record_outcome(selection, OperatorOutcome.VALID_NO_IMPROVEMENT)
    assert X not in seen


def test_crossover_enabled_is_selected_only_with_a_partner():
    policy = _adaptive(crossover_enabled=True, seed=5, exploration_bps=10_000)
    assert policy.enabled_operators == (D, F, X)
    selector = OperatorSelector(policy)
    with_partner, without_partner = set(), []
    for step in range(80):
        partner = step % 2 == 0
        selection = selector.select(_settings(), SMALL, f"p{step}", crossover_partner_available=partner)
        if partner:
            with_partner.add(selection.effective_operator)
        else:
            without_partner.append(selection)
        selector.record_outcome(selection, OperatorOutcome.VALID_NO_IMPROVEMENT)
    assert X in with_partner
    assert all(s.effective_operator is not X for s in without_partner)
    fallbacks = [s for s in without_partner if s.selected_operator is X]
    assert fallbacks
    assert all(s.effective_reason == "crossover_partner_unavailable" for s in fallbacks)
    assert all(s.mutation_mode in {"diff", "full"} for s in fallbacks)
    assert selector.counts(X).attempts > 0


def _archive_program(pid: str, code: str, *, island: int, cell: list[int]) -> Program:
    return Program(
        id=pid,
        code=code,
        fitness=0.5,
        metadata={"archive_admission": {"island_id": island, "cell": cell, "sampling_eligible": True}},
        metrics={"score": 0.5},
        evaluation={"is_valid": True},
    )


_PRIMARY = _archive_program("primary", "def solve(xs):\n    return sorted(xs)\n", island=0, cell=[1, 1])
_PARTNER = _archive_program(
    "partner", "def solve(xs):\n    out = list(xs)\n    out.reverse()\n    return out\n",
    island=1, cell=[3, 2],
)


def _plan(probability: float, archive):
    sampler = SemanticCrossoverSampler(CrossoverPolicy.from_probability(probability), seed=4)
    return sampler.plan(_PRIMARY, archive, generation=1, proposal_index=0)


def test_crossover_plan_from_the_semantic_sampler_drives_partner_availability():
    available = _plan(1.0, [_PRIMARY, _PARTNER])
    unavailable = _plan(1.0, [_PRIMARY])
    assert available.is_crossover
    assert unavailable.reason is CrossoverFallbackReason.NO_CANDIDATES
    selector = OperatorSelector(
        _adaptive(crossover_enabled=True, exploration_bps=10_000, seed=5)
    )
    with_plan, without = set(), []
    for step in range(60):
        plan = available if step % 2 == 0 else unavailable
        selection = selector.select(_settings(), SMALL, f"p{step}", crossover_plan=plan)
        if plan.is_crossover:
            with_plan.add(selection.effective_operator)
            assert selection.crossover_fallback_reason is None
        else:
            without.append(selection)
            assert selection.crossover_fallback_reason == "no_candidate_partners"
        selector.record_outcome(selection, OperatorOutcome.VALID_NO_IMPROVEMENT)
    assert X in with_plan
    assert all(s.effective_operator is not X for s in without)
    assert any(s.effective_reason == "crossover_partner_unavailable" for s in without)
    # The typed reason survives a snapshot of a pending selection.
    selector.select(_settings(), SMALL, "pending", crossover_plan=unavailable)
    restored = OperatorSelector.restore(json.loads(json.dumps(selector.snapshot())))
    assert restored.snapshot() == selector.snapshot()


def test_crossover_plan_is_ignored_while_crossover_is_disabled():
    plan = _plan(1.0, [_PRIMARY, _PARTNER])
    for policy in (OperatorSelectorPolicy(), _adaptive(exploration_bps=10_000)):
        selector = OperatorSelector(policy)
        for step in range(20):
            selection = selector.select(_settings(), SMALL, f"p{step}", crossover_plan=plan)
            assert X not in {selection.selected_operator, selection.effective_operator}
            assert selection.crossover_fallback_reason is None
            selector.record_outcome(selection, OperatorOutcome.VALID_NO_IMPROVEMENT)
    disabled = _plan(0.0, [_PRIMARY, _PARTNER])
    assert disabled.reason is CrossoverFallbackReason.DISABLED
    selection = OperatorSelector(_adaptive(crossover_enabled=True)).select(
        _settings(), SMALL, "p", crossover_plan=disabled
    )
    assert selection.crossover_fallback_reason == "crossover_disabled"
    assert selection.effective_operator is not X


def test_crossover_plan_input_is_validated():
    selector = OperatorSelector(_adaptive(crossover_enabled=True))
    plan = _plan(1.0, [_PRIMARY, _PARTNER])
    with pytest.raises(OperatorSelectorError, match="not both"):
        selector.select(_settings(), SMALL, "p", crossover_partner_available=True, crossover_plan=plan)
    with pytest.raises(OperatorSelectorError, match="MutationPlan"):
        selector.select(_settings(), SMALL, "p", crossover_plan={"kind": "crossover"})
    with pytest.raises(OperatorSelectorError, match="bool"):
        selector.select(_settings(), SMALL, "p", crossover_partner_available=1)


def test_non_loop_operators_have_no_mutation_mode():
    selector = OperatorSelector(_adaptive(operators=(D, F, B, T), exploration_bps=10_000, seed=2))
    modes = {}
    for step in range(40):
        selection = selector.select(_settings(), SMALL, f"p{step}")
        modes[selection.effective_operator] = selection.mutation_mode
        selector.record_outcome(selection, OperatorOutcome.VALID_NO_IMPROVEMENT)
    assert modes.get(B, None) is None and modes.get(T, None) is None
    assert modes[F] == "full"


# Policy validation ----------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"strategy": "ucb"},
        {"operators": (D,)},
        {"operators": (D, F, F)},
        {"operators": (D, F, "mystery")},
        {"operators": "diff"},
        {"diff_failure_switch_threshold": 0},
        {"diff_failure_switch_threshold": True},
        {"diff_failure_fallback": T, "operators": (D, F, T)},
        {"diff_failure_fallback": B},
        {"exploration_bps": 10_001},
        {"valid_reward_bps": 6_000, "improvement_reward_bps": 5_000},
        {"max_tracked_keys": 0},
        {"seed": -1},
        {"crossover_enabled": 1},
    ],
)
def test_policy_rejects_invalid_settings(kwargs):
    with pytest.raises(OperatorSelectorConfigError):
        OperatorSelectorPolicy(**kwargs)


def test_tracked_keys_are_bounded():
    selector = OperatorSelector(_adaptive(max_tracked_keys=3))
    for step in range(6):
        selection = selector.select(_settings(), SMALL, f"p{step}", lineage_id=f"L{step}")
        selector.record_outcome(selection, OperatorOutcome.VALID_NO_IMPROVEMENT)
    snapshot = selector.snapshot()
    assert [key for key, _ in snapshot["parents"]] == ["p3", "p4", "p5"]
    assert len(snapshot["lineages"]) == 3
    assert OperatorSelector.restore(snapshot).snapshot() == snapshot


# Snapshot round trip and corrupt state ---------------------------------------


def _trained_selector() -> OperatorSelector:
    selector = OperatorSelector(
        _adaptive(operators=(D, F, B), crossover_enabled=True, exploration_bps=2_500, seed=9, min_scope_attempts=2)
    )
    outcomes = list(OperatorOutcome)
    for step in range(25):
        selection = selector.select(
            _settings(), LARGE if step % 2 else SMALL, f"p{step % 3}",
            lineage_id=f"L{step % 2}", phase="early" if step < 12 else "late",
            crossover_partner_available=step % 3 == 0,
        )
        selector.record_outcome(selection, outcomes[step % len(outcomes)])
    selector.select(_settings(), SMALL, "pending-parent")  # left pending on purpose
    return selector


def test_snapshot_round_trip_resumes_identically():
    original = _trained_selector()
    snapshot = json.loads(json.dumps(original.snapshot()))
    assert snapshot["schema"] == OPERATOR_SELECTOR_STATE_SCHEMA
    restored = OperatorSelector.restore(snapshot, original.policy)
    assert restored.snapshot() == original.snapshot()
    for step in range(15):
        args = (_settings(), SMALL, f"p{step % 3}")
        kwargs = {"lineage_id": f"L{step % 2}", "phase": "late", "crossover_partner_available": step % 2 == 0}
        a, b = original.select(*args, **kwargs), restored.select(*args, **kwargs)
        assert a.to_record() == b.to_record()
        original.record_outcome(a, "improvement")
        restored.record_outcome(b, "improvement")
    assert restored.snapshot() == original.snapshot()
    # The pending selection survives the round trip and can still be recorded.
    pending = next(s for s in restored._pending.values() if s.parent_id == "pending-parent")
    restored.record_outcome(pending, "parse_failure")


def _corrupt(path, value):
    def mutate(snapshot):
        target = snapshot
        for key in path[:-1]:
            target = target[key]
        if value is _DELETE:
            del target[path[-1]]
        else:
            target[path[-1]] = value
    return mutate


_DELETE = object()


@pytest.mark.parametrize(
    "mutate,reason",
    [
        (_corrupt(("schema",), "libreevolve.operator_selector_state.v0"), "schema_mismatch"),
        (_corrupt(("policy", "schema"), "x"), "schema_mismatch"),
        (_corrupt(("parents",), _DELETE), "malformed"),
        (_corrupt(("rng", "draws"), -1), "malformed"),
        (_corrupt(("rng", "seed"), 123), "malformed"),
        (_corrupt(("next_selection_index",), "3"), "malformed"),
        (_corrupt(("global", "diff", "attempts"), 10_000), "counter_inconsistent"),
        (_corrupt(("global", "full", "reward_bps_total"), 1), "counter_inconsistent"),
        (_corrupt(("global", "diff", "improvements"), True), "malformed"),
        (_corrupt(("global", "mystery"), {}), "malformed"),
        (_corrupt(("global", "topology"), OperatorCounts().to_record()), "policy_mismatch"),
        (_corrupt(("policy", "exploration_bps"), 20_000), "malformed"),
        (_corrupt(("pending",), "nope"), "malformed"),
        (_corrupt(("pending", 0, "selection_index"), 10_000), "counter_inconsistent"),
        (_corrupt(("pending", 0, "effective_operator"), "topology"), "policy_mismatch"),
        (_corrupt(("phases", 0), ["only-key"]), "malformed"),
        (_corrupt(("lineages", 0, 0), ""), "malformed"),
        (_corrupt(("pending", 0, "crossover_fallback_reason"), "bogus"), "malformed"),
    ],
)
def test_restore_rejects_corrupt_state_with_typed_reasons(mutate, reason):
    snapshot = json.loads(json.dumps(_trained_selector().snapshot()))
    mutate(snapshot)
    with pytest.raises(OperatorSelectorStateError) as excinfo:
        OperatorSelector.restore(snapshot)
    assert excinfo.value.reason == reason


def test_restore_rejects_duplicate_scope_keys_and_inflated_scopes():
    snapshot = json.loads(json.dumps(_trained_selector().snapshot()))
    duplicated = copy.deepcopy(snapshot)
    duplicated["parents"].append(copy.deepcopy(duplicated["parents"][0]))
    with pytest.raises(OperatorSelectorStateError) as excinfo:
        OperatorSelector.restore(duplicated)
    assert excinfo.value.reason in {"malformed", "counter_inconsistent"}
    inflated = copy.deepcopy(snapshot)
    inflated["phases"].append(["extra", copy.deepcopy(inflated["global"])])
    with pytest.raises(OperatorSelectorStateError) as excinfo:
        OperatorSelector.restore(inflated)
    assert excinfo.value.reason == "counter_inconsistent"


def test_restore_rejects_a_changed_policy_and_non_mapping_state():
    selector = _trained_selector()
    with pytest.raises(OperatorSelectorStateError) as excinfo:
        OperatorSelector.restore(selector.snapshot(), OperatorSelectorPolicy())
    assert excinfo.value.reason == "policy_mismatch"
    with pytest.raises(OperatorSelectorStateError) as excinfo:
        OperatorSelector.restore([])
    assert excinfo.value.reason == "malformed"
    with pytest.raises(ValueError):
        OperatorSelectorStateError("bogus", "x")
