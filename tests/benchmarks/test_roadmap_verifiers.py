"""Keep both standalone verifier descriptions when updating the roadmap."""

from pathlib import Path


def test_roadmap_describes_both_standalone_verifiers() -> None:
    roadmap = (Path(__file__).resolve().parents[2] / "docs" / "roadmap.md").read_text()
    assert "standalone Schur partition checker" in roadmap
    assert "coverage and sum-free classes for three, four or five classes" in roadmap
    assert "standalone integer van der Waerden coloring verifier" in roadmap
    assert "two-color length-four and length-five and three-color length-three" in roadmap
