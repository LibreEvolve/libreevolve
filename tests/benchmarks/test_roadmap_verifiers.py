"""Keep standalone benchmark descriptions when updating the roadmap."""

from pathlib import Path


def test_roadmap_describes_standalone_benchmarks() -> None:
    path = Path(__file__).resolve().parents[2] / "docs" / "roadmap.md"
    roadmap = " ".join(path.read_text(encoding="utf-8").split())
    assert "standalone Schur partition checker" in roadmap
    assert "coverage and sum-free classes for three, four or five classes" in roadmap
    assert "standalone integer van der Waerden coloring verifier" in roadmap
    assert "two-color length-four and length-five and three-color length-three" in roadmap
    assert "graph_layout.py` scores supplied vertex orderings exactly for bandwidth and profile" in roadmap
    assert "deterministic Cuthill–McKee baseline" in roadmap

    assert "bounded online knapsack simulator and exact offline integer oracle" in roadmap
    assert "example task and held-out evaluator are still planned" in roadmap


def test_standalone_tools_have_separate_roadmap_entries() -> None:
    path = Path(__file__).resolve().parents[2] / "docs" / "roadmap.md"
    lines = path.read_text(encoding="utf-8").splitlines()
    assert not any(line.startswith(("<<<<<<< ", "=======", ">>>>>>> ")) for line in lines)
    for name in (
        "`libreevolve.tools.nlp_baseline.run_circle_packing` runs",
        "the standalone `verify_nikodym`",
        "a standalone offline Ramsey verifier",
        "the offline Kuhn poker oracle",
        "`problems/benchmarks/vehicle_routing.py`",
        "the standalone DNA consensus scorer",
        "the standalone Schur partition checker",
        "the offline register-allocation scoring kernel",
        "the standalone job-shop simulator",
        "opt-in offline bin-packing distribution comparisons",
        "the offline FHE NTT scheduling microbenchmark",
    ):
        assert any(line.startswith(f"- Available today: {name}") for line in lines), name


def test_circle_packing_and_vehicle_routing_descriptions_survive_merge() -> None:
    path = Path(__file__).resolve().parents[2] / "docs" / "roadmap.md"
    entries = path.read_text(encoding="utf-8").split("- Available today: ")
    circle = next(entry for entry in entries if entry.startswith("`libreevolve.tools.nlp_baseline.run_circle_packing`"))
    routing = next(entry for entry in entries if entry.startswith("`problems/benchmarks/vehicle_routing.py`"))
    assert "cooperative elapsed-time budget" in circle
    assert "detects SCIP availability" in circle
    assert "capacity, time windows and one visit per customer" in routing
    routing = " ".join(routing.split())
    assert "builds deterministic regret-insertion and nearest-neighbor tours" in routing
    assert "compares complete feasible results by distance and fleet count" in routing
    assert "Example packaging, candidate evaluation and holdout maps remain planned" in routing


def test_circle_packing_and_register_allocation_survive_merge() -> None:
    path = Path(__file__).resolve().parents[2] / "docs" / "roadmap.md"
    entries = path.read_text(encoding="utf-8").split("- Available today: ")
    circle = next(entry for entry in entries if entry.startswith("`libreevolve.tools.nlp_baseline.run_circle_packing`"))
    allocation = next(entry for entry in entries if entry.startswith("the offline register-allocation scoring kernel"))
    assert "cooperative elapsed-time budget" in circle
    assert "detects SCIP availability" in circle
    assert "weighted spill costs" in allocation
    assert "held-out generation are still planned" in allocation
    assert "<<<<<<<" not in circle + allocation
    assert ">>>>>>>" not in circle + allocation
    assert "=======" not in circle + allocation


def test_compiler_timing_and_nikodym_descriptions_survive_merge() -> None:
    path = Path(__file__).resolve().parents[2] / "docs" / "roadmap.md"
    roadmap = path.read_text(encoding="utf-8")
    assert not any(line.startswith(("<<<<<<< ", "=======", ">>>>>>> ")) for line in roadmap.splitlines())
    entries = [" ".join(entry.split()) for entry in roadmap.split("- Available today: ")]
    compiler = next(entry for entry in entries if entry.startswith("`problems/benchmarks/compiler_ir_harness.py`"))
    nikodym = next(entry for entry in entries if entry.startswith("the standalone `verify_nikodym`"))
    assert "checks seeded simulator inputs before timing complete pass sequences offline" in compiler
    assert "do not prove equivalence" in compiler
    assert "do not measure native compiler performance" in compiler
    assert "over small prime fields within enumeration limits" in nikodym
    assert "does not support extension fields or certify optimality" in nikodym
