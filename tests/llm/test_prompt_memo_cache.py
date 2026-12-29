"""Offline write-through memo tests. No SDKs or providers."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from threading import Barrier
from time import sleep
from unittest.mock import Mock

import pytest

from libreevolve.llm import prompt_memo
from libreevolve.llm.base import LLMBackend
from libreevolve.llm.codex_cli import CodexCLIBackend
from libreevolve.llm.prompt_memo import MemoizingLLMBackend


class FakeBackend:
    name = "fake"
    model = "one"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def generate(self, prompt: str, **kwargs: object) -> str:
        self.calls.append((prompt, kwargs))
        return f"answer {len(self.calls)}\nπ"


@pytest.fixture
def cache(tmp_path: Path) -> Path:
    return tmp_path / "private" / "memo.jsonl"


def test_exact_hit_and_reopened_cache(cache: Path) -> None:
    inner = FakeBackend()
    memo = MemoizingLLMBackend(inner, cache)
    assert isinstance(memo, LLMBackend) and memo.name == inner.name
    kwargs = {"temperature": 0.0, "role": "mutation", "params": {"b": 1, "a": "private"}}
    prompt = "  question\n"
    assert memo.generate(prompt, **kwargs) == "answer 1\nπ"
    assert not memo.memo_hit
    assert memo.generate(prompt, **kwargs) == "answer 1\nπ"
    assert memo.memo_hit and inner.calls == [(prompt, kwargs)]

    reopened = MemoizingLLMBackend(FakeBackend(), cache)
    assert reopened.generate(
        prompt, params={"a": "private", "b": 1}, role="mutation", temperature=0.0
    ) == "answer 1\nπ"
    assert reopened.memo_hit
    raw = cache.read_text(encoding="utf-8")
    assert len(json.loads(raw)["key"]) == 64
    assert "question" not in raw and "private" not in raw


def test_key_separates_model_role_prompt_and_parameters(cache: Path) -> None:
    inner = FakeBackend()
    memo = MemoizingLLMBackend(inner, cache)
    assert memo.generate("a", temperature=0, role="r").startswith("answer 1")
    assert memo.generate("a ", temperature=0, role="r").startswith("answer 2")
    assert memo.generate("a", temperature=0, role="s").startswith("answer 3")
    assert memo.generate("a", temperature=0, role="r", seed=2).startswith("answer 4")
    inner.model = "two"
    assert memo.generate("a", temperature=0, role="r").startswith("answer 5")
    assert not memo.memo_hit


@pytest.mark.parametrize("options", [
    {}, {"temperature": 0.7}, {"params": {"temperature": 0.7}},
    {"temperature": 0, "sampling_parameters": {"temperature": 0.7}},
    {"temperature": False}, {"temperature": 0, "callback": object()},
])
def test_bypass_delegates_without_touching_cache(cache: Path, options: dict[str, object]) -> None:
    inner = FakeBackend()
    memo = MemoizingLLMBackend(inner, cache)
    assert memo.generate("q", **options) != memo.generate("q", **options)
    assert len(inner.calls) == 2 and not memo.memo_hit and not cache.parent.exists()


@pytest.mark.parametrize("attribute", ["request_parameters", "sampling_parameters"])
def test_configured_sampling_cannot_be_masked(cache: Path, attribute: str) -> None:
    inner = FakeBackend()
    setattr(inner, attribute, {"temperature": 0.7})
    memo = MemoizingLLMBackend(inner, cache)
    assert memo.generate("q", temperature=0) != memo.generate("q", temperature=0)
    setattr(inner, attribute, {"temperature": 0.0})
    assert memo.generate("q") == memo.generate("q")
    assert memo.memo_hit
    setattr(inner, attribute, {"temperature": 0.0, "top_p": 0.9})
    assert memo.generate("q").startswith("answer 4") and not memo.memo_hit


def test_codex_ignores_zero_temperature(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inner = CodexCLIBackend()
    generate = Mock(side_effect=["first", "second", "cached", "fresh"])
    monkeypatch.setattr(inner, "_generate", generate)
    ordinary = MemoizingLLMBackend(inner, cache)
    assert ordinary.generate("q", temperature=0) == "first"
    assert ordinary.generate("q", temperature=0) == "second"
    assert not ordinary.memo_hit and not cache.parent.exists()

    opted_in = MemoizingLLMBackend(inner, cache, allow_stochastic_memo=True)
    assert opted_in.generate("q", temperature=0) == "cached"
    assert opted_in.generate("q", temperature=0) == "cached" and opted_in.memo_hit
    assert ordinary.generate("q", temperature=0) == "fresh" and not ordinary.memo_hit
    assert generate.call_count == 4


def test_stochastic_reuse_requires_explicit_opt_in_even_on_read(cache: Path) -> None:
    class StochasticBackend(FakeBackend):
        temperature = 0.7

    inner = StochasticBackend()
    memo = MemoizingLLMBackend(inner, cache, allow_stochastic_memo=True)
    assert memo.generate("q") == memo.generate("q")
    assert memo.memo_hit
    ordinary = MemoizingLLMBackend(inner, cache)
    assert ordinary.generate("q").startswith("answer 2") and not ordinary.memo_hit


@pytest.mark.parametrize("tail", [b'{"partial": "private', b'\xff\n', b'{"key": 1}\n'])
def test_corrupt_tail_quarantined_once_without_losing_hit(cache: Path, tail: bytes) -> None:
    inner = FakeBackend()
    memo = MemoizingLLMBackend(inner, cache)
    expected = memo.generate("q", temperature=0)
    valid = cache.read_bytes()
    with cache.open("ab") as stream:
        stream.write(tail)
    assert memo.generate("q", temperature=0) == expected
    assert cache.read_bytes() == valid and memo.memo_hit
    assert memo.generate("q", temperature=0) == expected and len(inner.calls) == 1
    diagnostic = cache.with_name("memo.jsonl.quarantine.jsonl").read_bytes()
    assert json.loads(diagnostic) == {"line": 2, "bytes": len(tail), "sha256": sha256(tail).hexdigest()}


def test_repair_trims_using_serialized_bytes(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prompt_memo, "_MAX_BYTES", 512)
    memo = MemoizingLLMBackend(FakeBackend(), cache)
    expected = memo.generate("q", temperature=0)
    newest = cache.read_bytes()
    older = {"key": "0" * 64, "created": json.loads(newest)["created"] - 1, "response": "π" * 96}
    raw = json.dumps(older, ensure_ascii=False).encode("utf-8") + b"\n" + newest + b"{"
    assert len(raw) <= 512 < len(json.dumps(older))
    cache.write_bytes(raw)

    assert memo.generate("q", temperature=0) == expected and memo.memo_hit
    assert cache.stat().st_size <= 512
    assert cache.read_bytes() == newest
    assert json.loads(cache.with_name("memo.jsonl.quarantine.jsonl").read_bytes())["line"] == 3


def test_oversized_input_whitespace_is_removed_on_hit(
    cache: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(prompt_memo, "_MAX_BYTES", 512)
    memo = MemoizingLLMBackend(FakeBackend(), cache)
    expected = memo.generate("q", temperature=0)
    valid = cache.read_bytes()
    cache.write_bytes(b" " * 512 + valid)
    assert memo.generate("q", temperature=0) == expected and memo.memo_hit
    assert cache.read_bytes() == valid


def test_ttl_is_from_write_not_last_hit(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(prompt_memo, "time", lambda: now)
    memo = MemoizingLLMBackend(FakeBackend(), cache, ttl_seconds=10)
    first = memo.generate("a", temperature=0)
    now += 9
    assert memo.generate("a", temperature=0) == first and memo.memo_hit
    now += 1
    assert memo.generate("a", temperature=0) != first and not memo.memo_hit
    assert len(cache.read_bytes().splitlines()) == 1


def test_oldest_writes_evicted_for_count_and_bytes(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    memo = MemoizingLLMBackend(FakeBackend(), cache, max_entries=2)
    first = memo.generate("a", temperature=0)
    memo.generate("b", temperature=0)
    memo.generate("c", temperature=0)
    assert len(cache.read_bytes().splitlines()) == 2
    assert memo.generate("a", temperature=0) != first
    monkeypatch.setattr(prompt_memo, "_MAX_BYTES", 200)
    memo.generate("d", temperature=0)
    assert len(cache.read_bytes().splitlines()) == 1 and cache.stat().st_size <= 200
    monkeypatch.setattr(prompt_memo, "_MAX_BYTES", 10)
    assert memo.generate("e", temperature=0) != memo.generate("e", temperature=0)
    assert cache.read_bytes() == b""


def test_concurrent_wrappers_share_one_miss(cache: Path) -> None:
    class SlowBackend(FakeBackend):
        def generate(self, prompt: str, **kwargs: object) -> str:
            sleep(0.05)
            return super().generate(prompt, **kwargs)

    inner = SlowBackend()
    barrier = Barrier(2, timeout=5)

    def run() -> bool:
        memo = MemoizingLLMBackend(inner, cache)
        barrier.wait()
        assert memo.generate("same", temperature=0) == "answer 1\nπ"
        return memo.memo_hit

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(run), pool.submit(run)]
        assert sorted(result.result(timeout=10) for result in results) == [False, True]
    assert len(inner.calls) == 1


def test_failure_does_not_populate_cache(cache: Path) -> None:
    class Interrupted(FakeBackend):
        def generate(self, prompt: str, **kwargs: object) -> str:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        MemoizingLLMBackend(Interrupted(), cache).generate("q", temperature=0)
    assert not cache.exists()
    assert MemoizingLLMBackend(FakeBackend(), cache).generate("q", temperature=0) == "answer 1\nπ"


@pytest.mark.parametrize("option,value", [
    ("max_entries", 0), ("max_entries", True), ("ttl_seconds", -1),
    ("ttl_seconds", float("nan")), ("allow_stochastic_memo", "yes"),
])
def test_invalid_options(cache: Path, option: str, value: object) -> None:
    with pytest.raises(ValueError, match=option):
        MemoizingLLMBackend(FakeBackend(), cache, **{option: value})
