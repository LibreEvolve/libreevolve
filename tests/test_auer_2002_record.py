"""Check the source record without importing or executing project code."""

import ast
from pathlib import Path
import re
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
RECORD = ROOT / "docs/research/auer-2002/README.md"
LINK = re.compile(r"\[([^]]+)\]\(([^)]+)\)")
DOI = "10.1023/A:1013689704352"


def check_references(text, base):
    """Resolve local links and backtick-labelled Python symbols by AST."""
    for label, target in LINK.findall(text):
        url = urlsplit(target)
        if url.scheme or url.netloc:
            continue
        path = (base / url.path).resolve()
        assert path.is_file(), f"missing local link: {target}"
        if label.startswith("`") and label.endswith("`"):
            assert path.suffix == ".py", f"symbol link is not Python: {target}"
            parts = label[1:-1].split(".")
            nodes = ast.parse(path.read_text(encoding="utf-8")).body
            for part in parts:
                node = next((n for n in nodes if isinstance(
                    n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
                ) and n.name == part), None)
                assert node is not None, f"missing Python definition: {label} in {target}"
                nodes = node.body


def test_record_doi_and_references():
    text = RECORD.read_text(encoding="utf-8")
    assert DOI in text
    assert f"https://doi.org/{DOI}" in text
    labels = {label for label, _ in LINK.findall(text)}
    assert {
        "`LLMEnsemble._select_backend`",
        "`LLMEnsemble.generate`",
        "`LLMEnsemble.record_reward`",
        "`_backend_reward`",
        "`_record_mutation_backend_reward`",
    } <= labels
    check_references(text, RECORD.parent)


def test_broken_local_and_python_references_are_rejected(tmp_path):
    with pytest.raises(AssertionError, match="missing local link"):
        check_references("[missing](missing.py)", tmp_path)
    (tmp_path / "sample.py").write_text("class Example:\n    def present(self): pass\n")
    with pytest.raises(AssertionError, match="missing Python definition"):
        check_references("[`Example.absent`](sample.py)", tmp_path)
