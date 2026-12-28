from pathlib import Path


def test_roadmap_keeps_standalone_benchmarks():
    roadmap = (Path(__file__).resolve().parents[1] / "docs" / "roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    assert "van der Waerden coloring verifier" in benchmarks
    assert "problems/benchmarks/cvar_portfolio.py" in benchmarks
    assert "problems/benchmarks/graph_layout.py" in benchmarks
    assert "binary codebook verifier" in benchmarks
    assert "\n- Available today: the standalone Schur partition checker" in benchmarks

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


def test_roadmap_lists_bin_covering_and_packing_distributions_separately():
    roadmap = (Path(__file__).resolve().parents[1] / "docs" / "roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    assert "<<<<<<<" not in benchmarks
    entries = benchmarks.split("\n- Available today:")[1:]
    covering = next(entry for entry in entries if "standalone online bin-covering helper" in entry)
    assert any("binpacking_distributions.py" in entry and entry != covering for entry in entries)
    assert "offline FHE NTT scheduling microbenchmark" in benchmarks


def test_roadmap_keeps_bin_covering_and_dna_consensus_entries():
    roadmap = (Path(__file__).resolve().parents[1] / "docs" / "roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    entries = benchmarks.split("\n- Available today:")[1:]
    covering = next(entry for entry in entries if "standalone online bin-covering helper" in entry)
    assert any("standalone DNA consensus scorer" in entry and entry != covering for entry in entries)
    assert "Planned: register the DNA consensus example" in benchmarks
    assert all(marker not in benchmarks for marker in ("<<<<<<<", "=======", ">>>>>>>"))


def test_roadmap_lists_bin_covering_and_rtl_as_separate_available_entries():
    roadmap = (Path(__file__).resolve().parents[1] / "docs" / "roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    available = benchmarks.split("- Planned:", 1)[0]
    entries = available.split("\n- Available today:")[1:]
    covering = next(entry for entry in entries if "standalone online bin-covering helper" in entry)
    rtl = next(entry for entry in entries if "verilog_rtl_harness.py" in entry)
    assert covering != rtl
    assert not any(line.startswith(("<<<<<<<", "=======", ">>>>>>>")) for line in benchmarks.splitlines())


def test_roadmap_lists_bin_covering_and_circle_packing_separately():
    roadmap = (Path(__file__).resolve().parents[1] / "docs" / "roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    available = benchmarks.split("- Planned:", 1)[0]
    assert not any(line.startswith(("<<<<<<<", "=======", ">>>>>>>")) for line in available.splitlines())
    entries = available.split("\n- Available today:")[1:]
    covering = next(entry for entry in entries if "standalone online bin-covering helper" in entry)
    circle = next(entry for entry in entries if "libreevolve.tools.nlp_baseline.run_circle_packing" in entry)
    assert covering != circle


def test_roadmap_lists_bin_covering_and_symbolic_regression_separately():
    roadmap = (Path(__file__).resolve().parents[1] / "docs" / "roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    available = benchmarks.split("- Planned:", 1)[0]
    assert not any(line.startswith(("<<<<<<<", "=======", ">>>>>>>")) for line in available.splitlines())
    entries = available.split("\n- Available today:")[1:]
    covering = next(entry for entry in entries if "standalone online bin-covering helper" in entry)
    scorer = next(entry for entry in entries if "symbolic regression scorer" in entry)
    assert covering != scorer
