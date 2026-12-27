import copy
import random

import pytest

from libreevolve.core.config import Config
from libreevolve.population.islands import IslandModel, MigrationPolicy
from libreevolve.population.program import Program


def model(seed=12, **kwargs):
    return IslandModel(Config(n_islands=2, migration_ratio=1.0, seed=seed, **kwargs),
                       rng=random.Random(seed), cvt_descriptor_space={"x": [0, 1]},
                       cvt_num_centroids=2, cvt_samples=30)


def program(name, score, x=None):
    metadata = {} if x is None else {"descriptors": {"x": x}}
    return Program(id=name, code=name, fitness=score,
                   evaluation={"is_valid": True, "metadata": metadata})


def test_seed_replacement_sampling_and_missing_descriptor():
    a, b = model(), model()
    assert [i.centroid_digest for i in a.islands] == [i.centroid_digest for i in b.islands]
    before = a.state_snapshot()
    assert a.add(program("missing", 1))["reason"] == "missing_descriptors"
    assert a.state_snapshot()["archive_contents"] == before["archive_contents"]
    one, two, better = program("one", 1, 0), program("two", 2, 1), program("better", 3, 0)
    for p in (one, two, better):
        assert a.add(p)["search_state_changed"]
    assert a.islands[0].occupied_cells() == [better]
    assert a.sample("exploit", {"better"}).id == "two"
    assert {p.id for p in a.sample_diverse(4, {"better"})} == {"two"}


def test_migration_and_snapshot_bind_insertion_descriptors():
    a = model()
    one, two = program("one", 1, 0), program("two", 2, 1)
    a.add(one)
    a.add(two)
    one.evaluation["metadata"]["descriptors"] = {"x": 1}
    events = a.migrate_with_policy(MigrationPolicy(), 1)
    assert all(e["admitted"] for e in events)
    assert a.islands[1].insertion_descriptors("one") == {"x": 0.0}
    snapshot = a.state_snapshot()
    restored = model()
    restored.restore_archive_state(snapshot, {"one": one, "two": two})
    assert restored.state_snapshot() == snapshot
    assert restored.islands[1].insertion_descriptors("one") == {"x": 0.0}
    changed = model(13)
    before = changed.state_snapshot()
    with pytest.raises(ValueError, match="centroids"):
        changed.restore_archive_state(snapshot, {"one": one, "two": two})
    assert changed.state_snapshot() == before
    bad = copy.deepcopy(snapshot)
    del bad["archive_contents"]["islands"][1]["archive"]["cells"][0]["descriptors"]
    before = restored.state_snapshot()
    with pytest.raises(ValueError):
        restored.restore_archive_state(bad, {"one": one, "two": two})
    assert restored.state_snapshot() == before


def test_unsupported_pareto_policy_and_grid_snapshot():
    with pytest.raises(ValueError, match="scalar"):
        model(archive_replacement_policy="pareto_front")
    grid = IslandModel(Config(n_islands=2))
    snapshot = grid.state_snapshot()
    assert snapshot["archive_contents"]["islands"][0]["archive"]["schema"] != "libreevolve.cvt_archive.v1"
    restored = IslandModel(Config(n_islands=2))
    restored.restore_archive_state(snapshot, {})
    assert restored.state_snapshot() == snapshot


def test_retained_identity_cannot_drift_and_restore_rejects_duplicate_ids():
    a = model()
    original = program("original", 2, 0)
    a.add(original)
    first = a.islands[0].state_snapshot()
    original.evaluation["metadata"]["descriptors"] = {"x": 1}
    event = a.islands[0].add(original)
    assert event["reason"] == "already_present"
    assert a.islands[0].state_snapshot() == first
    snapshot = a.state_snapshot()
    cell = snapshot["archive_contents"]["islands"][0]["archive"]["cells"][0]
    other_cell = 1 - cell["cell"]
    duplicate = {"cell": other_cell, "program_id": original.id, "descriptors": {"x": 1.0}}
    snapshot["archive_contents"]["islands"][0]["archive"]["cells"].append(duplicate)
    with pytest.raises(ValueError, match="duplicated"):
        a.restore_archive_state(snapshot, {original.id: original})
    assert a.islands[0].state_snapshot() == first
