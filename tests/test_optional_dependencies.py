"""Offline checks for optional provider extras and the .env.example template."""

import re
import subprocess
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_EXTRAS = {
    "providers": {
        "anthropic": "0.25",
        "openai": "1.23",
        "ollama": "0.1",
        "google-genai": "2.11",
    },
    "dotenv": {"python-dotenv": "1.0"},
    "pdf": {"pypdf": "6.6"},
}


def _project() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def test_dev_extra_includes_backend_for_offline_sdist_build():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev = config["project"]["optional-dependencies"]["dev"]
    assert set(config["build-system"]["requires"]) <= set(dev)
    # The provenance fixture builds both formats without isolation.
    assert "wheel" in {Requirement(r).name for r in dev}
    for requirements in (config["build-system"]["requires"], dev):
        setuptools = next(Requirement(r) for r in requirements if Requirement(r).name == "setuptools")
        assert setuptools.specifier.contains("77.0.3")
        assert not setuptools.specifier.contains("75.0.0")
        assert not setuptools.specifier.contains("77.0.2")


def test_extras_declare_bounded_provider_requirements():
    extras = _project()["optional-dependencies"]
    for extra, expected in EXPECTED_EXTRAS.items():
        requirements = {Requirement(r).name: Requirement(r) for r in extras[extra]}
        assert set(requirements) == set(expected), extra
        for name, floor in expected.items():
            specifier = requirements[name].specifier
            assert f">={floor}" in {str(s) for s in specifier}, name
            assert any(s.operator == "<" for s in specifier), f"{name} needs an upper bound"
            assert specifier.contains(floor), name
    assert Requirement(extras["all"][0]).extras == set(EXPECTED_EXTRAS)


def test_build_and_dev_require_setuptools_with_spdx_license_support():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    # The offline distribution test builds with the dev environment's backend.
    for requirements in (
        config["build-system"]["requires"],
        config["project"]["optional-dependencies"]["dev"],
    ):
        specs = {req.name: req.specifier for req in map(Requirement, requirements)}
        assert ">=77.0.3" in {str(spec) for spec in specs["setuptools"]}


def test_core_dependencies_keep_existing_pins_and_urls():
    project = _project()
    core = {Requirement(r).name: str(Requirement(r).specifier) for r in project["dependencies"]}
    assert core["packaging"] == ">=24.0"
    for name in ("numpy", "scikit-learn", "pyyaml", "click"):
        assert name in core
    for url in project["urls"].values():
        assert url.startswith("https://github.com/LibreEvolve/libreevolve")


def test_import_does_not_load_optional_sdks():
    modules = ("anthropic", "openai", "ollama", "google.genai", "dotenv", "pypdf")
    code = (
        "import sys, libreevolve, libreevolve.cli\n"
        f"loaded = [m for m in {modules!r} if m in sys.modules]\n"
        "assert not loaded, loaded\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT)


def test_env_example_contains_placeholders_only():
    lines = [
        line.strip()
        for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    values = dict(line.split("=", 1) for line in lines)
    assert {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OLLAMA_HOST"} <= set(values)
    for key, value in values.items():
        if key.endswith("_API_KEY"):
            assert re.fullmatch(r"your-[a-z]+-key-here", value), key
    assert values["OLLAMA_HOST"] == "http://localhost:11434"
