from pathlib import Path


def test_math_benchmark_roadmap_keeps_standalone_utilities():
    roadmap = (Path(__file__).resolve().parents[2] / "docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    section = " ".join(section.split())
    assert "<<<<<<<" not in section
    assert "exact rational 2D star-discrepancy utility supports up to 64 points" in section
    assert "runnable `low_discrepancy_seq` Python example" in section
    assert "16-, 32-, and 64-point prefixes of one sequence" in section
    assert "deterministic Halton baseline" in section
    assert "a runnable low-discrepancy example is not yet bundled" not in section
    assert "standalone cache-policy simulator supports set-associative traces" in section
    assert "A runnable cache benchmark is still planned" in section
    assert "standalone binary codebook verifier checks exact Hamming distances" in section
    assert "optional constant weight; it is not a runnable benchmark example" in section
    assert "standalone integer van der Waerden coloring verifier" in section
    assert "it does not provide a registered benchmark or search" in section
    assert "problems/benchmarks/vehicle_routing.py" in section
    assert "problems/benchmarks/binpacking_distributions.py" in section
    assert "offline FHE NTT scheduling microbenchmark" in section


def test_bundled_examples_survive_merge():
    from libreevolve.problems.benchmarks.example_scope import bundled_example_scope

    root = Path(__file__).resolve().parents[2]
    manifest = (root / "MANIFEST.in").read_text(encoding="utf-8").splitlines()
    roadmap = (root / "docs/roadmap.md").read_text(encoding="utf-8")
    overview = roadmap.split("Bundled example tasks:", 1)[1].split("\n- ", 1)[0]
    records = {record.problem_id: record for record in bundled_example_scope()}
    for name, level in (("latin_squares_mols", "toy"), ("low_discrepancy_seq", "benchmark")):
        assert f"recursive-include libreevolve/problems/examples/{name} *.md *.txt *.yaml *.py" in manifest
        assert f"`{name}`" in overview
        assert records[name].level == level
