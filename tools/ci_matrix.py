"""Plan offline CI and partition pytest's ordered collection on each worker."""

import ast
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.request import urlopen


def matrix(mode):
    rows = []
    for system in ("ubuntu", "windows", "macos"):
        for version in ("3.11", "3.12"):
            deferred = system != "ubuntu" and version == "3.11"
            if (mode == "pr" and deferred) or (mode == "remaining" and not deferred):
                continue
            # PR test steps take 8.9 min on Windows, 5.6 on macOS and 4.6 on Linux.
            count = {"windows": 3, "macos": 2}.get(system, 1) if mode == "pr" else 1
            for index in range(1, count + 1):
                rows.append({"os": system + "-latest", "python-version": version,
                             "shard": f"{index}/{count}"})
    return rows


def partition(items, shard):
    index, count = map(int, shard.split("/"))
    if not 1 <= index <= count:
        raise ValueError("invalid CI shard")
    return items[index - 1::count]


def pytest_collection_modifyitems(items):
    # Interleave adjacent parametrizations, including slow subprocess cases.
    items[:] = partition(items, os.environ["CI_SHARD"])


def git(*args):
    return subprocess.check_output(["git", *args]).decode().rstrip("\n")


def changed(base):
    ancestor = git("merge-base", base, "HEAD")
    return git("diff", "--name-only", "-z", "--no-renames", ancestor, "HEAD").split("\0")[:-1]


def imports_test_helper(modules):
    # Match basenames conservatively to cover both absolute and relative imports.
    tests = Path(__file__).resolve().parents[1] / "tests"
    for source in tests.rglob("*.py"):
        code = source.read_bytes()
        if not any(name.encode() in code for name in modules):
            continue
        for node in ast.walk(ast.parse(code)):
            # Dynamic imports can take a module name stored in a constant.
            # Treat matching strings as possible imports without executing tests.
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value.rsplit(".", 1)[-1] in modules:
                    return True
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".")[-1] in modules:
                    return True
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if any(alias.name.split(".")[-1] in modules for alias in node.names):
                    return True
    return False


def ordinary(paths):
    # Example programs and fixtures are shared inputs to integration tests.
    if any(p.startswith("libreevolve/") and
           any(part == "examples" or "fixture" in part.lower()
               for part in Path(p).parts) for p in paths):
        return False
    if not paths or not all(
        re.fullmatch(r"README\.md|docs/.+\.md|libreevolve/.+\.py|tests/(?:.*/)?test_[^/\n]+\.py", p)
        for p in paths
    ):
        return False

    modules = {Path(p).stem for p in paths if p.startswith("tests/")}
    return not modules or not imports_test_helper(modules)


def public_api(path):
    # No token or extra permissions. Private repos and rate limits run all jobs.
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    with urlopen(url, timeout=5) as response:
        return json.load(response)


def verified(get, base, head, tree):
    # Actions reports the PR head, while checkout tests the synthetic merge.
    runs = get(f"actions/workflows/tests.yml/runs?event=pull_request&head_sha={head}")
    for run in runs["workflow_runs"]:
        if (run["event"] != "pull_request" or run["conclusion"] != "success"
                or run["head_sha"] != head or run["path"] != ".github/workflows/tests.yml"):
            continue
        if not any(pr["base"]["sha"] == base and pr["head"]["sha"] == head
                   for pr in run["pull_requests"]):
            continue
        match = re.fullmatch(r"Tests ([0-9a-f]{40})", run["display_title"])
        if match:
            tested = get("git/commits/" + match[1])
            return (tested["tree"]["sha"] == tree
                    and [p["sha"] for p in tested["parents"]] == [base, head])
    return False


def plan(event, ref, base):
    try:
        if event == "pull_request" or (event == "push" and ref == "refs/heads/main"):
            parents = git("show", "-s", "--format=%P", "HEAD").split()
            if len(parents) == 2 and parents[0] == base and ordinary(changed(base)):
                if event == "pull_request":
                    return "pr"
                if verified(public_api, base, parents[1], git("rev-parse", "HEAD^{tree}")):
                    return "remaining"
    except (HTTPException, OSError, SyntaxError, subprocess.CalledProcessError, ValueError, KeyError, TypeError):
        print("Cannot verify coverage, running the full matrix.")
    return "full"


if __name__ == "__main__":
    mode = plan(os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"], os.environ["BASE"])
    print(f"Unit matrix: {mode}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("matrix=" + json.dumps({"include": matrix(mode)}), file=output)
