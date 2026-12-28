"""Validation and atomicity of saved CVT configuration."""

import copy
import json

import pytest

from libreevolve.population.cvt_elites import CVTArchive
from libreevolve.population.program import Program


def populated(samples=1):
    archive = CVTArchive({"x": [0, 1], "y": [-1, 1]}, 1, seed=0, samples=samples, iterations=1)
    programs = {}
    for name, fitness, point in [("winner", 1.0, [0, 0]), ("other", 0.5, [1, 1])]:
        program = Program(
            id=name,
            code="x = 1",
            fitness=fitness,
            evaluation={"is_valid": True, "metadata": {"descriptors": point}},
        )
        programs[name] = program
        archive.add(program)
    return archive, programs


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("centroids", "seed"), False),
        (("centroids", "seed"), 0.0),
        (("centroids", "n_centroids"), True),
        (("centroids", "n_centroids"), 1.0),
        (("centroids", "samples"), True),
        (("centroids", "samples"), 1.0),
        (("centroids", "iterations"), True),
        (("centroids", "iterations"), 1.0),
        (("centroids", "algorithm"), "different"),
        (("centroids", "sha256"), "different"),
        (("centroids",), []),
        (("descriptor_space", "axes", 0, "bounds", 0), False),
        (("descriptor_space", "axes", 0, "bounds", 1), True),
        (("descriptor_space", "axes", 1, "bounds", 1), True),
        (("descriptor_space", "axes"), "invalid"),
        (("descriptor_space", "axes", 0, "bounds"), [0]),
        (("descriptor_space", "schema"), "different"),
        (("descriptor_space",), []),
    ],
)
def test_invalid_settings_preserve_archive_and_insertion_coordinates(path, value):
    archive, programs = populated()
    before = archive.state_snapshot()
    coordinates = {
        name: (archive.insertion_cell(name), archive.insertion_descriptors(name))
        for name in programs
    }
    snapshot = copy.deepcopy(before)
    target = snapshot
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValueError):
        archive.restore_state_snapshot(snapshot, programs)
    assert archive.state_snapshot() == before
    assert {
        name: (archive.insertion_cell(name), archive.insertion_descriptors(name))
        for name in programs
    } == coordinates
    assert archive.occupied_cells()[0] is programs["winner"]


def test_reordered_axes_preserve_archive():
    archive, programs = populated()
    before = archive.state_snapshot()
    coordinates = {
        name: (archive.insertion_cell(name), archive.insertion_descriptors(name))
        for name in programs
    }
    snapshot = copy.deepcopy(before)
    snapshot["descriptor_space"]["axes"].reverse()
    with pytest.raises(ValueError, match="descriptor_space"):
        archive.restore_state_snapshot(snapshot, programs)
    assert archive.state_snapshot() == before
    assert {
        name: (archive.insertion_cell(name), archive.insertion_descriptors(name))
        for name in programs
    } == coordinates


@pytest.mark.parametrize("samples", [None, 1])
def test_json_round_trip_accepts_numeric_bounds_and_default_samples(samples):
    archive, programs = populated(samples)
    snapshot = json.loads(json.dumps(archive.state_snapshot()))
    snapshot["descriptor_space"]["axes"][0]["bounds"] = [0, 1]
    archive.restore_state_snapshot(snapshot, programs)
    assert archive.state_snapshot() == snapshot
    assert archive.insertion_cell("winner") == snapshot["cells"][0]["cell"]
    assert archive.insertion_descriptors("winner") == {"x": 0.0, "y": 0.0}
