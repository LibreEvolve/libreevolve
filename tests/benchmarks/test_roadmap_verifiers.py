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
        "the offline Kuhn poker oracle",
        "`problems/benchmarks/vehicle_routing.py`",
        "the standalone DNA consensus scorer",
        "the standalone Schur partition checker",
        "opt-in offline bin-packing distribution comparisons",
        "the offline FHE NTT scheduling microbenchmark",
    ):
        assert any(line.startswith(f"- Available today: {name}") for line in lines), name
