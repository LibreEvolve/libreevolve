from pathlib import Path


def test_roadmap_keeps_standalone_benchmarks():
    roadmap = (Path(__file__).resolve().parents[1] / "docs" / "roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    assert "van der Waerden coloring verifier" in benchmarks
    assert "problems/benchmarks/cvar_portfolio.py" in benchmarks
    assert "problems/benchmarks/graph_layout.py" in benchmarks
    assert "binary codebook verifier" in benchmarks
    available = benchmarks.split("- Planned:", 1)[0]
    assert "offline register-allocation scoring kernel" in available
    assert "verilog_rtl_harness.py" in available
    assert "quantum_decoder.py" in available
    assert "offline Kuhn poker oracle" in available
    assert "standalone DNA consensus scorer" in available
    assert "standalone Schur partition checker" in available
    assert "binpacking_distributions.py" in available
    assert "offline FHE NTT scheduling microbenchmark" in available
    assert not any(line.startswith(("<<<<<<<", "=======", ">>>>>>>")) for line in benchmarks.splitlines())
