"""Offline coverage for the Tests workflow's matrix and merge evidence."""

from pathlib import Path
import subprocess

import pytest
import yaml

from tools import ci_matrix as ci


BASE, HEAD, TREE, MERGE = (c * 40 for c in "abcd")
CHANGES = ["docs/roadmap.md", "libreevolve/core/loop.py", "tests/core/test_async_evaluator_loop_wiring.py"]


def pairs(rows):
    return {(r["os"], r["python-version"]) for r in rows}


def test_matrix_coverage_and_shards():
    full = ci.matrix("full")
    pr = ci.matrix("pr")
    remaining = ci.matrix("remaining")
    assert pairs(full) == {
        (os + "-latest", version)
        for os in ("ubuntu", "windows", "macos")
        for version in ("3.11", "3.12")
    }
    assert pairs(remaining) == {("windows-latest", "3.11"), ("macos-latest", "3.11")}
    assert pairs(pr).isdisjoint(pairs(remaining))
    assert pairs(pr + remaining) == pairs(full)
    for rows in (full, pr, remaining):
        for pair in pairs(rows):
            group = [r for r in rows if (r["os"], r["python-version"]) == pair]
            items = list(range(101))
            assert sorted(i for r in group for i in ci.partition(items, r["shard"])) == items
            assert sum(r["shard"].startswith("1/") for r in group) == 1


@pytest.mark.parametrize("path", [
    ".github/workflows/tests.yml", ".github/actions/setup/action.yml", "uv.lock",
    "site/requirements.txt", "pyproject.toml", "MANIFEST.in", "tests/conftest.py",
    "tests/core/__init__.py", "tests/_fixtures.py", "tests/llm/provider_fakes.py",
    "libreevolve/examples/toolchain.lock", "docs/conf.py", "unknown", "tests/test_a.py\n",
])
def test_uncertain_or_shared_change_requires_every_job(path):
    assert not ci.ordinary(CHANGES + [path])


@pytest.mark.parametrize("path", [
    "libreevolve/problems/examples/workspace_math/source_setup/fixture_lib_v1/pkg/helpers.py",
    "libreevolve/problems/examples/bin_packing/validate.py",
    "libreevolve/problems/benchmarks/matrix_cascade_fixture.py",
    "tests/core/test_core_dump_suppression.py",  # Imported via importlib using MODULE.
])
def test_shared_python_inputs_require_full_plan(path, monkeypatch):
    monkeypatch.setattr(ci, "changed", lambda base: [path])
    monkeypatch.setattr(ci, "git", lambda *args: BASE + " " + HEAD)
    monkeypatch.setattr(ci, "verified", lambda *args: True)
    assert ci.plan("pull_request", "refs/pull/1/merge", BASE) == "full"
    assert ci.plan("push", "refs/heads/main", BASE) == "full"


@pytest.mark.parametrize("path", [
    "tests/core/test_loop_characterization.py", "tests/core/test_loop.py",
    "tests/test_cli.py", "tests/benchmarks/test_matrix_rank_witness.py",
])
def test_imported_test_helpers_require_every_job(path):
    assert not ci.ordinary([path])


def test_sdist_manifest_includes_planner_for_shipped_tests():
    manifest = Path("MANIFEST.in").read_text(encoding="utf-8").splitlines()
    assert "include tools/ci_matrix.py" in manifest


def test_diff_includes_removed_paths_and_uses_merge_base(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-q")
    (tmp_path / "uv.lock").touch()
    git("add", ".")
    git("-c", "user.name=CI", "-c", "user.email=ci@example.org", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    git("mv", "uv.lock", "README.md")
    git("-c", "user.name=CI", "-c", "user.email=ci@example.org", "commit", "-qm", "rename")
    assert set(ci.changed(base)) == {"uv.lock", "README.md"}
    assert not ci.ordinary([])
    assert ci.ordinary(CHANGES)


@pytest.mark.parametrize("bad", [
    None, "conclusion", "event", "head_sha", "path", "display_title", "tree", "parents",
    "base", "unlinked",
])
def test_only_successful_same_tree_pr_with_same_parents_counts(bad):
    run = dict(conclusion="success", event="pull_request", head_sha=HEAD,
               path=".github/workflows/tests.yml", display_title="Tests " + MERGE)
    run["pull_requests"] = [{"base": {"sha": BASE}, "head": {"sha": HEAD}}]
    if bad == "base":
        run["pull_requests"][0]["base"]["sha"] = "other"
    if bad == "unlinked":
        run["pull_requests"] = []
    commit = dict(tree={"sha": TREE}, parents=[{"sha": BASE}, {"sha": HEAD}])
    if bad in run:
        run[bad] = "other"
    if bad == "tree":
        commit["tree"]["sha"] = "other"
    if bad == "parents":
        commit["parents"].reverse()

    def get(path):
        if path.startswith("actions/workflows/tests.yml/runs?"):
            return {"workflow_runs": [run]}
        assert path == "git/commits/" + MERGE
        return commit

    assert ci.verified(get, BASE, HEAD, TREE) == (bad is None)


def test_plan_defaults_to_full(monkeypatch):
    monkeypatch.setattr(ci, "changed", lambda base: CHANGES)
    monkeypatch.setattr(ci, "git", lambda *args: BASE + " " + HEAD)
    monkeypatch.setattr(ci, "verified", lambda *args: True)
    assert ci.plan("pull_request", "refs/pull/1/merge", BASE) == "pr"
    assert ci.plan("push", "refs/heads/main", BASE) == "remaining"
    assert ci.plan("push", "refs/heads/topic", BASE) == "full"
    assert ci.plan("push", "refs/heads/main", HEAD) == "full"
    for event in ("workflow_dispatch", "schedule"):
        assert ci.plan(event, "refs/heads/main", BASE) == "full"

    monkeypatch.setattr(ci, "git", lambda *args: BASE)
    assert ci.plan("push", "refs/heads/main", BASE) == "full"
    monkeypatch.setattr(ci, "git", lambda *args: BASE + " " + HEAD)
    monkeypatch.setattr(ci, "verified", lambda *args: False)
    assert ci.plan("push", "refs/heads/main", BASE) == "full"

    def unavailable(*args):
        raise OSError("offline")

    monkeypatch.setattr(ci, "verified", unavailable)
    assert ci.plan("push", "refs/heads/main", BASE) == "full"
    monkeypatch.setattr(ci, "changed", unavailable)
    assert ci.plan("pull_request", "", BASE) == "full"


def test_workflow_runs_site_once_and_keeps_independent_gates():
    for workflow in ("tests", "alpha-installed"):
        with open(f".github/workflows/{workflow}.yml", encoding="utf-8") as stream:
            config = yaml.load(stream, Loader=yaml.BaseLoader)
        for event in ("push", "pull_request"):
            assert "**" in config["on"][event]["paths"]
        assert config["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    with open(".github/workflows/tests.yml", encoding="utf-8") as stream:
        jobs = yaml.safe_load(stream)["jobs"]
    unit = jobs["unit"]
    assert "needs.plan.outputs.matrix" in unit["strategy"]["matrix"]
    steps = {s.get("name"): s for s in unit["steps"]}
    assert "matrix.shard" in steps["Run unit tests"]["env"]["CI_SHARD"]
    assert "-p tools.ci_matrix" in steps["Run unit tests"]["run"]
    for step in ("Install pinned site dependencies", "Run site tests"):
        assert steps[step]["if"] == "startsWith(matrix.shard, '1/')"
    for name in ("secrets", "release_artifact"):
        assert "if" not in jobs[name] and "needs" not in jobs[name]


@pytest.mark.parametrize("shard", ["0/3", "4/3", "bad"])
def test_invalid_shard_fails(shard):
    with pytest.raises(ValueError):
        ci.partition([1, 2], shard)
