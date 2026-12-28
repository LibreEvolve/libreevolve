"""Offline checks of the recipe contract; these do not build images."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RECIPES = {
    "Containerfile.python": {
        "python_sci": {"python3": "PYTHON_VERSION", "python3-numpy": "NUMPY_VERSION", "python3-scipy": "SCIPY_VERSION", "python3-sklearn": "SKLEARN_VERSION"},
    },
    "Containerfile.systems": {
        "systems_cpp_rust": {"gcc": "GCC_VERSION", "g++": "GXX_VERSION", "make": "MAKE_VERSION", "rustc": "RUSTC_VERSION", "cargo": "CARGO_VERSION"},
        "rtl_verilog": {"iverilog": "IVERILOG_VERSION", "yosys": "YOSYS_VERSION"},
    },
}


def validate_recipe(text, stages):
    # Join continuations and ignore comments before checking instructions.
    text = re.sub(r"\\\n\s*", " ", text)
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert not re.search(r"(?i):latest\b|\b(?:COPY|ADD)\b", "\n".join(lines))
    starts = [i for i, line in enumerate(lines) if re.match(r"(?i)^FROM\s", line)]
    assert len(starts) == len(stages)
    assert "ARG BASE_IMAGE" in lines[:starts[0]]
    for index, (stage, packages) in enumerate(stages.items()):
        start = starts[index]
        end = starts[index + 1] if index + 1 < len(starts) else len(lines)
        assert lines[start] == f"FROM ${{BASE_IMAGE}} AS {stage}"
        block = lines[start + 1 : end]
        assert "ARG BASE_IMAGE" in block
        runs = " ".join(line for line in block if line.startswith("RUN "))
        assert '${BASE_IMAGE:?}' in runs
        assert "@sha256:" in runs and "{64}" in runs
        assert [line for line in block if line.startswith("USER ")] == ["USER 65534:65534"]
        for package, version in packages.items():
            assert f"ARG {version}" in block
            assert f'${{{version}:?}}' in runs
            assert f'{package}=${{{version}}}' in runs
        assert "apt-get install" in runs


@pytest.mark.parametrize("filename", RECIPES)
def test_recipe_contract(filename):
    validate_recipe((ROOT / "containers" / filename).read_text(), RECIPES[filename])


@pytest.mark.parametrize("filename", RECIPES)
def test_missing_pins_are_rejected(filename):
    text = (ROOT / "containers" / filename).read_text()
    versions = [version for packages in RECIPES[filename].values() for version in packages.values()]
    broken_recipes = [text.replace("ARG BASE_IMAGE\n", "", 1), text.replace("${BASE_IMAGE:?}", "", 1)]
    for version in versions:
        broken_recipes.extend([text.replace(f"${{{version}:?}}", ""), text.replace(f"${{{version}}}", "unversioned")])
    for broken in broken_recipes:
        with pytest.raises(AssertionError):
            validate_recipe(broken, RECIPES[filename])


@pytest.mark.parametrize("filename", RECIPES)
def test_root_execution_is_rejected(filename):
    text = (ROOT / "containers" / filename).read_text()
    for index in range(len(RECIPES[filename])):
        pieces = text.split("USER 65534:65534")
        broken = pieces[0]
        for position, part in enumerate(pieces[1:]):
            broken += ("USER 0:0" if position == index else "USER 65534:65534") + part
        with pytest.raises(AssertionError):
            validate_recipe(broken, RECIPES[filename])
