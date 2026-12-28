"""File-backed prompt alternatives must stay in the public partition."""

from __future__ import annotations

import hashlib
import random
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest

from libreevolve.cli import _build_config
from libreevolve.core.config import ConfigError
from libreevolve.core.prompt import render_prompt_format_options, validate_prompt_format_options
from libreevolve.core.prompt_variants import PromptVariantError, load_prompt_alternative_file


_HELD_OUT_TEXT = "private held-out evidence that must not be displayed"


@pytest.fixture
def partition(tmp_path, monkeypatch):
    secret = tmp_path / "held_out" / "nested" / "choice.txt"
    secret.parent.mkdir(parents=True)
    secret.write_bytes(_HELD_OUT_TEXT.encode())
    public = tmp_path / "held_outside" / "choice.txt"
    public.parent.mkdir()
    original = Path.read_bytes
    reads = []

    def track_read(path):
        reads.append(path)
        if path == secret:
            raise AssertionError("held-out alternative was read")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", track_read)
    return secret, public, reads


def test_direct_loading_rejects_nested_held_out_before_read_or_hash(tmp_path, partition):
    secret, _, reads = partition
    digest = hashlib.sha256(_HELD_OUT_TEXT.encode()).hexdigest()
    with pytest.raises(PromptVariantError, match="held-out") as caught:
        load_prompt_alternative_file(
            tmp_path, "held_out/nested/choice.txt", expected_sha256=digest
        )
    assert secret not in reads
    assert _HELD_OUT_TEXT not in "".join(traceback.format_exception(caught.value))
    assert digest not in str(caught.value)


def test_config_rejects_unselected_zero_weight_held_out_without_read(tmp_path, partition):
    secret, _, reads = partition
    digest = hashlib.sha256(_HELD_OUT_TEXT.encode()).hexdigest()
    (tmp_path / "config.yaml").write_text(
        "prompt_format_options:\n"
        "  tone:\n"
        "    - {text: Public choice., weight: 1}\n"
        f"    - {{path: held_out/nested/choice.txt, sha256: {digest}, weight: 0}}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="held-out") as caught:
        _build_config(SimpleNamespace(problem_dir=tmp_path, name="test"))
    assert secret not in reads
    assert _HELD_OUT_TEXT not in "".join(traceback.format_exception(caught.value))
    assert digest not in str(caught.value)


@pytest.mark.parametrize("content", [b"Public choice.\n", b"Public choice.\r\n"], ids=["lf", "crlf"])
def test_public_sibling_digest_inline_options_and_draw_order(tmp_path, partition, content):
    _, public, reads = partition
    public.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    (tmp_path / "config.yaml").write_text(
        "prompt_format_options:\n"
        "  tone:\n"
        f"    - {{path: held_outside/choice.txt, sha256: {digest}, weight: 1}}\n"
        "    - {text: Inline choice., weight: 1}\n"
        "  style:\n"
        "    - First.\n"
        "    - Second.\n",
        encoding="utf-8",
    )
    config = _build_config(SimpleNamespace(problem_dir=tmp_path, name="test"))
    assert public in reads
    assert config.prompt_format_options["tone"][0]["source_sha256"] == digest
    assert config.prompt_format_options["tone"][0]["source_path"] == "held_outside/choice.txt"
    assert config.prompt_format_options["tone"][1]["text"] == "Inline choice."
    options = validate_prompt_format_options(config.prompt_format_options)
    rng = random.Random(7)
    _, metadata = render_prompt_format_options("[[prompt:style]] [[prompt:tone]]", options, rng)
    assert [s["name"] for s in metadata["selections"]] == ["style", "tone"]
    reference = random.Random(7)
    reference.random()
    reference.random()
    assert rng.getstate() == reference.getstate()
