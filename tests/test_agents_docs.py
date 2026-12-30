"""Keep preview documentation and package declarations aligned."""

from pathlib import Path
import re
import tomllib

import yaml

from libreevolve.llm.backend_registry import builtin_backend_registry


def test_preview_scope_and_honest_limits_are_documented():
    for path in ("README.md", "AGENTS.md", "docs/alpha-quickstart.md"):
        text = " ".join(Path(path).read_text(encoding="utf-8").lower().split())
        assert "engineering preview" in text
        assert "gpt-5.6-luna" in text
        assert "high" in text
        assert "not a security sandbox" in text
        assert "unknown" in text
    assert "experimental" in Path("README.md").read_text()
    assert "external usability" in Path("README.md").read_text()


def test_local_documentation_links_resolve():
    files = [Path("README.md"), Path("AGENTS.md"), *Path("docs").glob("*.md")]
    for path in files:
        for target in re.findall(r"\]\(([^)]+)\)", path.read_text(encoding="utf-8")):
            if "://" in target or target.startswith("#"):
                continue
            relative = target.split("#", 1)[0]
            assert (path.parent / relative).exists(), (str(path), target)


EPICS = (
    "Core Loop & Async Distributed",
    "LLM Ensemble",
    "Mutation Engines",
    "Prompt Evolution",
    "Population/QD",
    "Evaluation & Sandboxing",
    "Math & Systems Benchmarks",
    "Multi-Language Runners",
    "Optional Plugins/ThetaEvolve",
    "Observability & Provenance",
)
PROVIDER_SDKS = ("anthropic", "openai", "google-genai", "ollama", "pypdf", "dotenv")


def test_roadmap_distinguishes_local_scheduler_from_distributed_workers():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    core = roadmap.split("Core Loop & Async Distributed", 1)[1].split("\n### ", 1)[0]
    available, planned = core.split("- Planned:", 1)
    assert "`FairScheduler`" in available
    assert "`core/cascade_worker.py`" in available
    assert "`ProcessWorkerPool`" in available
    assert "offline spawn tests" in " ".join(available.lower().split())
    planned = " ".join(planned.split())
    assert "distributed evaluation workers" in planned
    assert "route cascade jobs" in planned
    assert "release results in submission order" in planned
    assert "`RunBudget`" in planned


def test_roadmap_keeps_scheduler_throughput_and_evaluation_patience_available():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    core = roadmap.split("Core Loop & Async Distributed", 1)[1].split("\n### ", 1)[0]
    available = core.split("- Planned:", 1)[0]
    assert "`FairScheduler`" in available
    assert "`distributed/throughput_benchmark.py`" in available
    assert "do not measure real machine throughput" in " ".join(available.split())
    assert "`core/evaluation_patience.py`" in available
    assert "not wired into the loop" in available


def test_roadmap_states_scheduler_capacity_and_wait_limits():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    (entry,) = (item for item in roadmap.split("\n- ") if "`FairScheduler`" in item)
    entry = " ".join(entry.split())
    assert "limits pending and active jobs separately" in entry
    assert "service times are bounded" in entry
    assert "at least one worker keeps polling promptly" in entry


def test_roadmap_distinguishes_local_dispatch_from_offline_attribution():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    entries = [" ".join(item.split()) for item in roadmap.split("\n- ")]
    scheduler, = (item for item in entries if "`FairScheduler`" in item)
    attribution, = (item for item in entries if "`tools/harness_attribution.py`" in item)
    assert "standalone local queue" in scheduler
    assert "runs no evaluations" in attribution


def test_evaluation_roadmap_keeps_workload_wasm_and_validator_limits():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 6. Evaluation & Sandboxing", 1)[1].split("\n### ", 1)[0]
    text = " ".join(section.split())
    assert "<<<<<<<" not in section and ">>>>>>>" not in section
    assert "core/workload_runner.py" in text
    assert "independently recompute" in text
    assert "core/sandbox_wasm.py" in text
    assert "enforcement depends on Wasmtime" in text
    assert "Validator allowlists reject" in text
    assert "PYTHONNOUSERSITE=1" in text
    assert "not a security sandbox" in text


def test_roadmap_distinguishes_offline_comparison_from_candidate_verification():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    available = roadmap.split("Evaluation & Sandboxing\n", 1)[1].split("\n### ", 1)[0]
    entries = [" ".join(item.split()) for item in available.split("\n- ")]
    worker = next(item for item in entries if "`alpha_verify_worker.py`" in item)
    assert "not a security sandbox" in worker
    assert "host files and the network" in worker
    diagnostic = next(item for item in entries if "`tools/evaluator_equivalence.py`" in item)
    assert "offline diagnostic" in diagnostic
    assert "not independent verification" in diagnostic
    assert diagnostic != worker
    launcher = next(item for item in entries if "`core/sandbox_wasm.py`" in item)
    assert "unregistered Wasmtime" in launcher
    assert launcher != diagnostic
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", available, re.MULTILINE)


def test_roadmap_keeps_lattice_verifier_and_evaluator_in_their_sections():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    available = _available_today_section(roadmap)
    evaluation = roadmap.split("### 6. Evaluation & Sandboxing", 1)[1].split("\n### ", 1)[0]
    assert "`erdos_szekeres_points`" in available
    assert "`tools/evaluator_equivalence.py`" in evaluation
    assert "`erdos_szekeres_points`" not in evaluation


def test_evaluation_roadmap_separates_comparison_from_workload_recovery():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 6. Evaluation & Sandboxing", 1)[1].split("\n### ", 1)[0]
    entries = section.split("\n- ")[1:]
    comparison = [item for item in entries if "`tools/evaluator_equivalence.py`" in item]
    recovery = [item for item in entries if "`core/workload_runner.py`" in item]
    assert len(comparison) == len(recovery) == 1
    assert comparison != recovery
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", section, re.MULTILINE)


def test_roadmap_keeps_evaluator_diagnostic_and_unit_distance_verifier():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    assert roadmap.count("`tools/evaluator_equivalence.py`") == 1
    assert roadmap.count("`unit_distance_graph`") == 1
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", roadmap, re.MULTILINE)


def test_roadmap_distinguishes_evaluator_callbacks_from_harness_attribution():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    entries = [" ".join(item.split()) for item in roadmap.split("\n- ")]
    comparison, = [item for item in entries if "`tools/evaluator_equivalence.py`" in item]
    attribution, = [item for item in entries if "`tools/harness_attribution.py`" in item]
    assert comparison != attribution
    assert "proxy and reference callbacks" in comparison
    assert "declared in-situ scores" in attribution
    assert "runs no evaluations" in attribution


def _available_today_section(text: str) -> str:
    start = text.index("## Available today")
    end = text.index("\n## ", start + 1)
    return text[start:end]


def _bundled_examples() -> set[str]:
    examples = Path("libreevolve/problems/examples")
    return {
        p.name
        for p in examples.iterdir()
        if p.is_dir()
        and p.name != "__pycache__"
        and any(f.is_file() and "__pycache__" not in f.parts for f in p.rglob("*"))
    }


def test_validated_lane_stays_available_and_core_dependencies_stay_offline():
    registry = builtin_backend_registry()
    assert "codex" in registry
    assert "bin_packing" in _bundled_examples()
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    dependencies = " ".join(project["dependencies"]).lower()
    for sdk in PROVIDER_SDKS:
        assert sdk not in dependencies, f"{sdk} must stay an optional extra"


def test_every_shipped_backend_and_example_is_listed_as_available_today():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    for name in (*builtin_backend_registry(), *_bundled_examples()):
        assert f"`{name}`" in available, name


def test_benchmark_roadmap_keeps_both_standalone_tools_and_limits():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    section = " ".join(section.split())
    assert "symbolic regression scorer" in section
    assert "negative RMSE and inverse node count" in section
    assert "training and holdout splits" in section
    assert "standalone regular graph verifier" in section
    assert "exact independence fractions up to 24 vertices" in section
    assert "Exact rational Hoffman certificates" in section
    assert "distinguishing conservative spectral bounds from exact eigenvalues" in section
    assert "This is not a registered benchmark" in section
    assert "does not provide spectral scoring" not in section


def test_math_roadmap_retains_geospatial_and_finite_c6_entries():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("- Planned:", 1)[0]
    assert "geospatial_downscaling/README.md" in section
    assert "Separate terrain regimes" in section
    assert "sums_differences/README.md" in section
    assert "This example does not cover the asymptotic sequence problem" in section


def test_ramsey_verifier_is_listed_in_math_benchmarks():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    available = section.split("- Planned:", 1)[0].lower()
    assert "available today:" in available
    for marker in ("<<<<<<<", "=======", ">>>>>>>"):
        assert marker not in section
    assert "van der waerden" in available
    assert "graph_layout.py" in available
    assert "cuthill–mckee" in available
    entries = [" ".join(item.split()) for item in available.split("- available today:")[1:]]
    ramsey = next((item for item in entries if "ramsey" in item), "")
    assert "standalone offline ramsey verifier" in ramsey
    assert "editable five-cycle seed" in ramsey
    assert "not integrated" in ramsey
    assert "standalone dna consensus scorer" in available
    fhe = next((item for item in entries if "fhe ntt scheduling" in item), "")
    assert "offline" in fhe and "simulated cycle" in fhe
    assert "not a measurement of tpu performance" in fhe and "security assurance" in fhe
    knapsack = next((item for item in entries if "online knapsack" in item), "")
    assert "exact offline integer oracle" in knapsack
    assert "held-out evaluator" in knapsack and "planned" in knapsack


def test_ramsey_dossier_documents_standalone_verifier_and_limits():
    from libreevolve.problems.benchmarks.ramsey_numbers.validate import MAX_VERTICES

    dossier = Path("docs/research/2603.09172/README.md")
    section = _markdown_section(
        dossier.read_text(encoding="utf-8"), "Relationship to AlphaEvolve and this repository"
    )
    guide = Path("libreevolve/problems/benchmarks/ramsey_numbers/README.md")
    links = re.findall(r"\[([^]]+)\]\(([^)]+)\)", section)
    assert any(
        "verifier" in label.lower() and (dossier.parent / target).resolve() == guide.resolve()
        for label, target in links
    )
    text = " ".join(section.lower().split())
    assert f"up to {MAX_VERTICES} vertices" in text
    for term in ("standalone", "offline", "integrated search", "reproduction"):
        assert term in text


def test_roadmap_lists_kuhn_oracle_and_its_limits_in_both_available_sections():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    epic = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    for section in (_available_today_section(roadmap), epic):
        text = " ".join(section.lower().split())
        for phrase in (
            "kuhn", "supplied strategies", "best-response values", "nashconv",
            "exploitability", "training", "task registration", "planned",
        ):
            assert phrase in text, phrase


def test_roadmap_lists_both_offline_comparison_tools():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    assert not re.search(r"^(?:<<<<<<< |=======$|>>>>>>> )", available, re.MULTILINE)
    for module in ("harness_attribution", "sample_efficiency_compare"):
        assert f"`tools/{module}.py`" in available


def test_roadmap_keeps_attribution_and_hint_diagnostics_after_merge():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    available = _available_today_section(roadmap)
    assert "`tools/harness_attribution.py`" in available
    assert "[synthetic hint diagnostics](plugins.md#internal-synthetic-diagnostics)" in available
    plugins = roadmap.split("### 9. Optional Plugins/ThetaEvolve", 1)[1].split("\n### ", 1)[0]
    assert "`GZeroCoevolutionPlugin`" in plugins.split("Planned:", 1)[0]


def test_roadmap_overview_lists_hint_diagnostics_alongside_standalone_tools():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    assert "[synthetic hint diagnostics](plugins.md#internal-synthetic-diagnostics)" in available
    assert "`problems/benchmarks/kernel_shape_matrix.py`" in available
    assert "`core/human_steering.py`" in available
    assert "`consistent_hashing_lb`" in available
    assert "`cyclic_difference_set`" in available
    assert "`erdos_szekeres_points`" in available
    graph = next(item for item in available.split("\n- ") if "`unit_distance_graph`" in item)
    assert "standalone verifier" in graph
    assert "benchmark registration remains planned" in graph


def test_synthetic_hint_diagnostics_are_listed_as_available_today():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    plugins = roadmap.split("### 9. Optional Plugins/ThetaEvolve", 1)[1].split("\n### ", 1)[0]
    available = plugins.split("Available today:", 1)[1].split("Planned:", 1)[0]
    text = " ".join(available.split())
    assert "`GZeroCoevolutionPlugin`" in text
    assert "Python-only" in text
    assert "no plugin or adapter" not in text
    for limit in ("registry activation", "live generation", "training"):
        assert limit in text


def test_plugin_roadmap_preserves_diagnostics_and_standalone_tools():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    plugins = roadmap.split("### 9. Optional Plugins/ThetaEvolve", 1)[1].split("\n### ", 1)[0]
    available = " ".join(plugins.split("- Planned:", 1)[0].split())
    assert "`GZeroCoevolutionPlugin`" in available
    assert "libreevolve/plugins/ttt_discover.py" in available
    assert "libreevolve/plugins/coral_kb.py" in available
    assert "libreevolve/plugins/adaptive_reward_shaping.py" in available
    assert "fictional duplicate-admission replay" in available
    assert "not a plugin adapter" in available
    assert "no registry activation" in available


def test_plugin_roadmap_describes_offline_retained_parent_selector():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    plugins = roadmap.split("### 9. Optional Plugins/ThetaEvolve", 1)[1].split("\n### ", 1)[0]
    entries = plugins.split("- Planned:", 1)[0].split("\n- Available today:")
    entry = next((" ".join(item.split()) for item in entries if "`ParentSelector`" in item), "")
    for detail in ("ttt_discover_parents.py", "offline", "caller-supplied", "eligible retained",
                   "public offspring rewards", "runtime sampling", "archive integration"):
        assert detail in entry


def test_shard_simulator_roadmap_distinguishes_planned_work():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    entry = next(
        (item for item in available.split("\n- ") if "`consistent_hashing_lb`" in item), ""
    )
    description = " ".join(entry.lower().split())
    assert "standalone synthetic" in description
    assert "cli registration and held-out evaluation remain planned" in description


def test_standalone_examples_have_separate_roadmap_entries():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    names = (
        "consistent_hashing_lb",
        "erdos_szekeres_points",
        "cyclic_difference_set",
        "unit_distance_graph",
    )
    entries = available.split("\n- ")
    for name in names:
        matches = [entry for entry in entries if f"`{name}`" in entry]
        assert len(matches) == 1, name
        assert sum(f"`{other}`" in matches[0] for other in names) == 1


def test_lattice_verifier_is_listed_with_its_standalone_scope():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    entry = next(line for line in available.splitlines() if "`erdos_szekeres_points`" in line)
    assert "standalone" in entry
    assert "not a registered benchmark" in entry


def test_gym_and_lattice_verifier_remain_separate_after_merge():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    entries = [" ".join(entry.split()) for entry in available.split("\n- ")]
    gym = [entry for entry in entries if "`ttt/gym_contract.py`" in entry]
    lattice = [entry for entry in entries if "`erdos_szekeres_points`" in entry]
    assert len(gym) == len(lattice) == 1
    assert gym[0] != lattice[0]
    assert "injected trusted verifier" in gym[0]
    assert "standalone" in lattice[0] and "not a registered benchmark" in lattice[0]


def test_unit_distance_graph_roadmap_describes_standalone_scope():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    entries = [item for item in available.split("\n- ") if "`unit_distance_graph`" in item]
    assert len(entries) == 1
    entry = " ".join(entries[0].split())
    assert "`cyclic_difference_set`" not in entry
    assert "standalone verifier" in entry
    assert "bounded coloring search" in entry
    assert "benchmark registration remains planned" in entry


def test_roadmap_keeps_standalone_benchmarks():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", section, re.MULTILINE)
    available = section.split("- Planned:", 1)[0]
    entries = [" ".join(item.split()) for item in available.split("\n- Available today:")[1:]]
    job_shop = next(item for item in entries if "job-shop simulator" in item)
    ntt = next(item for item in entries if "FHE NTT scheduling microbenchmark" in item)
    assert job_shop != ntt
    assert "FIFO/SPT" in job_shop
    assert "bundled job-shop task and held-out evaluation remain planned" in job_shop
    dna = next(item for item in entries if "standalone DNA consensus scorer" in item)
    assert dna != job_shop
    assert "exact edit distance" in dna
    assert "training and held-out fixtures" in dna
    assert "not a measurement of TPU performance or a security assurance" in ntt

    schur = next(item for item in entries if "Schur partition checker" in item)
    assert schur != job_shop
    assert "exact coverage and sum-free classes" in schur
    assert "seed generation and bundled CLI integration remain planned" in schur

    text = " ".join(available.split())
    assert "cache-policy simulator" in text and "LRU" in text
    assert "runnable cache benchmark is still planned" in text
    assert "van der Waerden coloring verifier" in text
    assert "binary codebook verifier" in text

    distribution = next(item for item in entries if "bin-packing distribution comparisons" in item)
    assert distribution != job_shop
    assert "training and reporting cases" in distribution
    assert "do not change onboarding scores or supply search feedback" in distribution


def test_shard_and_unit_distance_entries_survive_merge():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    entries = available.split("\n- ")
    for name, description in (
        ("`consistent_hashing_lb`", "standalone synthetic simulator"),
        ("`unit_distance_graph`", "standalone verifier"),
    ):
        matches = [" ".join(entry.split()) for entry in entries if name in entry]
        assert len(matches) == 1
        assert description in matches[0]
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", available, re.MULTILINE)


def test_roadmap_lists_standalone_benchmark_tools():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", section, re.MULTILINE)
    assert "cache-policy simulator" in section and "LRU" in section
    assert "van der Waerden coloring verifier" in section
    assert "standalone binary codebook verifier" in section

    assert (
        "standalone MOLS verifier checks Latin squares and pairwise orthogonality "
        "exactly and reports pair coverage."
    ) in " ".join(section.split())
    available = section.split("- Planned:", 1)[0]
    assert "`latin_squares_mols`" in available
    assert "orders 4, 5, 7 and 10" in " ".join(available.split())
    assert "A bundled MOLS task is still planned" not in section

    entries = [" ".join(item.split()) for item in section.split("\n- Available today: ")[1:]]

    def entry_for(name):
        matches = [item for item in entries if name in item]
        assert len(matches) == 1, name
        return matches[0]

    circle = entry_for("libreevolve.tools.nlp_baseline.run_circle_packing")
    consensus = entry_for("standalone DNA consensus scorer")
    assert circle != consensus
    assert "cooperative elapsed-time budget" in circle
    assert "only detects SCIP availability" in circle
    assert "runs separately from the ablation runner" in circle
    scheduling = entry_for("offline FHE NTT scheduling microbenchmark")
    assert "simulated cycle and spill model" in scheduling
    assert "not a measurement of TPU performance or a security assurance" in scheduling
    knapsack = entry_for("online knapsack simulator and exact offline integer oracle")
    assert "example task and held-out evaluator are still planned" in knapsack
    packing = entry_for("binpacking_distributions.py")
    assert len({circle, packing, scheduling, knapsack}) == 4


def test_lattice_verifier_coexists_with_main_benchmark_tools():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    available = _available_today_section(roadmap)
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("- Planned:", 1)[0]
    assert "`erdos_szekeres_points`" in available
    for capability in ("cache-policy simulator", "van der Waerden coloring verifier", "binary codebook verifier"):
        assert capability in benchmarks


def test_gym_and_benchmark_roadmap_entries_survive_integration():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    available = _available_today_section(roadmap)
    assert "`ttt/gym_contract.py`" in available
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("- Planned:", 1)[0]
    for capability in ("cache-policy simulator", "van der Waerden coloring verifier", "binary codebook verifier"):
        assert capability in benchmarks


def test_shard_and_cache_simulators_remain_documented_after_merge():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    available = _available_today_section(roadmap)
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("- Planned:", 1)[0]
    assert "`consistent_hashing_lb`" in available
    assert "standalone synthetic" in available
    assert "cache-policy simulator" in benchmarks
    assert "LRU" in benchmarks


def test_cyclic_difference_set_roadmap_distinguishes_scorer_from_benchmark():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    entry = next((item for item in available.split("\n- ") if "`cyclic_difference_set`" in item), "")
    text = " ".join(entry.lower().split())
    assert "standalone scorer" in text
    assert "runnable benchmark is pending" in text


def test_benchmark_roadmap_retains_merged_verifier_descriptions():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    section = " ".join(section.split())
    assert "symbolic regression scorer" in section
    assert "Callers supply samples, choose training and holdout splits" in section
    assert "exact rational 2D star-discrepancy utility supports up to 64 points" in section
    assert "runnable `low_discrepancy_seq` Python example" in section
    assert "standalone binary codebook verifier" in section
    assert "optional constant weight; it is not a runnable benchmark example" in section
    assert "standalone integer van der Waerden coloring verifier" in section
    assert "does not provide a registered benchmark or search" in section
    assert "problems/benchmarks/graph_layout.py" in section


def test_math_roadmap_preserves_circle_packing_and_kuhn_after_merge():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    epic = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    available = epic.split("- Planned:", 1)[0]
    entries = available.split("\n- Available today:")
    circle = next(entry for entry in entries if "libreevolve.tools.nlp_baseline.run_circle_packing" in entry)
    kuhn = next(entry for entry in entries if "Kuhn poker oracle" in entry)
    assert circle != kuhn
    assert "cooperative elapsed-time budget" in circle
    assert "detects SCIP availability" in circle
    assert "best-response values" in kuhn
    assert "exploitability" in kuhn


def test_math_roadmap_keeps_symbolic_and_circle_packing_separate():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    epic = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    entries = epic.split("- Planned:", 1)[0].split("\n- Available today:")
    symbolic = next(entry for entry in entries if "symbolic regression scorer" in entry)
    circle = next(entry for entry in entries if "libreevolve.tools.nlp_baseline.run_circle_packing" in entry)
    assert symbolic != circle
    assert "negative RMSE and inverse node count" in symbolic
    assert "training and holdout splits" in symbolic
    assert "cooperative elapsed-time budget" in circle
    assert "detects SCIP availability" in circle


def test_math_roadmap_lists_available_benchmarks_before_planned_work():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    epic = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    available, planned = epic.split("- Planned:", 1)
    text = " ".join(available.lower().split())
    assert "online knapsack simulator and exact offline integer oracle" in text
    assert "kuhn poker oracle scores supplied strategies" in text
    assert "graph_layout.py` scores supplied vertex orderings" in text
    assert "cuthill–mckee baseline" in text
    assert "offline fhe ntt scheduling microbenchmark" in text
    assert "cvar_portfolio.py" in text
    assert "kuhn poker training and task registration" in planned.lower()


def test_benchmark_roadmap_keeps_occupancy_matrix_and_witness_capabilities():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    assert "<<<<<<<" not in section and ">>>>>>>" not in section
    assert "`problems/benchmarks/cuda_ptx_occupancy.py`" in section
    assert "`problems/benchmarks/matrix_results.py`" in section
    entries = section.split("\n- Available today:")[1:]
    occupancy = next(entry for entry in entries if "cuda_ptx_occupancy.py" in entry)
    coordination = next(entry for entry in entries if "marl_coordination.py" in entry)
    assert occupancy != coordination
    assert "simulation heuristic" in occupancy
    assert "not registered as a" in coordination
    assert "`tools.witness_export.export_witness`" in section
    assert "`problems/benchmarks/cvar_portfolio.py`" in section

def test_roadmap_keeps_symbolic_and_dna_scorers_separate():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    entries = section.split("\n- Available today:")[1:]
    symbolic = next(entry for entry in entries if "symbolic regression scorer" in entry)
    dna = next(entry for entry in entries if "DNA consensus scorer" in entry)
    assert symbolic != dna
    assert "negative RMSE and inverse node count" in " ".join(symbolic.split())
    assert "training and holdout splits" in " ".join(symbolic.split())
    assert "exact edit distance, bounded accuracy and a capped Phred-like score" in " ".join(dna.split())
    assert "synthetic training and held-out fixtures" in " ".join(dna.split())


def test_math_roadmap_retains_standalone_verifiers():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    text = " ".join(section.lower().split())
    for verifier in ("hadamard verifier", "binary codebook verifier",
                     "van der waerden coloring verifier", "regular graph verifier"):
        assert verifier in text
    assert "exact rational 2d star-discrepancy utility supports up to 64 points" in text
    assert "runnable `low_discrepancy_seq` python example" in text
    assert "standalone cache-policy simulator" in text
    assert "a runnable cache benchmark is still planned" in text


def test_roadmap_lists_offline_benchmark_tools_separately():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", benchmarks, re.MULTILINE)
    available, *planned = benchmarks.split("\n- Planned:")
    entries = available.split("\n- Available today:")[1:]
    packing = next(entry for entry in entries if "binpacking_distributions.py" in entry)
    assert any("cuda_ptx_occupancy.py" in entry and entry != packing for entry in entries)
    assert "(binpacking-distributions.md)" in packing
    allocation, = [entry for entry in entries if "offline register-allocation scoring kernel" in entry]
    sqlite, = [entry for entry in entries if "internal SQLite scorer" in entry]
    covering, = [entry for entry in entries if "standalone online bin-covering helper" in entry]
    consensus, = [entry for entry in entries if "standalone DNA consensus scorer" in entry]
    circle, = [entry for entry in entries if "libreevolve.tools.nlp_baseline.run_circle_packing" in entry]
    assert "cooperative elapsed-time budget" in " ".join(circle.split())
    assert "detects SCIP availability" in " ".join(circle.split())
    schur = next(entry for entry in entries if "standalone Schur partition checker" in entry)
    kuhn, = [entry for entry in entries if "Kuhn poker oracle" in entry]
    ramsey, = [entry for entry in entries if "standalone offline Ramsey verifier" in entry]
    job_shop, = [entry for entry in entries if "job-shop simulator" in entry]
    scorer, = [entry for entry in entries if "symbolic_regression.py" in entry]
    hexagons = next(entry for entry in entries if "verify_hexagon_packing" in entry)
    assert len({
        packing, sqlite, consensus, schur, kuhn, ramsey, circle, job_shop,
        allocation, scorer, hexagons, covering,
    }) == 12
    assert "forbidden cliques" in ramsey
    assert "typed result multisets" in sqlite
    assert "not a registered benchmark or a held-out evaluator" in " ".join(covering.split())
    assert "CLI registration remain planned" in sqlite
    assert "bundled CLI integration remain planned" in schur
    assert "negative RMSE and inverse node count" in " ".join(scorer.split())
    assert "does not search for packings or prove optimality" in " ".join(hexagons.split())
    assert "weighted spill costs" in allocation
    assert "archive integration" in " ".join(scorer.split())
    assert "training and holdout splits" in " ".join(scorer.split())
    assert "A bundled job-shop task and held-out evaluation remain planned" in " ".join(job_shop.split())
    training = next(entry for entry in planned if "Kuhn poker training" in entry)
    registration = next(entry for entry in planned if "DNA consensus example" in entry)
    assert training != registration
    assert any("offline FHE NTT scheduling microbenchmark" in entry and entry != packing for entry in entries)
    assert any("problems/benchmarks/graph_layout.py" in entry and entry != packing for entry in entries)
    assert any("bounded online knapsack simulator" in entry and entry != packing for entry in entries)


def test_roadmap_distinguishes_storage_traces_from_bundle_run_records():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    for heading, tool, inputs in (
        ("7. Math & Systems Benchmarks", "three-tier storage simulator", "caller-supplied synthetic traces"),
        ("10. Observability & Provenance", "`tools/benchmark_bundle.py`", "validated run records"),
    ):
        section = roadmap.split(f"### {heading}", 1)[1].split("- Planned:", 1)[0]
        entries = section.split("- Available today:")[1:]
        assert any(tool in entry and inputs in " ".join(entry.split()) for entry in entries), tool


def test_roadmap_retains_both_offline_observability_tools():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 10. Observability & Provenance", 1)[1].split("\n## ", 1)[0]
    assert "<<<<<<<" not in section and ">>>>>>>" not in section
    assert "`tools/benchmark_bundle.py`" in section
    assert "`tools/render_geometry_svg.py`" in section
    assert "does not ingest run directories or publish bundles" in " ".join(section.split())
    assert "standalone deterministic SVG" in " ".join(section.split())


def test_roadmap_documents_bundle_csv_decoding_as_available_today():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 10. Observability & Provenance", 1)[1]
    available = " ".join(section.split("- Planned:", 1)[0].split())
    bundle = available.split("`tools/benchmark_bundle.py`", 1)[1].split("- Available today:", 1)[0]
    assert "remove that first apostrophe to recover the text" in bundle


def test_merge_keeps_bundle_and_ntt_benchmark_roadmap_entries():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    assert "`tools/benchmark_bundle.py`" in roadmap
    assert "offline FHE NTT scheduling microbenchmark" in " ".join(roadmap.split())
    manifest = Path("MANIFEST.in").read_text(encoding="utf-8")
    assert "recursive-include libreevolve/problems/benchmarks/fhe_ntt_scheduling " in manifest


def test_roadmap_distinguishes_offline_comparisons_from_held_out_results():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    overview = _available_today_section(roadmap)
    attribution = overview.split("`tools/harness_attribution.py`", 1)[1].split("\n- ", 1)[0]
    assert "does not establish held-out performance" in " ".join(attribution.split())
    entries = [
        " ".join(item.split())
        for item in roadmap.split("\n- ")
        if item.startswith("Available today")
    ]
    for tool, scope in (
        ("`llm/model_mix.py`", "shared fixture seeds and declared compute limits"),
        ("`problems/benchmarks/marl_coordination.py`", "does not include held-out evaluation"),
        ("`problems/benchmarks/marl_grid_coordination.py`", "held-out evaluation remain planned"),
        ("`tools/benchmark_bundle.py`", "separating held-out scores and effects from run identities"),
    ):
        assert any(tool in entry and scope in entry for entry in entries), tool
def test_prompt_evolution_roadmap_keeps_standalone_tools():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 4. Prompt Evolution", 1)[1].split("\n### ", 1)[0]
    assert "<<<<<<<" not in section and ">>>>>>>" not in section
    available = section.split("- Planned:", 1)[0]
    assert "`tools/harness_ladder.py`" in available
    assert "`core/context_pruner.py`" in available
    assert "`core/exemplar_selector.py`" in available


def test_roadmap_keeps_offline_harness_and_standalone_benchmarks():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    prompt = roadmap.split("### 4. Prompt Evolution", 1)[1].split("\n### ", 1)[0]
    math = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    assert "(offline fixtures only): `tools/harness_ladder.py`" in prompt.split("- Planned:", 1)[0]
    available_math = math.split("- Planned:", 1)[0]
    assert "`problems/benchmarks/marl_coordination.py`" in available_math
    assert "offline three-tier storage simulator" in available_math
    assert "radial Fourier verifier" in available_math
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", roadmap, re.MULTILINE)


def test_roadmap_keeps_ladder_and_attribution_after_merge():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", roadmap, re.MULTILINE)
    overview = _available_today_section(roadmap)
    prompt = roadmap.split("### 4. Prompt Evolution", 1)[1].split("\n### ", 1)[0]
    assert "`tools/harness_attribution.py`" in overview
    assert "`tools/harness_ladder.py`" in prompt.split("- Planned:", 1)[0]


def test_roadmap_keeps_harness_ladder_and_benchmark_bundle_scopes():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    prompt = roadmap.split("### 4. Prompt Evolution", 1)[1].split("- Planned:", 1)[0]
    observability = roadmap.split("### 10. Observability & Provenance", 1)[1].split("- Planned:", 1)[0]
    ladder = " ".join(prompt.split("`tools/harness_ladder.py`", 1)[1].split("- Available today", 1)[0].split())
    bundle = " ".join(observability.split("`tools/benchmark_bundle.py`", 1)[1].split("- Available today", 1)[0].split())
    assert "Fixture-reported checks and usage are not independent verification" in ladder
    assert "validated run records after paired fairness checks" in bundle
    assert "does not ingest run directories or publish bundles" in bundle


def test_population_roadmap_describes_expanded_seed_placement():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 5. Population/QD", 1)[1].split("- Planned:", 1)[0]
    entry = section.split("- Available today: `core/seed_expander.py`", 1)[1].split("\n- ", 1)[0]
    summary = " ".join(entry.split())
    assert "private helper" in summary
    assert "original seed and accepted variants" in summary
    assert "seed index modulo island count" in summary
    assert "Neither step calls models or evaluates seeds" in summary
    assert "Loop integration remains planned" in summary


def test_population_roadmap_lists_standalone_tools():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    assert not re.search(r"^(<<<<<<< |=======$|>>>>>>> )", roadmap, re.MULTILINE)
    section = roadmap.split("### 5. Population/QD", 1)[1].split("\n### ", 1)[0]
    assert not any(marker in section for marker in ("<<<<<<<", "=======", ">>>>>>>"))
    entries = section.split("- Planned:", 1)[0].split("\n- ")[1:]

    def entry(module):
        assert (Path("libreevolve/population") / f"{module}.py").is_file()
        matches = [item for item in entries if f"`population/{module}.py`" in item]
        assert len(matches) == 1, module
        assert matches[0].startswith("Available today"), module
        return matches[0]

    illumination = entry("illumination")
    monitor = entry("diversity_monitor")
    ast = entry("descriptors")
    lexicase = entry("lexicase")
    novelty = entry("novelty_archive")
    graph = entry("mcgs")
    assert len({illumination, monitor, ast, lexicase, novelty, graph}) == 6
    assert "Island sampling and persistent events are not connected" in " ".join(monitor.split())
    assert "map_elites_descriptor_mode: ast_structural" in ast and "missing_fixed_descriptor" in ast
    assert "does not change the archive" in illumination and "not wired" in illumination
    assert "epsilon-lexicase selection" in lexicase
    assert "not yet wired into parent selection" in lexicase
    assert "training evidence" in novelty and "AST novelty sampling" in novelty
    graph_scope = " ".join(graph.split())
    assert "standalone `population/mcgs.py`" in graph_scope
    assert "not connected to mutation execution or archive sampling" in graph_scope
    assert "optional `MCGSPlugin` observer" in graph_scope
    assert "does not change prompts or scores" in graph_scope


def test_charter_docs_cover_every_epic_with_available_and_planned_split():
    for path in ("README.md", "AGENTS.md", "docs/roadmap.md"):
        text = Path(path).read_text(encoding="utf-8")
        assert "arXiv:2506.13131" in text, path
        for epic in EPICS:
            assert epic in text, (path, epic)
        lower = text.lower()
        assert "available today" in lower, path
        assert "planned" in lower, path
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    assert roadmap.index("## Available today") < roadmap.index("## Planned or proposed work")
    for epic in EPICS:
        section = roadmap[roadmap.index(epic):]
        section = section[: section.find("\n### ", 1) if "\n### " in section else len(section)]
        assert "Available today:" in section, epic
        assert "Planned:" in section, epic


def test_roadmap_lists_standalone_benchmarks_once_each_in_distinct_entries():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", section, re.MULTILINE)
    available = section.split("\n- Planned:", 1)[0]
    entries = available.split("\n- Available today:")[1:]
    benchmarks = (
        "binpacking_distributions.py",
        "DNA consensus scorer",
        "graph_layout.py",
        "online knapsack simulator",
        "quantum_decoder.py",
        "Schur partition checker",
        "offline FHE NTT scheduling microbenchmark",
    )
    for benchmark in benchmarks:
        matches = [entry for entry in entries if benchmark in entry]
        assert len(matches) == 1, benchmark
        assert sum(name in matches[0] for name in benchmarks) == 1, benchmark


def test_roadmap_describes_quantum_recovery_checker_and_limits():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    text = " ".join(section.lower().split())
    assert "`quantum_decoder.py`" in text
    assert "x component of pauli errors" in text
    assert "repetition and rotated planar surface codes" in text
    assert "ideal z-check measurements" in text
    assert "search uses training logical accuracy only" in text
    assert "`evaluate_holdout` separately reports accuracy on larger codes at higher noise" in text
    assert "candidate execution, scoring and held-out evaluation remain planned" not in text


def test_charter_docs_keep_honest_boundaries_and_avoid_win_claims():
    for path in ("README.md", "AGENTS.md", "docs/roadmap.md"):
        text = " ".join(Path(path).read_text(encoding="utf-8").split())
        lower = text.lower()
        assert "not a security sandbox" in lower, path
        assert "held-out" in lower, path
        assert "unknown" in lower, path
        assert "offline test" in lower, path
        for claim in (
            "state-of-the-art",
            "outperforms",
            "beats alphaevolve",
            "reproduces alphaevolve",
            "secure sandbox",
        ):
            assert claim not in lower, (path, claim)
        assert "libreevolve-experimental" not in text, path


def test_ci_trigger_contract_keeps_hosted_workflows_automatic_without_paid_dispatch():
    tests_path = Path(".github/workflows/tests.yml")
    tests_text = tests_path.read_text(encoding="utf-8")
    tests_workflow = yaml.load(tests_text, Loader=yaml.BaseLoader)
    tests_triggers = tests_workflow.get("on", tests_workflow.get(True))

    assert {"workflow_dispatch", "pull_request", "push", "schedule"} <= set(tests_triggers)
    required_paths = {
        ".github/**",
        ".gitattributes",
        ".gitignore",
        ".pre-commit-config.yaml",
        ".secrets.baseline",
        "AGENTS.md",
        "LICENSE",
        "MANIFEST.in",
        "README.md",
        "assets/**",
        "brand/**",
        "docs/**",
        "libreevolve/**",
        "pyproject.toml",
        "site/**",
        "tests/**",
    }
    for trigger in ("pull_request", "push"):
        assert required_paths <= set(tests_triggers[trigger]["paths"])
    assert tests_triggers["schedule"][0]["cron"] == "17 6 * * 1"

    installed_path = Path(".github/workflows/alpha-installed.yml")
    installed_text = installed_path.read_text(encoding="utf-8")
    installed_workflow = yaml.load(installed_text, Loader=yaml.BaseLoader)
    installed_triggers = installed_workflow.get("on", installed_workflow.get(True))
    assert {"workflow_dispatch", "pull_request", "push"} <= set(installed_triggers)
    installed_required_paths = {
        "libreevolve/**",
        "pyproject.toml",
        "MANIFEST.in",
        ".github/workflows/alpha-installed.yml",
    }
    for trigger in ("pull_request", "push"):
        assert installed_required_paths <= set(installed_triggers[trigger]["paths"])
    for text in (tests_text, installed_text):
        assert "run_live_integration" not in text
        assert "paper_manifest" not in text


THREAT_MODEL = Path("docs/security/alphaevolve_threat_model.md")
_CONTROL_REF = re.compile(r"`(libreevolve(?:\.[A-Za-z_]\w*)+):([A-Za-z_]\w*)`")
_FILE_REF = re.compile(r"`((?:libreevolve|tests)/[\w./-]+\.py)`")


def _threat_model_text() -> str:
    return THREAT_MODEL.read_text(encoding="utf-8")


def _markdown_section(text: str, heading: str) -> str:
    start = text.index(f"\n## {heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def _table_rows(section: str) -> list[list[str]]:
    rows = []
    for line in section.splitlines():
        if not line.startswith("|") or set(line) <= set("|- "):
            continue
        rows.append([cell.strip() for cell in line.strip("|").split("|")])
    return rows[1:]  # drop the header row


def test_threat_model_keeps_preview_and_sandbox_honesty_boundaries():
    text = " ".join(_threat_model_text().split())
    lower = text.lower()
    assert "engineering preview" in lower
    assert "not a security sandbox" in lower
    assert "## Open gaps" in _threat_model_text()
    for claim in ("secure sandbox", "fully isolated", "guarantees isolation", "hostile-code safe"):
        assert claim not in lower, claim
    # OSS hygiene: no private paths, runners, addresses or key-shaped strings.
    for private in ("/home/", "C:\\Users", "Documents", "duet-", "@gmail", "sk-", "ghp_"):
        assert private not in text, private


def test_threat_model_controls_and_files_exist_in_the_code():
    import importlib

    text = _threat_model_text()
    refs = _CONTROL_REF.findall(text)
    assert len(refs) >= 20
    for module_name, symbol in refs:
        module = importlib.import_module(module_name)
        assert hasattr(module, symbol), f"{module_name}:{symbol}"
    for rel in _FILE_REF.findall(text):
        assert Path(rel).is_file(), rel
    safety = Path("docs/safety.md").read_text(encoding="utf-8")
    assert "security/alphaevolve_threat_model.md" in safety
    for target in re.findall(r"\]\(([^)]+)\)", text):
        if "://" not in target and not target.startswith("#"):
            assert (THREAT_MODEL.parent / target.split("#", 1)[0]).exists(), target


def test_threat_model_reason_codes_match_strict_untrusted_boundary():
    from libreevolve.core.evaluator import (
        EXECUTION_BOUNDARY_HOST,
        UNTRUSTED_BOUNDARY_ERROR,
        UNTRUSTED_BOUNDARY_REASONS,
        CascadeEvaluator,
    )
    import inspect

    text = _threat_model_text()
    section = _markdown_section(text, "Strict untrusted boundary reason codes")
    documented = {row[0].strip("`") for row in _table_rows(section)}
    assert documented == set(UNTRUSTED_BOUNDARY_REASONS)
    assert f"`{UNTRUSTED_BOUNDARY_ERROR}`" in section
    # The doc says host is the default boundary; keep that true.
    default = inspect.signature(CascadeEvaluator).parameters["execution_boundary"].default
    assert default is None and EXECUTION_BOUNDARY_HOST == "host"
    # G2: strict mode is API-only; revisit the doc once a config key selects it.
    assert "execution_boundary" not in Path("libreevolve/core/config.py").read_text(
        encoding="utf-8"
    )
    assert "No config key or CLI flag" in text


def test_threat_model_maps_every_threat_to_a_control_or_open_gap():
    text = _threat_model_text()
    gaps_section = _markdown_section(text, "Open gaps")
    gaps = set(re.findall(r"\*\*(G\d+):", gaps_section))
    assert gaps, "open gaps must be enumerated"
    attackers = {row[0] for row in _table_rows(_markdown_section(text, "Attackers and capabilities"))}
    assert {"A1", "A2", "A3", "A4", "A5"} <= attackers
    threats = _table_rows(_markdown_section(text, "Threats and mitigations"))
    assert len(threats) >= 10
    referenced_gaps: set[str] = set()
    for threat_id, _threat, attacker, controls, open_gaps in threats:
        assert re.fullmatch(r"T\d+", threat_id), threat_id
        assert set(re.findall(r"A\d+", attacker)) <= attackers, threat_id
        row_gaps = set(re.findall(r"G\d+", open_gaps))
        assert row_gaps <= gaps, (threat_id, row_gaps - gaps)
        referenced_gaps |= row_gaps
        has_control = bool(_CONTROL_REF.search(controls))
        assert has_control or row_gaps, f"{threat_id} has neither a control nor a gap"
    # Every gap is attached to at least one threat.
    assert gaps <= referenced_gaps, gaps - referenced_gaps


def test_threat_model_agent_and_verifier_claims_match_the_code():
    import inspect

    from libreevolve.llm.codex_cli import CodexCLIBackend
    from libreevolve.offline_profile_lint import _FULL_ACCESS_SANDBOXES
    from libreevolve.core.prompt import PROMPT_INJECTION_NEUTRALIZED

    text = _threat_model_text()
    assert inspect.signature(CodexCLIBackend).parameters["sandbox"].default == "read-only"
    assert "danger-full-access" in _FULL_ACCESS_SANDBOXES and "`danger-full-access`" in text
    assert f"`{PROMPT_INJECTION_NEUTRALIZED}`" in text
    report = Path("libreevolve/alpha_report.py").read_text(encoding="utf-8")
    assert '"-I"' in report and "alpha_verify_worker.py" in report
    assert "container_runtime_and_kernel_not_verified_by_libreevolve" in text
    assert "container_runtime_and_kernel_not_verified_by_libreevolve" in Path(
        "libreevolve/core/evaluator.py"
    ).read_text(encoding="utf-8")


def test_roadmap_distinguishes_dna_consensus_tools_from_planned_integration():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    entries = [" ".join(item.lower().split()) for item in section.split("\n- ")]
    assert any(
        entry.startswith("available today:")
        and all(term in entry for term in ("standalone", "dna consensus", "scorer", "synthetic", "fixtures"))
        for entry in entries
    )
    assert any(
        entry.startswith("planned:")
        and all(term in entry for term in ("dna consensus", "example", "search"))
        for entry in entries
    )


def test_benchmark_roadmap_retains_dna_knapsack_and_graph_layout_after_merge():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    assert not any(marker in section for marker in ("<<<<<<<", "=======", ">>>>>>>"))
    available = section.split("\n- Planned:", 1)[0]
    entries = [" ".join(item.lower().split()) for item in available.split("\n- ")]
    assert any(
        entry.startswith("available today:")
        and "online knapsack" in entry
        and "exact offline integer oracle" in entry
        for entry in entries
    )
    assert any("available today:" in entry and "dna consensus" in entry for entry in entries)
    assert any(
        entry.startswith("available today:")
        and all(term in entry for term in ("graph_layout.py", "bandwidth", "profile", "cuthill"))
        for entry in entries
    )


def test_ensemble_roadmap_distinguishes_routing_replay_and_gemini_limits():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    ensemble = roadmap.split("### 2. LLM Ensemble", 1)[1].split("\n### ", 1)[0]
    available, planned = ensemble.rsplit("- Planned:", 1)
    assert "`lane_schedule`" in available
    assert "offline only" in available and "`llm/model_mix.py`" in available
    assert "`api_key_env`" in available and "Config currently rejects" in available
    assert "fixed-call allocator" in planned
    schema = next(
        " ".join(entry.split()) for entry in available.split("\n- ")
        if "`llm/response_schema.py`" in entry
    )
    assert "Ollama" in schema and "`response_json_schema`" in schema
    assert "`generate`" in schema and "`generate_cancellable`" in schema
    assert "`format`" in schema and "offline" in schema
    assert "Other providers, ensemble configuration and feedback parsing" in schema
    assert "does not retry schema failures" in schema


def test_roadmap_keeps_standalone_benchmarks_after_merge():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    assert "bounded standalone Hadamard verifier" in section
    assert "three-tier storage simulator" in section
    assert "exact rational 2D star-discrepancy utility" in section
    assert "cache-policy simulator" in section
    assert "binary codebook verifier" in section
    assert "van der Waerden coloring verifier" in section
    assert not any(marker in section for marker in ("<<<<<<<", "=======", ">>>>>>>"))


def test_merge_keeps_benchmark_manifest_and_roadmap_entries():
    manifest = Path("MANIFEST.in").read_text(encoding="utf-8").splitlines()
    for benchmark in ("fhe_ntt_scheduling", "sums_differences"):
        assert (
            f"recursive-include libreevolve/problems/benchmarks/{benchmark} "
            "*.md *.txt *.yaml *.py"
        ) in manifest
    assert "recursive-include libreevolve/problems/examples/kernel_tiling *.txt *.yaml *.py" in manifest

    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    math = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    available = " ".join(math.split("- Planned:", 1)[0].split())
    assert "offline FHE NTT scheduling microbenchmark" in available
    assert "online knapsack simulator and exact offline integer oracle" in available
    assert "problems/benchmarks/graph_layout.py" in available
    assert "standalone DNA consensus scorer" in available
    assert "standalone Schur partition checker" in available
    assert "problems/benchmarks/binpacking_distributions.py" in available
    assert "problems/benchmarks/cvar_portfolio.py" in available


def test_math_roadmap_keeps_both_certificate_and_sign_checks():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    math = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    available = " ".join(math.split("- Planned:", 1)[0].split())
    assert "Hoffman certificates" in available
    assert "radial Fourier verifier" in available
    assert "subdivision budget" in available


def test_roadmap_keeps_symbolic_regression_and_radial_fourier_verifier():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    section = " ".join(section.split())
    assert "symbolic regression scorer" in section
    assert "negative RMSE and inverse node count" in section
    assert "radial Fourier verifier" in section
    assert "Root isolation can be inconclusive" in section


def test_math_roadmap_keeps_routing_and_neighboring_benchmarks_separate():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    math = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    assert not any(marker in math for marker in ("<<<<<<<", "=======", ">>>>>>>"))
    available = math.split("- Planned:", 1)[0]
    entries = [" ".join(item.split()) for item in available.split("\n- Available today: ")[1:]]
    routing = next(item for item in entries if "resilient_routing.py" in item)
    assert "failure sampling and an equal-cost baseline" in routing
    assert "does not include a training task or held-out topology corpus" in routing
    packing = next(item for item in entries if "binpacking_distributions.py" in item)
    assert "training and reporting cases" in packing
    scheduling = next(item for item in entries if "offline FHE NTT scheduling microbenchmark" in item)
    knapsack = next(item for item in entries if "online knapsack simulator" in item)
    assert "exact offline integer oracle" in knapsack
    schur = next(item for item in entries if "standalone Schur partition checker" in item)
    assert "coverage and sum-free classes for three, four or five classes" in schur
    assert "seed generation and bundled CLI integration remain planned" in schur
    dna = next(item for item in entries if "standalone DNA consensus scorer" in item)
    assert "Separate synthetic training and held-out fixtures" in dna
    kuhn = next(item for item in entries if "Kuhn poker oracle" in item)
    scorer = next(item for item in entries if "symbolic_regression.py" in item)
    assert "negative RMSE and inverse node count" in scorer
    assert len({routing, kuhn, dna, schur, packing, scheduling, knapsack, scorer}) == 8


def test_roadmap_lists_each_standalone_tool_once_in_its_epic():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    for heading, tool in (
        ("5. Population/QD", "population/lexicase.py"),
        ("5. Population/QD", "population/novelty_archive.py"),
        ("7. Math & Systems Benchmarks", "cache-policy simulator"),
        ("7. Math & Systems Benchmarks", "binpacking_distributions.py"),
        ("9. Optional Plugins/ThetaEvolve", "evox_meta.advise"),
    ):
        section = roadmap.split(f"### {heading}\n", 1)[1].split("\n### ", 1)[0]
        available = section.split("- Planned:", 1)[0]
        assert available.count(tool) == 1, tool


def test_roadmap_lists_offline_advisor_under_available_plugins():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    plugins = roadmap.split("### 9. Optional Plugins/ThetaEvolve", 1)[1].split("\n### ", 1)[0]
    assert not any(marker in plugins for marker in ("<<<<<<<", "=======", ">>>>>>>"))
    available = plugins.split("- Planned:", 1)[0]
    entries = [" ".join(item.split()) for item in available.split("- Available today:")[1:]]
    advisor, = [item for item in entries if "`libreevolve.plugins.evox_meta.advise`" in item]
    diagnostics, = [item for item in entries if "`GZeroCoevolutionPlugin`" in item]
    assert advisor != diagnostics
    assert "training summaries" in advisor
    assert "bounded policy proposals" in advisor
    assert "does not apply or persist" in advisor
    assert "live models" in advisor
    assert "leaves evaluator scores unchanged" in diagnostics


def test_roadmap_lists_advisor_and_standalone_graph_and_cyclic_tools():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    benchmarks = _available_today_section(roadmap)
    plugins = roadmap.split("### 9. Optional Plugins/ThetaEvolve", 1)[1].split("\n### ", 1)[0]
    assert "`erdos_szekeres_points`" in benchmarks
    assert "`unit_distance_graph`" in benchmarks
    assert "`cyclic_difference_set`" in benchmarks
    assert "evox_meta.advise" in plugins.split("- Planned:", 1)[0]


def test_roadmap_keeps_advisor_and_ttt_selector_after_merge():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    plugins = roadmap.split("### 9. Optional Plugins/ThetaEvolve", 1)[1].split("\n### ", 1)[0]
    available = plugins.split("- Planned:", 1)[0]
    assert "evox_meta.advise" in available
    assert "ttt_discover.py" in available
    assert "entropic reward weighting" in available
    assert "model-update-contract.md" in available


def test_math_roadmap_preserves_coordination_simulators_and_witness_export_limits():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    available = section.split("- Planned:", 1)[0]
    entries = {
        item.split("`", 2)[1]: " ".join(item.split())
        for item in available.split("\n- ")
        if item.startswith("Available today: `")
    }
    game = entries["problems/benchmarks/marl_coordination.py"]
    grid = entries["problems/benchmarks/marl_grid_coordination.py"]
    results = entries["problems/benchmarks/matrix_results.py"]
    witness = entries["tools.witness_export.export_witness"]
    assert "local seeded randomness" in game
    assert "mean team reward and cumulative external regret" in game
    assert "not registered as a benchmark" in game
    assert "does not include held-out evaluation" in game
    assert "local observations" in grid
    assert "simultaneous movement" in grid
    assert "mean team reward" in grid
    assert "Benchmark registration and held-out evaluation remain planned." in grid
    assert "near-integrality diagnostics" in results
    assert "Approximate diagnostics do not certify a scheme" in results
    assert "standalone exact verifier bundle" in witness
    assert "Saved-run witness discovery and CLI integration remain planned" in witness
    assert not any(marker in section for marker in ("<<<<<<<", "=======", ">>>>>>>"))


def test_roadmap_keeps_symbolic_scorer_and_advisor_after_merge():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("\n### ", 1)[0]
    plugins = roadmap.split("### 9. Optional Plugins/ThetaEvolve", 1)[1].split("\n### ", 1)[0]
    benchmarks = " ".join(benchmarks.split("- Planned:", 1)[0].split())
    plugins = " ".join(plugins.split("- Planned:", 1)[0].split())
    assert "symbolic regression scorer" in benchmarks
    assert "negative RMSE and inverse node count" in benchmarks
    assert "training and holdout splits" in benchmarks
    assert "evox_meta.advise" in plugins
    assert "model-update contract" in plugins


def test_roadmap_has_no_unresolved_merge_markers():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    assert not re.search(r"^(?:<<<<<<< |=======$|>>>>>>> )", roadmap, re.MULTILINE)


def test_roadmap_lists_gym_and_steering_as_separate_available_helpers():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    entries = available.split("\n- ")
    gym = [entry for entry in entries if "`ttt/gym_contract.py`" in entry]
    steering = [entry for entry in entries if "`core/human_steering.py`" in entry]
    diagnostics = [entry for entry in entries if "[synthetic hint diagnostics]" in entry]
    assert len(gym) == len(steering) == len(diagnostics) == 1
    assert len({gym[0], steering[0], diagnostics[0]}) == 3


def test_roadmap_distinguishes_gym_verification_from_graph_verification():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    entries = [" ".join(entry.split()) for entry in available.split("\n- ")]
    gym = next(entry for entry in entries if "`ttt/gym_contract.py`" in entry)
    graph = next(entry for entry in entries if "`unit_distance_graph`" in entry)
    assert gym != graph
    assert "injected trusted verifier" in gym
    assert "bounded coloring search" in graph


def test_gym_and_main_offline_tools_remain_documented_together():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    for entry in ("`ttt/gym_contract.py`", "`tools/harness_attribution.py`", "`consistent_hashing_lb`"):
        assert entry in available


def test_roadmap_distinguishes_gym_training_material_from_planned_kuhn_training():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    entries = [" ".join(entry.split()) for entry in available.split("\n- ")]
    gym = next(entry for entry in entries if "`ttt/gym_contract.py`" in entry)
    kuhn = next(entry for entry in entries if "kuhn_poker.score`" in entry)
    assert gym != kuhn
    assert "caller-supplied training material" in gym
    assert "Training and task registration are planned" in kuhn


def test_roadmap_preserves_routing_and_main_tools_after_merge():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    assert "`ttt/gym_contract.py`" in _available_today_section(roadmap)
    for heading, name in (
        ("7. Math & Systems Benchmarks", "resilient_routing.py"),
        ("7. Math & Systems Benchmarks", "quantum_decoder.py"),
        ("4. Prompt Evolution", "harness_ladder.py"),
        ("9. Optional Plugins/ThetaEvolve", "evox_meta.advise"),
    ):
        section = roadmap.split(f"### {heading}\n", 1)[1].split("\n### ", 1)[0]
        assert name in section.split("- Planned:", 1)[0]


def test_roadmap_keeps_gym_and_symbolic_regression_as_separate_entries():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    available = _available_today_section(roadmap)
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("- Planned:", 1)[0]
    gym = [" ".join(entry.split()) for entry in available.split("\n- ") if "`ttt/gym_contract.py`" in entry]
    symbolic = [" ".join(entry.split()) for entry in benchmarks.split("\n- Available today:") if "symbolic regression scorer" in entry]
    assert len(gym) == len(symbolic) == 1
    assert "injected trusted verifier" in gym[0]
    assert "negative RMSE and inverse node count" in symbolic[0]
    assert "training and holdout splits" in symbolic[0]


def test_prompt_roadmap_keeps_inspection_and_concurrent_reward_updates():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 4. Prompt Evolution", 1)[1].split("\n### ", 1)[0]
    available = section.split("- Planned:", 1)[0]
    entries = [" ".join(entry.split()) for entry in available.split("\n- ")]
    inspection, = [entry for entry in entries if "libreevolve inspect-prompt" in entry]
    rewards, = [entry for entry in entries if "workers sharing one `PromptDatabase`" in entry]
    assert "without printing source" in inspection
    assert "record_result(id, reward)" in rewards
    assert "Separate instances writing the same file are not coordinated" in rewards
    assert inspection != rewards
    assert not re.search(r"^(?:<<<<<<< |=======$|>>>>>>> )", section, re.MULTILINE)


def test_roadmap_distinguishes_reward_diagnosis_from_promotion():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    entry, = (item for item in roadmap.split("\n- ") if "adaptive_reward_shaping.py" in item)
    entry = " ".join(entry.split())
    assert entry.startswith("Available today:")
    assert "injected offline critic" in entry
    assert "synthetic summary" in entry
    assert "inert reward term" in entry
    assert "promote_diagnosis()" in entry
    assert "requires explicit paired evidence" in entry


def test_roadmap_keeps_prompt_inspection_and_reward_diagnosis():
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    prompt = roadmap.split("### 4. Prompt Evolution", 1)[1].split("\n### ", 1)[0]
    plugins = roadmap.split("### 9. Optional Plugins/ThetaEvolve", 1)[1].split("\n### ", 1)[0]
    assert "libreevolve inspect-prompt" in prompt.split("- Planned:", 1)[0]
    assert "promote_diagnosis()" in plugins.split("- Planned:", 1)[0]
