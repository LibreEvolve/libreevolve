"""Keep preview documentation and package declarations aligned."""

from pathlib import Path
import re
import tomllib

import yaml

from libreevolve.llm.backend_registry import builtin_backend_registry


def test_preview_scope_and_honest_limits_are_documented():
    for path in ("README.md", "AGENTS.md", "docs/alpha-quickstart.md"):
        text = " ".join(Path(path).read_text(encoding="utf-8").lower().split())
        assert "engineering preview" in text
        assert "gpt-5.6-luna" in text
        assert "high" in text
        assert "not a security sandbox" in text
        assert "unknown" in text
    assert "experimental" in Path("README.md").read_text()
    assert "external usability" in Path("README.md").read_text()


def test_local_documentation_links_resolve():
    files = [Path("README.md"), Path("AGENTS.md"), *Path("docs").glob("*.md")]
    for path in files:
        for target in re.findall(r"\]\(([^)]+)\)", path.read_text(encoding="utf-8")):
            if "://" in target or target.startswith("#"):
                continue
            relative = target.split("#", 1)[0]
            assert (path.parent / relative).exists(), (str(path), target)


EPICS = (
    "Core Loop & Async Distributed",
    "LLM Ensemble",
    "Mutation Engines",
    "Prompt Evolution",
    "Population/QD",
    "Evaluation & Sandboxing",
    "Math & Systems Benchmarks",
    "Multi-Language Runners",
    "Optional Plugins/ThetaEvolve",
    "Observability & Provenance",
)
PROVIDER_SDKS = ("anthropic", "openai", "google-genai", "ollama", "pypdf", "dotenv")


def _available_today_section(text: str) -> str:
    start = text.index("## Available today")
    end = text.index("\n## ", start + 1)
    return text[start:end]


def _bundled_examples() -> set[str]:
    examples = Path("libreevolve/problems/examples")
    return {
        p.name
        for p in examples.iterdir()
        if p.is_dir()
        and p.name != "__pycache__"
        and any(f.is_file() and "__pycache__" not in f.parts for f in p.rglob("*"))
    }


def test_validated_lane_stays_available_and_core_dependencies_stay_offline():
    registry = builtin_backend_registry()
    assert "codex" in registry
    assert "bin_packing" in _bundled_examples()
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    dependencies = " ".join(project["dependencies"]).lower()
    for sdk in PROVIDER_SDKS:
        assert sdk not in dependencies, f"{sdk} must stay an optional extra"


def test_every_shipped_backend_and_example_is_listed_as_available_today():
    available = _available_today_section(Path("docs/roadmap.md").read_text(encoding="utf-8"))
    for name in (*builtin_backend_registry(), *_bundled_examples()):
        assert f"`{name}`" in available, name


def test_charter_docs_cover_every_epic_with_available_and_planned_split():
    for path in ("README.md", "AGENTS.md", "docs/roadmap.md"):
        text = Path(path).read_text(encoding="utf-8")
        assert "arXiv:2506.13131" in text, path
        for epic in EPICS:
            assert epic in text, (path, epic)
        lower = text.lower()
        assert "available today" in lower, path
        assert "planned" in lower, path
    roadmap = Path("docs/roadmap.md").read_text(encoding="utf-8")
    assert roadmap.index("## Available today") < roadmap.index("## Planned or proposed work")
    for epic in EPICS:
        section = roadmap[roadmap.index(epic):]
        section = section[: section.find("\n### ", 1) if "\n### " in section else len(section)]
        assert "Available today:" in section, epic
        assert "Planned:" in section, epic


def test_charter_docs_keep_honest_boundaries_and_avoid_win_claims():
    for path in ("README.md", "AGENTS.md", "docs/roadmap.md"):
        text = " ".join(Path(path).read_text(encoding="utf-8").split())
        lower = text.lower()
        assert "not a security sandbox" in lower, path
        assert "held-out" in lower, path
        assert "unknown" in lower, path
        assert "offline test" in lower, path
        for claim in (
            "state-of-the-art",
            "outperforms",
            "beats alphaevolve",
            "reproduces alphaevolve",
            "secure sandbox",
        ):
            assert claim not in lower, (path, claim)
        assert "libreevolve-experimental" not in text, path


def test_ci_trigger_contract_keeps_hosted_workflows_automatic_without_paid_dispatch():
    tests_path = Path(".github/workflows/tests.yml")
    tests_text = tests_path.read_text(encoding="utf-8")
    tests_workflow = yaml.load(tests_text, Loader=yaml.BaseLoader)
    tests_triggers = tests_workflow.get("on", tests_workflow.get(True))

    assert {"workflow_dispatch", "pull_request", "push", "schedule"} <= set(tests_triggers)
    required_paths = {
        ".github/**",
        ".gitattributes",
        ".gitignore",
        ".pre-commit-config.yaml",
        ".secrets.baseline",
        "AGENTS.md",
        "LICENSE",
        "MANIFEST.in",
        "README.md",
        "assets/**",
        "brand/**",
        "docs/**",
        "libreevolve/**",
        "pyproject.toml",
        "site/**",
        "tests/**",
    }
    for trigger in ("pull_request", "push"):
        assert required_paths <= set(tests_triggers[trigger]["paths"])
    assert tests_triggers["schedule"][0]["cron"] == "17 6 * * 1"

    installed_path = Path(".github/workflows/alpha-installed.yml")
    installed_text = installed_path.read_text(encoding="utf-8")
    installed_workflow = yaml.load(installed_text, Loader=yaml.BaseLoader)
    installed_triggers = installed_workflow.get("on", installed_workflow.get(True))
    assert {"workflow_dispatch", "pull_request", "push"} <= set(installed_triggers)
    installed_required_paths = {
        "libreevolve/**",
        "pyproject.toml",
        "MANIFEST.in",
        ".github/workflows/alpha-installed.yml",
    }
    for trigger in ("pull_request", "push"):
        assert installed_required_paths <= set(installed_triggers[trigger]["paths"])
    for text in (tests_text, installed_text):
        assert "run_live_integration" not in text
        assert "paper_manifest" not in text
