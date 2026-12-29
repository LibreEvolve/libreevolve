"""Identity checks for multi-seed ablation results."""
from __future__ import annotations

import copy

import pytest

from libreevolve.problems.benchmarks import ablation_results as res
from libreevolve.problems.benchmarks import ablation_exhibits as exhibits
from libreevolve.tools import ablation_runner as ar
from tests import _ablation_fixtures as fx

MATRIX = "matrix_tensor_decomposition"
KISSING = "kissing_number_sphere_packing"


def _record(report=None, target="target"):
    return res.build_ablation_results([
        res.ResultSource(target, MATRIX, report if report is not None else fx.runner_report())
    ])


def _codes(record):
    return {problem.code for problem in res.validate_ablation_results(record).issues}


@pytest.mark.parametrize("seeds", [[1, 1, 2], [True, 2, 3], [1.0, 2, 3]])
def test_builder_requires_distinct_integer_source_seeds(seeds):
    report = fx.runner_report()
    report["budget_verification"]["seeds"] = seeds
    with pytest.raises(res.AblationResultsError, match="malformed budget_verification"):
        _record(report)


def test_builder_reports_unhashable_target_as_typed_error():
    with pytest.raises(res.AblationResultsError, match="target_id must be a string"):
        res.build_ablation_results([res.ResultSource([], MATRIX, fx.runner_report())])


@pytest.mark.parametrize("seed", [True, 1.0, 99])
def test_receipts_with_boolean_float_or_undeclared_seeds_stay_visible_and_unscored(seed):
    report = fx.runner_report()
    report["runs"][0]["seed"] = seed
    record = _record(report)
    receipt = record["runs"][0]
    assert receipt["status"] == ar.STATUS_INVALID
    assert receipt["invalid_reason"] == res.REASON_RECEIPT_UNEXPECTED
    assert receipt["best_public_score"] is None
    assert not any(row["target_id"] == "target" and row["variant_id"] == receipt["variant_id"]
                   and type(row["seed"]) is int and row["seed"] == seed for row in record["records"])
    assert res.validate_ablation_results(record).ok


def test_duplicate_completed_receipt_identities_are_invalid_and_unscored():
    report = fx.runner_report()
    duplicate = copy.deepcopy(report["runs"][0])
    report["runs"].append(duplicate)
    record = _record(report)
    matches = [run for run in record["runs"] if run["runner_arm"] == duplicate["arm"]
               and type(run["seed"]) is int and run["seed"] == duplicate["seed"]]
    assert len(matches) == 2
    assert all(run["status"] == ar.STATUS_INVALID for run in matches)
    assert all(run["invalid_reason"] == res.REASON_RECEIPT_UNEXPECTED for run in matches)
    assert not any(row["variant_id"] == matches[0]["variant_id"] and row["seed"] == matches[0]["seed"]
                   for row in record["records"])
    assert res.validate_ablation_results(record).ok


def test_rejected_receipts_remove_affected_comparisons_only():
    report = fx.runner_report()
    # A supplied seed baseline does not depend on the rejected receipt.
    report["seed_public_score_source"] = "supplied"
    report["runs"].append(copy.deepcopy(report["runs"][0]))
    record = _record(report)
    comparisons = record["comparisons"]["target"]
    assert "vs_full_system" not in comparisons
    assert "full_system" not in comparisons["vs_no_evolution"]
    assert "full_system" not in comparisons["vs_seed"]
    unaffected = comparisons["vs_no_evolution"]["small_base_llm_only"]
    assert unaffected["paired_seeds"] == [1, 2, 3]
    assert unaffected["excluded"] == []
    assert unaffected["n"] == 3
    assert comparisons["vs_seed"]["no_evolution"]["n"] == 3
    assert res.validate_ablation_results(record).ok


def test_rejected_receipt_removes_comparisons_using_derived_seed():
    report = fx.runner_report()
    report["runs"][0]["evaluations_used"] += 1
    record = _record(report)
    assert "vs_seed" not in record["comparisons"]["target"]
    assert "vs_full_system" not in record["comparisons"]["target"]
    assert res.validate_ablation_results(record).ok


def test_evidence_is_recomputed_after_all_genuine_receipts_are_rejected():
    report = fx.runner_report(offline=False)
    report["runs"].extend(copy.deepcopy(report["runs"]))
    record = _record(report)
    source = record["sources"][0]
    for evidence in (source, record["evidence"]):
        assert evidence["offline_fixture"] is False
        assert evidence["genuine_model_run"] is False
        assert evidence["live_model_verified"] is False
        assert evidence["evidence_label"] == ar.EVIDENCE_NO_RESPONSE
    assert len(source["label_downgrades"]) == 3
    assert all(run["status"] == ar.STATUS_INVALID and not run["genuine_model_run"]
               for run in record["runs"])
    assert res.validate_ablation_results(record).ok


@pytest.mark.parametrize("claimed_live", [False, True])
def test_rejecting_silent_duplicate_never_upgrades_live_verification(claimed_live):
    def silence_one(run):
        if run.arm == "full" and run.seed == 1:
            run.provider_responses = 0

    report = fx.runner_report(offline=False, mutate=silence_one)
    assert report["live_model_verified"] is False
    report["live_model_verified"] = claimed_live
    report["runs"].append(copy.deepcopy(report["runs"][0]))
    record = _record(report)
    assert all(evidence["live_model_verified"] is False
               for evidence in (record["sources"][0], record["evidence"]))
    assert record["evidence"]["genuine_model_run"] is True
    assert sum(run["status"] == ar.STATUS_INVALID for run in record["runs"]) == 2
    if claimed_live:
        assert any("live_model_verified" in note for note in record["sources"][0]["label_downgrades"])
    assert res.validate_ablation_results(record).ok
    _, manifest = exhibits.build_figure8_exhibits(record)
    assert manifest["evidence"]["live_model_verified"] is False
    assert manifest["evidence_warning"] is True


def test_false_source_verification_is_not_upgraded_when_all_runs_are_genuine():
    report = fx.runner_report(offline=False)
    report["live_model_verified"] = False
    record = _record(report)
    assert record["sources"][0]["live_model_verified"] is False
    assert record["evidence"]["live_model_verified"] is False
    assert res.validate_ablation_results(record).ok


def test_saved_validation_checks_declared_seed_and_duplicate_completed_identity():
    record = _record()
    completed = next(run for run in record["runs"] if run["status"] == ar.STATUS_COMPLETED)
    record["runs"].append(copy.deepcopy(completed))
    record["records"].append(copy.deepcopy(record["records"][0]))
    codes = _codes(record)
    assert "duplicate_completed_run" in codes
    assert "duplicate_record" in codes

    clean = _record()
    first = next(run for run in clean["runs"] if run["status"] == ar.STATUS_COMPLETED)
    first["seed"] = True
    assert "invalid_run_seed" in _codes(clean)


@pytest.mark.parametrize("where", ["run_variant", "run_seed", "row_variant", "row_seed", "row_fraction"])
def test_unhashable_saved_identity_values_return_validation_issues(where):
    record = _record()
    if where.startswith("run_"):
        run = next(item for item in record["runs"] if item["status"] == ar.STATUS_COMPLETED)
        run["variant_id" if where == "run_variant" else "seed"] = []
    else:
        row = record["records"][0]
        field = {"row_variant": "variant_id", "row_seed": "seed", "row_fraction": "budget_fraction"}[where]
        row[field] = []
    validation = res.validate_ablation_results(record)
    assert not validation.ok
    assert validation.issues


def test_unhashable_saved_evidence_label_returns_validation_issue():
    record = _record()
    record["sources"][0]["offline_fixture"] = []
    validation = res.validate_ablation_results(record)
    assert not validation.ok
    assert "mixed_evidence_sources" in {problem.code for problem in validation.issues}


def test_legitimate_seed_reuse_across_targets_and_variants_is_allowed():
    record = res.build_ablation_results([
        res.ResultSource("matrix", MATRIX, fx.runner_report()),
        res.ResultSource("kissing", KISSING, fx.runner_report()),
    ])
    assert res.validate_ablation_results(record).ok
    assert any(row["seed"] == 1 and row["target_id"] == "matrix" for row in record["records"])
    assert any(row["seed"] == 1 and row["target_id"] == "kissing" for row in record["records"])
    assert len({row["variant_id"] for row in record["records"] if row["seed"] == 1}) > 1


def test_near_duplicate_fraction_is_rejected_even_with_rebuilt_summaries():
    record = _record()
    row = next(row for row in record["records"] if row["budget_fraction"] == 0.25)
    record["records"].append({**row, "budget_fraction": 0.2500000001})
    record["curve_summaries"] = res.curve_summaries(record["records"])
    assert "invalid_budget_fraction" in _codes(record)


def test_fraction_identity_is_exact_in_summaries_and_declarations():
    record = _record()
    record["curve_summaries"][0]["budget_fraction"] += 1e-10
    record["budget_fractions"][-1] = True
    assert {"curve_summary_identity_mismatch", "invalid_budget_fractions"} <= _codes(record)


def test_failed_attempt_keeps_evidence_alongside_duplicate_completions():
    report = fx.runner_report(offline=False)
    first = report["runs"][0]
    report["runs"].extend([dict(first), dict(first, status=ar.STATUS_FAILED)])
    record = _record(report)
    matches = [run for run in record["runs"] if run["runner_arm"] == first["arm"]
               and run["seed"] == first["seed"]]
    assert [run["status"] for run in matches] == [ar.STATUS_INVALID, ar.STATUS_INVALID, ar.STATUS_FAILED]
    assert [run["genuine_model_run"] for run in matches] == [False, False, True]
    assert all(run["best_public_score"] is None for run in matches)
    assert not any(row["variant_id"] == matches[0]["variant_id"] and row["seed"] == first["seed"]
                   for row in record["records"])
    assert res.validate_ablation_results(record).ok


@pytest.mark.parametrize("section, code", [("runs", "invalid_run_identity"), ("records", "invalid_record_identity")])
def test_unhashable_saved_target_returns_validation_issue(section, code):
    record = _record()
    record[section][0]["target_id"] = []
    assert code in _codes(record)


def test_moved_completion_removes_stale_pairs_and_supplied_seed_counts():
    report = fx.runner_report()
    report["seed_public_score_source"] = "supplied"
    moved = next(run for run in report["runs"] if run["arm"] == "full" and run["seed"] == 1)
    moved["arm"] = "no_meta_prompt"
    record = _record(report)
    assert sum(run["status"] == ar.STATUS_INVALID for run in record["runs"]) == 2
    comparisons = record["comparisons"]["target"]
    assert "vs_full_system" not in comparisons
    assert "full_system" not in comparisons["vs_no_evolution"]
    assert "full_system" not in comparisons["vs_seed"]
    assert comparisons["vs_no_evolution"]["small_base_llm_only"]["n"] == 3
    assert comparisons["vs_seed"]["no_evolution"]["n"] == 3
    assert res.validate_ablation_results(record).ok


@pytest.mark.parametrize("table", ["vs_full_system", "vs_no_evolution", "vs_seed"])
def test_saved_comparisons_require_scored_completions(table):
    def remove_score(run):
        if run.arm == "full" and run.seed == 1:
            run.best_public_score = None
            run.best_so_far = [None] * run.evaluations_used

    report = fx.runner_report(mutate=remove_score)
    # The unscored run prevents deriving a baseline. Supply the fixture's initial score.
    report["seed_public_score_source"] = "supplied"
    report["seed_public_score"] = 0.25
    report["comparisons"]["vs_seed"] = {
        "full": ar.summarize([run["best_public_score"] - 0.25 for run in report["runs"]
                              if run["arm"] == "full" and run["best_public_score"] is not None])
    }
    record = res.build_ablation_results([
        res.ResultSource("matrix", MATRIX, report),
        res.ResultSource("kissing", KISSING, fx.runner_report()),
    ])
    comparisons = record["comparisons"]
    assert comparisons["matrix"]["vs_full_system"]["no_evolution"]["paired_seeds"] == [2, 3]
    assert comparisons["matrix"]["vs_seed"]["full_system"]["n"] == 2
    assert res.validate_ablation_results(record).ok
    comparisons["matrix"][table] = comparisons["kissing"][table]
    assert "unsupported_comparison" in _codes(record)


def _unequal_spend_report():
    def spend_less(run):
        if run.arm == "full" and run.seed == 1:
            run.llm_calls_used -= 1
            run.provider_attempts_used -= 1
            run.provider_responses -= 1

    return fx.runner_report(mutate=spend_less)


def test_unequal_spend_exclusion_preserves_supported_pairs():
    record = _record(_unequal_spend_report())
    summary = record["comparisons"]["target"]["vs_full_system"]["no_evolution"]
    assert summary["paired_seeds"] == [2, 3]
    assert summary["excluded"] == [{"seed": 1, "reason": ar.REASON_UNEQUAL_ACTUAL_SPEND}]
    assert res.validate_ablation_results(record).ok


@pytest.mark.parametrize("field", ["excluded", "paired_evaluation_use"])
@pytest.mark.parametrize("seed", [True, 1.0])
def test_nested_comparison_seeds_require_integers(field, seed):
    report = _unequal_spend_report() if field == "excluded" else fx.runner_report()
    record = _record(report)
    saved = record["comparisons"]["target"]["vs_full_system"]["no_evolution"]
    assert saved[field][0]["seed"] == 1
    saved[field][0]["seed"] = seed
    assert "unsupported_comparison" in _codes(record)

    report["comparisons"]["vs_full"]["no_evolution"][field][0]["seed"] = seed
    assert "no_evolution" not in _record(report)["comparisons"]["target"]["vs_full_system"]


@pytest.mark.parametrize("pairs, count", [
    ([1, 1, 2], 3), ([True, 2, 3], 3), ([[], 2, 3], 3), ([1, 2, 99], 3), ([1, 2, 3], 2),
])
def test_invalid_saved_pair_identities_and_counts_are_omitted(pairs, count):
    report = fx.runner_report()
    report["comparisons"]["vs_full"]["no_evolution"].update(paired_seeds=pairs, n=count)
    table = _record(report)["comparisons"]["target"]["vs_full_system"]
    assert "no_evolution" not in table
    assert table["small_base_llm_only"]["n"] == 3


def test_replacement_at_same_seed_invalidates_old_statistics():
    report = fx.runner_report()
    report["seed_public_score_source"] = "supplied"
    old = _record(report)["comparisons"]["target"]
    for run in report["runs"]:
        if run["seed"] == 1:
            if run["arm"] == "full":
                run["arm"] = "no_meta_prompt"
            elif run["arm"] == "small_llm_only":
                run["arm"] = "full"

    record = _record(report)
    tables = record["comparisons"]["target"]
    assert res.validate_ablation_results(record).ok
    assert tables["vs_seed"]["no_evolution"] == old["vs_seed"]["no_evolution"]
    for table, variant in [("vs_full_system", "no_evolution"),
                           ("vs_no_evolution", "full_system"), ("vs_seed", "full_system")]:
        entries = tables.setdefault(table, {})
        assert variant not in entries
        entries[variant] = old[table][variant]
        assert "unsupported_comparison" in _codes(record)
        del entries[variant]

    # A summary recomputed from all three retained pairs is still supported.
    corrected = dict(old["vs_full_system"]["no_evolution"])
    corrected.update(ar.summarize([-0.125, -0.375, -0.375]))
    report["comparisons"]["vs_full"]["no_evolution"] = corrected
    rebuilt = _record(report)
    assert rebuilt["comparisons"]["target"]["vs_full_system"]["no_evolution"] == corrected
    assert res.validate_ablation_results(rebuilt).ok


@pytest.mark.parametrize("field", ["llm_calls_used", "provider_attempts_used"])
def test_old_pairs_require_equal_provider_spend(field):
    report = fx.runner_report()
    record = _record(report)
    report["runs"][0][field] -= 1
    assert "vs_full_system" not in _record(report)["comparisons"]["target"]
    record["runs"][0][field] -= 1
    assert "unsupported_comparison" in _codes(record)


@pytest.mark.parametrize("field", ["std", "ci95_low", "ci95_high"])
def test_comparison_statistics_checked_independently_of_mean(field):
    report = fx.runner_report()
    record = _record(report)
    report["comparisons"]["vs_full"]["no_evolution"][field] += 1
    assert "no_evolution" not in _record(report)["comparisons"]["target"]["vs_full_system"]
    record["comparisons"]["target"]["vs_full_system"]["no_evolution"][field] += 1
    assert "unsupported_comparison" in _codes(record)


def test_seed_differences_use_supplied_target_baseline():
    report = fx.runner_report()
    report["seed_public_score_source"] = "supplied"
    report["seed_public_score"] = 0.5
    assert "vs_seed" not in _record(report)["comparisons"]["target"]
    expected = ar.summarize([run["best_public_score"] - 0.5 for run in report["runs"]
                             if run["arm"] == "full"])
    report["comparisons"]["vs_seed"]["full"] = expected
    record = _record(report)
    assert record["comparisons"]["target"]["vs_seed"] == {"full_system": expected}
    assert res.validate_ablation_results(record).ok
    record["sources"][0]["seed_public_score"] = 0.25
    assert "unsupported_comparison" in _codes(record)


def test_saved_spend_must_be_an_integer_even_when_numerically_equal():
    record = _record()
    record["runs"][0]["llm_calls_used"] = float(fx.MAX_CALLS)
    assert "invalid_run_spend" in _codes(record)


@pytest.mark.parametrize("bad", [True, 1.0])
def test_curve_sample_count_requires_an_integer(monkeypatch, bad):
    monkeypatch.setattr(fx, "SEEDS", (1,))
    record = _record()
    summary = record["curve_summaries"][0]
    assert summary["n"] == bad
    summary["n"] = bad
    assert "curve_summary_identity_mismatch" in _codes(record)


def test_pair_evaluation_usage_is_checked_separately_from_provider_spend():
    def extra_attempt(run):
        if run.arm == "full" and run.seed == 1:
            run.evaluator_subprocess_attempts_used = 2

    report = fx.runner_report(mutate=extra_attempt)
    record = _record(report)
    summary = record["comparisons"]["target"]["vs_full_system"]["no_evolution"]
    assert summary["paired_seeds"] == [1, 2, 3]
    assert res.validate_ablation_results(record).ok
    summary["paired_evaluation_use"][0]["baseline"]["evaluator_subprocess_attempts_used"] = 0
    assert "unsupported_comparison" in _codes(record)


def _original_v1(report=None):
    def extra_attempt(run):
        if run.arm == "full":
            run.evaluator_subprocess_attempts_used = 2

    record = _record(report if report is not None else fx.runner_report(mutate=extra_attempt))
    # The original writer saved these values only indirectly in comparisons.
    del record["sources"][0]["seed_public_score"]
    for run in record["runs"]:
        del run["evaluator_subprocess_attempts_used"]
    return record


@pytest.mark.parametrize("field", ar._EVALUATION_FIELDS)
@pytest.mark.parametrize("bad", [-1, False, 0.0, None])
def test_matching_bad_evaluation_counts_do_not_validate(field, bad):
    record = _record()
    receipt = next(run for run in record["runs"] if run["variant_id"] == "full_system"
                   and run["seed"] == 1)
    receipt[field] = bad
    # Keep one comparison and make all its accounting agree with the edited receipt.
    summary = record["comparisons"]["target"]["vs_full_system"]["no_evolution"]
    record["comparisons"]["target"] = {"vs_full_system": {"no_evolution": summary}}
    pair = summary["paired_evaluation_use"][0]
    assert pair["seed"] == receipt["seed"]
    pair["baseline"][field] = bad
    if field == "evaluations_used":
        pair["evaluations_equal"] = False
        summary["pairs_with_unequal_evaluations"] = 1
    assert "invalid_run_evaluations" in _codes(record)
    record["comparisons"].clear()
    assert "invalid_run_evaluations" in _codes(record)


@pytest.mark.parametrize("original, field", [
    (False, "evaluator_subprocess_attempts_used"),
    (True, "evaluation_cache_hits"),
    (True, "evaluations_used"),
])
def test_missing_evaluation_counts_on_scored_runs(original, field):
    record = _original_v1() if original else _record()
    record["comparisons"].clear()
    del record["runs"][0][field]
    assert "invalid_run_evaluations" in _codes(record)


@pytest.mark.parametrize("side", ["arm", "baseline"])
@pytest.mark.parametrize("field, bad", [
    ("evaluations_used", float(fx.MAX_EVALS)),
    ("evaluation_cache_hits", False),
    ("evaluator_subprocess_attempts_used", 0.0),
])
def test_paired_counts_require_integers_even_when_numerically_equal(side, field, bad):
    report = fx.runner_report()
    for record in (_record(report), _original_v1(report)):
        pair = record["comparisons"]["target"]["vs_full_system"]["no_evolution"]["paired_evaluation_use"][0]
        assert pair[side][field] == bad
        pair[side][field] = bad
        assert "unsupported_comparison" in _codes(record)

    report["comparisons"]["vs_full"]["no_evolution"]["paired_evaluation_use"][0][side][field] = bad
    assert "no_evolution" not in _record(report)["comparisons"]["target"]["vs_full_system"]


@pytest.mark.parametrize("field, bad", [("pairs_with_unequal_evaluations", False), ("evaluations_equal", 1)])
def test_pair_equality_flag_and_count_have_distinct_types(field, bad):
    record = _record()
    summary = record["comparisons"]["target"]["vs_full_system"]["no_evolution"]
    entry = summary if field in summary else summary["paired_evaluation_use"][0]
    assert entry[field] == bad
    entry[field] = bad
    assert "unsupported_comparison" in _codes(record)


def _check_saved_issue(record, tmp_path, code):
    path = res.write_ablation_results(record, tmp_path / "results.json")
    loaded = res.load_ablation_results(path)
    assert code in _codes(loaded)
    with pytest.raises(exhibits.AblationExhibitError, match=code):
        exhibits.build_figure8_exhibits(loaded)


@pytest.mark.parametrize("bad", [pytest.param(10**400, id="oversized"), True, "0.5"])
def test_invalid_receipt_score_without_comparisons(tmp_path, bad):
    record = _record()
    record["comparisons"].clear()
    record["runs"][0]["best_public_score"] = bad
    _check_saved_issue(record, tmp_path, "invalid_run_score")


@pytest.mark.parametrize("field", ["mean", "std", "ci95_low", "ci95_high"])
def test_original_v1_oversized_statistic(tmp_path, field):
    record = _original_v1()
    record["comparisons"]["target"]["vs_seed"]["full_system"][field] = 10**400
    _check_saved_issue(record, tmp_path, "unsupported_comparison")


@pytest.mark.parametrize("section, field, code", [
    ("sources", "seed_public_score", "invalid_seed_score"),
    ("records", "score", "invalid_score"),
    ("curve_summaries", "mean_score", "curve_summary_value_mismatch"),
])
def test_oversized_saved_score(tmp_path, section, field, code):
    record = _record()
    record[section][0][field] = -(10**400)
    _check_saved_issue(record, tmp_path, code)


def test_oversized_runner_score_rejects_receipt_and_affected_comparisons():
    report = fx.runner_report()
    report["runs"][0]["best_public_score"] = 10**400
    record = _record(report)
    run = record["runs"][0]
    assert run["invalid_reason"] == res.REASON_RECEIPT_CURVE
    assert run["best_public_score"] is None
    assert "vs_seed" not in record["comparisons"]["target"]
    assert res.validate_ablation_results(record).ok


def test_large_integer_evaluation_limit_preserves_fraction_counts():
    report = fx.runner_report()
    report["budget_verification"]["max_evaluations"] = 10**400
    record = _record(report)
    assert all(row["consumed_budget"]["consumed"] == fx.MAX_EVALS for row in record["records"])
    assert res.validate_ablation_results(record).ok


def test_original_v1_results_render_figure8(tmp_path):
    original = _original_v1()
    tables = original["comparisons"]["target"]
    assert tables["vs_seed"]["full_system"]["n"] == 3
    pair = tables["vs_full_system"]["no_evolution"]["paired_evaluation_use"][0]
    assert pair["baseline"]["evaluator_subprocess_attempts_used"] == 2
    path = res.write_ablation_results(original, tmp_path / "results.json")
    loaded = res.load_ablation_results(path)
    manifest = exhibits.write_figure8_exhibits(loaded, tmp_path)
    assert exhibits.verify_exhibit_artifacts(manifest, tmp_path)["ok"]
    assert loaded == original


@pytest.mark.parametrize("start, finals", [
    (100000000.0, [100000000.1] * 3),
    (0.1, [100000000.1, 100000000.2, 100000001.4]),
    (0.0, [100000000.0, 100000000.00000001]),
    (float(10**18), [10**18 + 34, 10**18 + 65, 10**18 + 65]),
])
def test_original_v1_large_scores_render_figure8(tmp_path, monkeypatch, start, finals):
    monkeypatch.setattr(fx, "SEEDS", tuple(range(1, len(finals) + 1)))

    def large_scores(run):
        run.best_public_score = finals[run.seed - 1]
        run.best_so_far = [start] * (fx.MAX_EVALS - 1) + [run.best_public_score]

    original = _original_v1(fx.runner_report(mutate=large_scores))
    summary = original["comparisons"]["target"]["vs_seed"]["full_system"]
    assert summary == ar.summarize([score - start for score in finals])
    manifest = exhibits.write_figure8_exhibits(original, tmp_path)
    assert exhibits.verify_exhibit_artifacts(manifest, tmp_path)["ok"]
    for field in ("mean", "std", "ci95_low", "ci95_high"):
        saved = summary[field]
        summary[field] += 0.001
        assert "unsupported_comparison" in _codes(original), field
        summary[field] = saved

    # Even a narrow interval must agree with the saved standard deviation.
    if summary["std"] > 0:
        summary["ci95_low"] = summary["ci95_high"] = summary["mean"]
        assert "unsupported_comparison" in _codes(original)


@pytest.mark.parametrize("edit", ["collapsed", "narrowed", "endpoint"])
def test_original_v1_large_float_interval_requires_reproducible_gains(tmp_path, monkeypatch, edit):
    monkeypatch.setattr(fx, "SEEDS", (1, 2))
    scores = [1e18, 1e18 + 512]

    def large_scores(run):
        run.best_public_score = scores[run.seed - 1]
        run.best_so_far = [0.0] * (fx.MAX_EVALS - 1) + [run.best_public_score]

    original = _original_v1(fx.runner_report(arms=("full",), mutate=large_scores))
    table = original["comparisons"]["target"]["vs_seed"]
    saved = table["full_system"]
    assert saved == ar.summarize(scores)
    assert saved["ci95_low"] < saved["ci95_high"]
    assert res.validate_ablation_results(original).ok

    if edit == "endpoint":
        saved["ci95_high"] += 128
    else:
        radius = 0 if edit == "collapsed" else 128
        table["full_system"] = ar.summarize([saved["mean"] - radius, saved["mean"] + radius])
    assert "unsupported_comparison" in _codes(original)
    with pytest.raises(exhibits.AblationExhibitError, match="unsupported_comparison"):
        exhibits.write_figure8_exhibits(original, tmp_path)


def test_original_v1_float_variants_need_the_same_rounding_baseline(monkeypatch):
    monkeypatch.setattr(fx, "SEEDS", (1, 2))
    scores = [1e18, 1e18 + 128]

    def adjacent_scores(run):
        run.best_public_score = scores[run.seed - 1]
        run.best_so_far = [0.0] * (fx.MAX_EVALS - 1) + [run.best_public_score]

    original = _original_v1(fx.runner_report(mutate=adjacent_scores))
    table = original["comparisons"]["target"]["vs_seed"]
    # Subtracting 64 rounds both gains to the same float. Either summary is
    # possible in isolation, but identical scores must agree across variants.
    collapsed = ar.summarize([score - 64.0 for score in scores])
    assert collapsed["mean"] == table["full_system"]["mean"]
    assert collapsed["std"] == 0 < table["full_system"]["std"]
    table["full_system"] = collapsed
    assert "unsupported_comparison" in _codes(original)
    for variant in table:
        table[variant] = collapsed
    assert res.validate_ablation_results(original).ok


def test_original_v1_tiny_gains_at_decimal_rounding_boundary():
    baseline = -9.4e-13
    scores = [0.0, 5e-13, 1e-12]

    def tiny_scores(run):
        run.best_public_score = scores[run.seed - 1]
        run.best_so_far = [baseline] * (fx.MAX_EVALS - 1) + [run.best_public_score]

    original = _original_v1(fx.runner_report(arms=("full",), mutate=tiny_scores))
    summary = original["comparisons"]["target"]["vs_seed"]["full_system"]
    assert summary == ar.summarize([score - baseline for score in scores])
    assert summary["std"] == 1e-12
    assert res.validate_ablation_results(original).ok
    summary["std"] = 2e-12
    assert "unsupported_comparison" in _codes(original)


@pytest.mark.parametrize("baseline", [10**18, 10**18 + 17])
def test_original_v1_integer_gains_render_figure8(tmp_path, monkeypatch, baseline):
    monkeypatch.setattr(fx, "SEEDS", (1, 2))

    def integer_scores(run):
        offset = 0 if run.arm == "full" else 10
        run.best_public_score = baseline + offset + run.seed
        run.best_so_far = [0] * (fx.MAX_EVALS - 1) + [run.best_public_score]

    report = fx.runner_report(mutate=integer_scores, seed_public_score=baseline)
    original = _original_v1(report)
    path = res.write_ablation_results(original, tmp_path / "results.json")
    loaded = res.load_ablation_results(path)
    table = loaded["comparisons"]["target"]["vs_seed"]
    assert table["full_system"] == ar.summarize([1, 2])
    assert table["no_evolution"] == ar.summarize([11, 12])
    manifest = exhibits.write_figure8_exhibits(loaded, tmp_path)
    assert exhibits.verify_exhibit_artifacts(manifest, tmp_path)["ok"]

    for field in ("mean", "std", "ci95_low", "ci95_high"):
        table["full_system"][field] += 0.001
        assert "unsupported_comparison" in _codes(loaded), field
        table["full_system"] = ar.summarize([1, 2])

    # Internally consistent statistics, but the implied baseline is off by one.
    table["full_system"] = ar.summarize([2, 3])
    assert "unsupported_comparison" in _codes(loaded)


@pytest.mark.parametrize("scale", [1, 2**40])
def test_original_v1_rounded_integer_mean_renders_figure8(tmp_path, monkeypatch, scale):
    monkeypatch.setattr(fx, "SEEDS", (1, 2))
    baseline = 10**18 * scale
    gains = [2**53 * scale, (2**53 + 98) * scale]

    def integer_scores(run):
        run.best_public_score = baseline + gains[run.seed - 1]
        run.best_so_far = [0] * (fx.MAX_EVALS - 1) + [run.best_public_score]

    original = _original_v1(fx.runner_report(mutate=integer_scores, seed_public_score=baseline))
    path = res.write_ablation_results(original, tmp_path / "results.json")
    loaded = res.load_ablation_results(path)
    table = loaded["comparisons"]["target"]["vs_seed"]
    assert table["full_system"]["mean"] == (2**53 + 48) * scale
    assert res.validate_ablation_results(loaded).ok
    manifest = exhibits.write_figure8_exhibits(loaded, tmp_path)
    assert exhibits.verify_exhibit_artifacts(manifest, tmp_path)["ok"]

    # The same rounded mean also occurs for a different standard deviation.
    other = ar.summarize([gain - scale for gain in gains])
    assert other["mean"] == table["full_system"]["mean"]
    assert other["std"] != table["full_system"]["std"]
    table["full_system"] = other
    assert "unsupported_comparison" in _codes(loaded)


def test_original_v1_integer_search_handles_extreme_finite_scores(monkeypatch):
    monkeypatch.setattr(fx, "SEEDS", (1,))
    baseline = 10**308

    def integer_score(run):
        run.best_public_score = baseline + 1
        run.best_so_far = [0] * (fx.MAX_EVALS - 1) + [run.best_public_score]

    original = _original_v1(fx.runner_report(mutate=integer_score, seed_public_score=baseline))
    assert res.validate_ablation_results(original).ok
    original["comparisons"]["target"]["vs_seed"]["full_system"]["mean"] = 2
    assert "unsupported_comparison" in _codes(original)


def test_original_v1_integer_baseline_with_mixed_score_types(monkeypatch):
    monkeypatch.setattr(fx, "SEEDS", (1, 2))
    baseline = 10**18 + 17

    def mixed_scores(run):
        run.best_public_score = baseline + 1 if run.seed == 1 else float(baseline + 128)
        run.best_so_far = [0] * (fx.MAX_EVALS - 1) + [run.best_public_score]

    original = _original_v1(fx.runner_report(mutate=mixed_scores, seed_public_score=baseline))
    table = original["comparisons"]["target"]["vs_seed"]
    assert table["full_system"] == ar.summarize([1, 128])
    assert res.validate_ablation_results(original).ok
    table["full_system"] = ar.summarize([2, 128])
    assert "unsupported_comparison" in _codes(original)


def test_original_v1_common_baseline_with_nearly_cancelling_gains(monkeypatch):
    monkeypatch.setattr(fx, "SEEDS", (1, 2))
    baseline = 50000000.0

    def mixed_scores(run):
        run.best_public_score = [100000000.1, 0.1][run.seed - 1] if run.arm == "full" else baseline
        run.best_so_far = [0.0] * (fx.MAX_EVALS - 1) + [run.best_public_score]

    report = fx.runner_report(mutate=mixed_scores, seed_public_score=baseline)
    original = _original_v1(report)
    table = original["comparisons"]["target"]["vs_seed"]
    assert table["full_system"]["mean"] == pytest.approx(0.1)
    assert table["no_evolution"]["mean"] == 0.0
    assert res.validate_ablation_results(original).ok
    table["no_evolution"] = ar.summarize([0.001, 0.001])
    assert "unsupported_comparison" in _codes(original)


@pytest.mark.parametrize("edit", ["mean", "std", "usage", "attempts", "conflict", "partial"])
def test_original_v1_still_checks_available_comparison_evidence(edit):
    record = _original_v1()
    tables = record["comparisons"]["target"]
    usage = tables["vs_full_system"]["no_evolution"]["paired_evaluation_use"][0]
    if edit in ("mean", "std"):
        tables["vs_seed"]["full_system"][edit] += 1
    elif edit == "usage":
        usage["arm"]["evaluations_used"] += 1
    elif edit == "conflict":
        usage["baseline"]["evaluator_subprocess_attempts_used"] += 1
    elif edit == "attempts":
        usage["baseline"]["evaluator_subprocess_attempts_used"] = -1
    else:
        record["sources"][0]["seed_public_score"] = None
    assert "unsupported_comparison" in _codes(record)
