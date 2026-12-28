from pathlib import Path


def test_roadmap_keeps_standalone_benchmarks():
    roadmap = (Path(__file__).resolve().parents[1] / "docs" / "roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    assert "van der Waerden coloring verifier" in benchmarks
    assert "problems/benchmarks/cvar_portfolio.py" in benchmarks
    assert "problems/benchmarks/graph_layout.py" in benchmarks
    assert "binary codebook verifier" in benchmarks


def test_roadmap_keeps_bin_covering_and_incoming_benchmark():
    roadmap = (Path(__file__).resolve().parents[1] / "docs" / "roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    assert "<<<<<<<" not in benchmarks
    assert "standalone online bin-covering helper" in benchmarks
    assert "offline FHE NTT scheduling microbenchmark" in benchmarks
