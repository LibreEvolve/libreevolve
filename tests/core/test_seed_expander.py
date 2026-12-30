import asyncio
import hashlib

import pytest

from libreevolve.core.candidate import DEFAULT_MAX_CANDIDATE_FILE_CHARS, CandidateWorkspace
from libreevolve.core.database import _normalize_seed_idea_metadata, validate_seed_sources
from libreevolve.core.evaluation_operation import canonical_workspace_sha256
from libreevolve.core.jsonl import StrictJsonlError
from libreevolve.core.seed_policy import (
    SEED_INDEX_MODULO,
    SEED_ISLAND_METADATA_KEY,
    pinned_seed_island,
    validate_seed_idea_origins,
)
from libreevolve.core.seed_expander import (
    Proposal,
    _prepare_expanded_seed_initialization,
    expand_initial_seeds,
)


def test_order_rejections_and_seed_preserved():
    seed = CandidateWorkspace.from_code("x = 1\n")
    before = seed.to_dict()
    digest = canonical_workspace_sha256(seed)
    script = iter([
        Proposal("x = 2\n", "full"),
        Proposal("x = 2\n", "full"),
        Proposal("x = 1\n", "full"),
        Proposal("not a diff", "diff"),
        Proposal("x = 3\n", "full"),
    ])
    calls = []

    def propose(workspace, attempt):
        calls.append((workspace.code, attempt))
        workspace.files["main.py"] = "callback changed its copy\n"
        return next(script)

    result = expand_initial_seeds(seed, 2, 9, propose)
    assert [item.workspace.code for item in result.variants] == ["x = 2\n", "x = 3\n"]
    origins = [item.seed_idea_origin for item in result.variants]
    assert origins == ["simple_baseline", "simple_baseline"]
    assert validate_seed_idea_origins(origins) == origins
    for item in result.variants:
        source = {"seed_idea_origin": item.seed_idea_origin,
                  "seed_contribution_roles": item.seed_contribution_roles}
        normalized = {}
        _normalize_seed_idea_metadata("seed", source, normalized)
        assert normalized == source
        assert item.seed_contribution_roles == ["automated_baseline_generator"]
    assert result.rejections == {"invalid": 1, "unchanged": 1, "duplicate": 1}
    assert result.attempts == 5
    assert result.stop_reason == "batch_full"
    assert calls == [("x = 1\n", i) for i in range(1, 6)]
    assert seed.to_dict() == before
    assert canonical_workspace_sha256(seed) == digest == result.seed_digest


def test_attempt_limit_and_budget_produce_deterministic_partial_results():
    seed = CandidateWorkspace.from_code("x = 1\n")

    def run(limit, budget):
        proposals = iter([Proposal("x = 2\n", "full"), Proposal("x = 2\n", "full"), None])
        return expand_initial_seeds(seed, 3, limit, lambda _seed, _attempt: next(proposals))

    partial = run(2, None)
    assert partial == run(2, None)
    assert partial.stop_reason == "attempt_limit"
    assert partial.attempts == 2
    assert partial.rejections == {"invalid": 0, "unchanged": 0, "duplicate": 1}
    exhausted = run(5, None)
    assert exhausted.stop_reason == "budget_exhausted"
    assert exhausted.attempts == 3
    assert [item.workspace.code for item in exhausted.variants] == ["x = 2\n"]


def test_edit_validation_and_unchanged_seed_identity():
    seed = CandidateWorkspace.from_code("outside = 1\n# EVOLVE-BLOCK-START\nx = 1\n# EVOLVE-BLOCK-END\n")
    script = iter([
        Proposal("<<<<<<< SEARCH\noutside = 1\n=======\noutside = 2\n>>>>>>> REPLACE", "diff"),
        Proposal("x = 2", "full"),
    ])
    result = expand_initial_seeds(seed, 1, 2, lambda *_: next(script))
    assert result.rejections["invalid"] == 1
    assert result.variants[0].workspace.code.startswith("outside = 1\n")


def test_zero_bounds_and_bad_arguments():
    seed = CandidateWorkspace.from_code("x = 1\n")
    def forbidden(*_):
        pytest.fail("callback should not be called")
    assert expand_initial_seeds(seed, 0, 3, forbidden).stop_reason == "batch_full"
    assert expand_initial_seeds(seed, 2, 0, forbidden).stop_reason == "attempt_limit"
    for requested, limit in [(-1, 1), (1, -1), (True, 1), (1, 1.5)]:
        with pytest.raises(ValueError):
            expand_initial_seeds(seed, requested, limit, forbidden)


def test_cancellation_and_callback_errors_propagate_without_mutating_seed():
    seed = CandidateWorkspace.from_code("x = 1\n")
    for error in (asyncio.CancelledError(), RuntimeError("failure")):
        def fail(workspace, _attempt):
            workspace.files.clear()
            raise error
        with pytest.raises(type(error)):
            expand_initial_seeds(seed, 1, 1, fail)
        assert seed.code == "x = 1\n"


def test_editable_paths_and_malformed_proposals_are_rejected():
    seed = CandidateWorkspace({"main.py": "x = 1\n", "helper.py": "y = 1\n"})
    proposals = iter([
        object(),
        Proposal("<<<FILE helper.py\ny = 2\n>>>FILE\n", "full"),
        Proposal("x = 2\n", "full"),
    ])
    result = expand_initial_seeds(
        seed, 1, 3, lambda *_: next(proposals), editable_paths={"main.py"}
    )
    assert result.rejections == {"invalid": 2, "unchanged": 0, "duplicate": 0}
    assert result.variants[0].workspace.files == {"main.py": "x = 2\n", "helper.py": "y = 1\n"}
    assert seed.files == {"main.py": "x = 1\n", "helper.py": "y = 1\n"}


def test_oversized_primary_replacement_is_rejected_and_batch_continues():
    seed = CandidateWorkspace.from_code("x = 1\n")
    proposals = iter([
        Proposal("x" * (DEFAULT_MAX_CANDIDATE_FILE_CHARS + 1), "full"),
        Proposal("x = 2\n", "full"),
    ])
    result = expand_initial_seeds(seed, 1, 2, lambda *_: next(proposals))
    assert result.rejections == {"invalid": 1, "unchanged": 0, "duplicate": 0}
    assert result.variants[0].workspace.code == "x = 2\n"
    assert seed.code == "x = 1\n"


@pytest.mark.parametrize("mode", ["typo", None, []])
def test_topology_proposals_with_invalid_modes_are_rejected(mode):
    seed = CandidateWorkspace.from_code("x = 1\n")
    proposal = Proposal("<<<FILE CREATE extra.py\ny = 2\n>>>FILE", mode)
    result = expand_initial_seeds(seed, 1, 1, lambda *_: proposal)
    assert result.rejections == {"invalid": 1, "unchanged": 0, "duplicate": 0}
    assert not result.variants
    assert seed.files == {"main.py": "x = 1\n"}


def test_unchanged_file_section_is_counted_as_unchanged():
    seed = CandidateWorkspace({"main.py": "x = 1\n", "empty.py": ""})
    proposal = Proposal("<<<FILE empty.py\n>>>FILE", "full")
    result = expand_initial_seeds(seed, 1, 1, lambda *_: proposal)
    assert result.rejections == {"invalid": 0, "unchanged": 1, "duplicate": 0}
    assert not result.variants


def test_expansion_initialization_aligns_accepted_variants_and_island_pins():
    seed = CandidateWorkspace.from_code("x = 1\n")
    source = {
        "seed_index": 7,
        "seed_source_path": "original.py",
        "seed_idea_origin": "researcher_hint",
        "nested": {"labels": ["kept"]},
    }
    edits = iter([
        Proposal("x = 2\n", "full"),
        Proposal("x = 2\n", "full"),  # duplicate: no position in the plan
        Proposal("x = 3\n", "full"),
        Proposal("x = 4\n", "full"),
        Proposal("x = 5\n", "full"),
    ])
    result = expand_initial_seeds(seed, 4, 5, lambda *_: next(edits))

    workspaces, sources, plan = _prepare_expanded_seed_initialization(
        seed, source, result, island_count=3, topology="star"
    )

    assert [workspace.code for workspace in workspaces] == [
        "x = 1\n", "x = 2\n", "x = 3\n", "x = 4\n", "x = 5\n"
    ]
    assert plan.island_ids == (0, 1, 2, 0, 1)
    assert plan.assignment == SEED_INDEX_MODULO
    assert [
        plan.program_metadata(i)[SEED_ISLAND_METADATA_KEY]["island_id"]
        for i in range(plan.seed_count)
    ] == [0, 1, 2, 0, 1]
    assert [
        pinned_seed_island(plan.program_metadata(i), 3)
        for i in range(plan.seed_count)
    ] == [0, 1, 2, 0, 1]
    assert sources[0] == {**source, "seed_index": 0}
    assert [record["seed_idea_origin"] for record in sources] == [
        "researcher_hint",
        "simple_baseline",
        "simple_baseline",
        "simple_baseline",
        "simple_baseline",
    ]
    assert all(
        record["seed_contribution_roles"] == ["automated_baseline_generator"]
        for record in sources[1:]
    )


def test_expansion_initialization_uses_only_seeds_before_budget_exhaustion():
    seed = CandidateWorkspace.from_code("x = 1\n")
    script = iter([Proposal("x = 2\n", "full"), None])
    result = expand_initial_seeds(seed, 4, 4, lambda *_: next(script))

    workspaces, sources, plan = _prepare_expanded_seed_initialization(
        seed, {"seed_source_path": "original.py"}, result, 3, "ring"
    )

    assert [workspace.code for workspace in workspaces] == ["x = 1\n", "x = 2\n"]
    assert len(sources) == plan.seed_count == 2
    assert plan.island_ids == (0, 1)
    assert "seed_idea_origin" not in plan.source_records(sources)[0]
    assert plan.source_records(sources)[1]["seed_idea_origin"] == "simple_baseline"


@pytest.mark.parametrize("already_generated", [False, True])
def test_expansion_sources_preserve_contribution_roles(already_generated):
    seed = CandidateWorkspace.from_code("x = 1\n")
    roles = ["human_seed_author", "prior_art"]
    if already_generated:
        roles.append("automated_baseline_generator")
    source = {"seed_contribution_roles": roles.copy()}
    expansion = expand_initial_seeds(seed, 1, 1, lambda *_: Proposal(
        "<<<FILE CREATE helper.py\ny = 2\n>>>FILE", "full"
    ))

    _, sources, plan = _prepare_expanded_seed_initialization(seed, source, expansion, 2, "ring")

    expected = ["human_seed_author", "prior_art", "automated_baseline_generator"]
    assert sources[1]["seed_contribution_roles"] == expected
    original, variant = validate_seed_sources(plan.source_records(sources))
    assert original["seed_contribution_roles"] == roles
    assert variant["seed_contribution_roles"] == expected
    assert source["seed_contribution_roles"] == roles
    assert expansion.variants[0].seed_contribution_roles == ["automated_baseline_generator"]


def test_expansion_sources_validate_and_describe_each_workspace():
    seed = CandidateWorkspace.from_code("x = 1\n")
    source = {
        "seed_index": 7,
        "seed_source_kind": "file",
        "seed_source_path": "seeds/original.py",
        "primary_file": "main.py",
        "files": ["main.py"],
        "file_count": 1,
        "seed_sha256": canonical_workspace_sha256(seed),
        "seed_digest_status": "verified",
    }
    before = dict(source)
    expansion = expand_initial_seeds(seed, 1, 1, lambda *_: Proposal(
        "<<<FILE CREATE helper.py\ny = 2\n>>>FILE", "full"
    ))
    assert len(expansion.variants) == 1
    workspaces, sources, plan = _prepare_expanded_seed_initialization(
        seed, source, expansion, 2, "ring"
    )
    assert [record["seed_index"] for record in sources] == [0, 1]
    assert sources[0]["seed_digest_status"] == "verified"
    assert sources[1]["files"] == sorted(workspaces[1].files) == ["helper.py", "main.py"]
    assert sources[1]["file_count"] == 2
    assert "seed_sha256" not in sources[1]
    assert "seed_digest_status" not in sources[1]
    assert validate_seed_sources(plan.source_records(sources))
    assert source == before


def test_expansion_sources_fit_with_large_file_inventory():
    files = {"main.py": "x = 1\n", **{
        f"module_number_{i:03}.py": "pass\n" for i in range(170)
    }}
    seed = CandidateWorkspace(files)
    source = {"seed_source_kind": "workspace", "primary_file": "main.py",
              "files": sorted(files), "file_count": len(files)}
    expansion = expand_initial_seeds(seed, 1, 1, lambda *_: Proposal("x = 2\n", "full"))
    _, sources, plan = _prepare_expanded_seed_initialization(seed, source, expansion, 2, "ring")
    original, variant = validate_seed_sources(plan.source_records(sources))
    assert original["files"] == sorted(files)
    assert "files" not in variant
    assert variant["file_count"] == 171
    assert variant["seed_idea_origin"] == "simple_baseline"
    assert variant["seed_contribution_roles"] == ["automated_baseline_generator"]
    assert source["files"] == sorted(files)


def test_expansion_sources_trim_multiple_inventories_and_keep_counts():
    files = {"main.py": "x = 1\n", **{
        f"module_{i:03}_{'a' * 50}.py": "pass\n" for i in range(80)
    }}
    static = [{
        "path": f"asset_{i:03}_{'b' * 50}.bin", "kind": "binary",
        "sha256": hashlib.sha256(b"old").hexdigest(), "bytes": 3,
        "source_kind": "direct_workspace_record", "mutation_policy": "llm_editable",
        "content_b64": "b2xk",
    } for i in range(80)]
    seed = CandidateWorkspace(files, static_files=static)
    source = {"files": sorted(files), "static_files": [item["path"] for item in static]}
    expansion = expand_initial_seeds(seed, 1, 1, lambda *_: Proposal("x = 2\n", "full"))
    _, sources, plan = _prepare_expanded_seed_initialization(seed, source, expansion, 2, "ring")
    records = validate_seed_sources(plan.source_records(sources))
    for record in records:
        assert "files" not in record and "static_files" not in record
        assert record["file_count"] == 81
        assert record["static_file_count"] == 80
    assert records[1]["seed_idea_origin"] == "simple_baseline"
    assert len(source["files"]) == 81 and len(source["static_files"]) == 80


@pytest.mark.parametrize("metadata", [{}, {"allowed_reserved_paths": [".entry.py", ".old.py"]}])
def test_expansion_sources_keep_workspace_permissions_when_trimming_files(metadata):
    allowed = {".entry.py", ".config.py"}
    files = {".entry.py": "x = 1\n", **{
        f"module_{i:03}_{'a' * 50}.py": "pass\n" for i in range(80)
    }}
    seed = CandidateWorkspace(files, primary_file=".entry.py", allowed_reserved_paths=allowed)
    source = {"primary_file": ".entry.py", "files": sorted(files), **metadata}
    expansion = expand_initial_seeds(seed, 1, 1, lambda *_: Proposal("x = 2\n", "full"))
    workspaces, sources, plan = _prepare_expanded_seed_initialization(
        seed, source, expansion, 2, "ring"
    )
    records = validate_seed_sources(plan.source_records(sources))
    assert len(records) == 2
    for workspace, record in zip(workspaces, records, strict=True):
        assert record["allowed_reserved_paths"] == sorted(workspace.allowed_reserved_paths)
        assert workspace.allowed_reserved_paths == allowed
        assert "files" not in record
        assert record["file_count"] == len(files)
    assert source == {"primary_file": ".entry.py", "files": sorted(files), **metadata}


def test_expansion_rejects_permissions_too_large_even_without_inventories():
    allowed = {".entry.py", *(f".reserved_{i:03}_{'a' * 50}" for i in range(80))}
    seed = CandidateWorkspace({".entry.py": "x = 1\n"}, primary_file=".entry.py",
                              allowed_reserved_paths=allowed)
    source = {"primary_file": ".entry.py", "files": [".entry.py"],
              "allowed_reserved_paths": sorted(allowed)}
    expansion = expand_initial_seeds(seed, 1, 1, lambda *_: Proposal("x = 2\n", "full"))
    with pytest.raises(StrictJsonlError, match=r"seed_sources\[0\] JSON exceeds 4096 chars"):
        _prepare_expanded_seed_initialization(seed, source, expansion, 2, "ring")
    assert source["allowed_reserved_paths"] == sorted(allowed)
    assert source["files"] == [".entry.py"]


@pytest.mark.parametrize("origin", ["prior_art_derived", "unknown"])
@pytest.mark.parametrize("variant_count", [0, 1])
def test_expansion_preserves_source_only_origins(origin, variant_count):
    seed = CandidateWorkspace.from_code("x = 1\n")
    expansion = expand_initial_seeds(
        seed, variant_count, 1, lambda *_: Proposal("x = 2\n", "full")
    )
    _, sources, plan = _prepare_expanded_seed_initialization(
        seed, {"seed_idea_origin": origin}, expansion, 2, "ring"
    )
    applied = plan.source_records(sources)
    assert applied[0]["seed_idea_origin"] == origin
    if variant_count:
        assert applied[1]["seed_idea_origin"] == "simple_baseline"
    assert validate_seed_sources(applied)


@pytest.mark.parametrize("permissions", [frozenset(), frozenset({".config.py", ".extra.py"})])
def test_expansion_initialization_rejects_changed_reserved_paths(permissions):
    seed = CandidateWorkspace(
        {"main.py": "x = 1\n"}, allowed_reserved_paths=frozenset({".config.py"})
    )
    proposal = Proposal("<<<FILE CREATE .config.py\ny = 2\n>>>FILE", "full")
    expansion = expand_initial_seeds(seed, 1, 1, lambda *_: proposal)
    assert ".config.py" in expansion.variants[0].workspace.files

    changed = CandidateWorkspace(dict(seed.files), allowed_reserved_paths=permissions)
    assert canonical_workspace_sha256(changed) == expansion.seed_digest
    with pytest.raises(ValueError, match="allowed_reserved_paths"):
        _prepare_expanded_seed_initialization(changed, {}, expansion, 2, "ring")


def test_expansion_initialization_copies_source_metadata_and_checks_original():
    seed = CandidateWorkspace.from_code("x = 1\n")
    source = {"nested": {"labels": ["input"]}}
    expansion = expand_initial_seeds(
        seed, 1, 1, lambda *_: Proposal("x = 2\n", "full")
    )
    workspaces, sources, _ = _prepare_expanded_seed_initialization(
        seed, source, expansion, 2, "line"
    )
    sources[0]["nested"]["labels"].append("returned")
    sources[1]["nested"]["labels"].append("returned")
    workspaces[0].files["main.py"] = "returned\n"
    assert source == {"nested": {"labels": ["input"]}}
    assert seed.code == "x = 1\n"

    changed_seed = CandidateWorkspace.from_code("x = changed\n")
    with pytest.raises(ValueError, match="does not match expansion result"):
        _prepare_expanded_seed_initialization(changed_seed, source, expansion, 2, "line")


@pytest.mark.parametrize("rejection", ["unchanged", "duplicate"])
def test_identical_binary_replacement_does_not_fill_batch(rejection):
    seed = CandidateWorkspace(
        files={"main.py": "x = 1\n"},
        static_files=[{
            "path": "fixture.bin",
            "kind": "binary",
            "sha256": hashlib.sha256(b"old").hexdigest(),
            "bytes": 3,
            "source_kind": "direct_workspace_record",
            "mutation_policy": "llm_editable",
            "content_b64": "b2xk",
        }],
    )
    digest = canonical_workspace_sha256(seed)
    text_edit = "<<<FILE main.py\nx = 2\n>>>FILE\n"
    same_binary = "<<<FILE STATIC fixture.bin\nb2xk\n>>>FILE"
    new_binary = "<<<FILE STATIC fixture.bin\nbmV3\n>>>FILE"
    if rejection == "duplicate":
        edits = [text_edit, text_edit + same_binary, new_binary]
    else:
        edits = [same_binary, new_binary]

    result = expand_initial_seeds(
        seed, len(edits) - 1, len(edits), lambda _, i: Proposal(edits[i - 1], "full")
    )

    assert result.rejections[rejection] == 1
    assert result.stop_reason == "batch_full"
    assert result.attempts == len(edits)
    assert result.variants[-1].workspace.static_files[0]["content_b64"] == "bmV3"
    assert result.seed_digest == canonical_workspace_sha256(seed) == digest
