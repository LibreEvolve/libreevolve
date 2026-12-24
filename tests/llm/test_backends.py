"""Offline tests for the backend registry, request parameters and client context."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from libreevolve.llm.anthropic import AnthropicBackend
from libreevolve.llm.backend_registry import (
    BACKEND_TYPES,
    BUILTIN_BACKEND_TYPES,
    BackendRegistryError,
    CustomBackendContractError,
    CustomBackendImportError,
    CustomBackendNotAllowedError,
    CustomBackendSpecError,
    UnknownBackendTypeError,
    build_custom_backend_from_spec,
    build_registry_backends,
    builtin_backend_registry,
    validate_custom_backend_allowlist,
    validate_custom_backend_spec,
)
from libreevolve.llm.base import LLMBackend
from libreevolve.llm.client_context import validate_backend_client_context
from libreevolve.llm.codex_cli import CodexCLIBackend
from libreevolve.llm.ensemble import validate_restored_backend_specs
from libreevolve.llm.gemini import GeminiBackend
from libreevolve.llm.ollama import OllamaBackend
from libreevolve.llm.openai import OpenAIBackend
from libreevolve.llm.request_params import (
    validate_backend_request_parameters,
    validate_request_parameters_telemetry,
)
from tests.llm.provider_fakes import FAKE_PROVIDER_KEY, offline_providers  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
CUSTOM_PATH = "fake_custom_backends.echo:EchoBackend"


# -- registry ---------------------------------------------------------------


def test_builtin_types_cover_all_five_providers():
    assert set(BUILTIN_BACKEND_TYPES) == {"anthropic", "codex", "gemini", "openai", "ollama"}
    assert "custom" in BACKEND_TYPES
    registry = builtin_backend_registry()
    assert set(registry) == set(BUILTIN_BACKEND_TYPES)
    for name, entry in registry.items():
        assert entry["type"] == name
        assert entry["schema"] == "libreevolve.backend_registry.v1"
        module, _, cls = entry["constructor"].partition(":")
        assert module.startswith("libreevolve.llm.") and cls
        assert "model" in entry["constructor_fields"]
        assert set(entry["request_parameter_fields"]) <= set(entry["constructor_fields"])
        assert set(entry["client_context_fields"]) <= set(entry["constructor_fields"])
    assert registry["codex"]["optional_dependency"] is None
    for name in ("anthropic", "gemini", "openai", "ollama"):
        assert registry[name]["optional_dependency"] == "providers"


def test_registry_never_accepts_injected_objects_or_raw_secrets():
    for entry in builtin_backend_registry().values():
        fields = set(entry["constructor_fields"])
        assert not fields & {"client", "sleep", "environ", "rng", "api_key", "headers"}


def test_registry_import_loads_no_provider_module_or_sdk():
    code = (
        "import sys\n"
        "import libreevolve.llm.backend_registry as r\n"
        "r.builtin_backend_registry()\n"
        "from libreevolve.llm.ensemble import validate_restored_backend_specs as v\n"
        "v([{'type': 'openai', 'model': 'gpt-4.1'}, {'type': 'ollama', 'model': 'llama3.1'},\n"
        "   {'type': 'custom', 'import_path': 'never_imported_pkg.mod:Backend'}])\n"
        "mods = ('anthropic', 'openai', 'ollama', 'google.genai', 'libreevolve.llm.openai',\n"
        "        'libreevolve.llm.anthropic', 'libreevolve.llm.gemini', 'libreevolve.llm.ollama',\n"
        "        'never_imported_pkg')\n"
        "loaded = [m for m in mods if m in sys.modules]\n"
        "assert not loaded, loaded\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT)


def test_unknown_backend_type_is_typed_error():
    from libreevolve.llm.backend_registry import backend_spec_fields

    with pytest.raises(UnknownBackendTypeError, match="Unknown backend type"):
        backend_spec_fields("mystery")
    with pytest.raises(ValueError, match="type must be one of"):
        validate_restored_backend_specs([{"type": "mystery", "model": "m"}])


def test_build_registry_backends_constructs_each_provider(offline_providers):
    specs = [
        {"type": "anthropic", "model": "claude-fake", "temperature": 0.5, "stop": "END",
         "provider_max_retries": 0, "role": "mutation", "cost": 2.0},
        {"type": "openai", "model": "gpt-4.1", "temperature": 0.2, "seed": 7,
         "base_url": "https://llm.example.test/v1", "provider_max_retries": 0},
        {"type": "gemini", "model": "gemini-2.5-flash", "top_p": 0.9, "seed": 3,
         "api_version": "v1beta", "provider_max_retries": 0},
        {"type": "ollama", "model": "llama3.1", "temperature": 0.1, "num_ctx": 8192,
         "keep_alive": "5m", "host": "http://localhost:11434", "provider_max_retries": 0},
    ]
    roles = {"mutation": {"system": "You edit code."}}
    backends, metadata = build_registry_backends(specs, prompt_roles=roles)
    assert [type(b) for b in backends] == [
        AnthropicBackend, OpenAIBackend, GeminiBackend, OllamaBackend,
    ]
    assert all(isinstance(b, LLMBackend) for b in backends)
    assert metadata[0]["cost"] == 2.0 and metadata[0]["role"] == "mutation"
    anthropic, openai, gemini, ollama = backends
    # Request parameters reach the provider constructors, not a warning path.
    assert anthropic.request_parameters == {"temperature": 0.5, "stop_sequences": ["END"]}
    assert openai.sampling_parameters == {"temperature": 0.2, "seed": 7}
    assert gemini.request_parameters == {"top_p": 0.9, "seed": 3}
    assert ollama.request_parameters == {"temperature": 0.1}
    assert openai.client_context == {"base_url": "https://llm.example.test/v1"}
    assert gemini.api_version == "v1beta"
    assert ollama.host == "http://localhost:11434"
    assert ollama.ollama_options["num_ctx"] == 8192
    # Configured prompt roles reach backends that accept them.
    assert anthropic.prompt_role_policy_for_role("mutation")["matched_role"] == "mutation"
    assert offline_providers.constructed["anthropic"][0]["max_retries"] == 0
    assert offline_providers.constructed["ollama"][0]["host"] == "http://localhost:11434"
    assert FAKE_PROVIDER_KEY not in repr(backends)


def test_prompt_roles_are_not_forced_on_codex(tmp_path, monkeypatch):
    # CodexCLIBackend has no prompt_roles argument; the registry must not pass it.
    def fake_init(self, model, max_tokens=4096, *, reasoning_effort=None):
        self.kw = {"model": model, "reasoning_effort": reasoning_effort}

    monkeypatch.setattr(CodexCLIBackend, "__init__", fake_init)
    backends, _ = build_registry_backends(
        [{"type": "codex", "model": "gpt-5.6-luna", "reasoning_effort": "high"}],
        prompt_roles={"mutation": {"system": "x"}},
    )
    assert backends[0].kw == {"model": "gpt-5.6-luna", "reasoning_effort": "high"}


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        ({"type": "anthropic", "model": "c", "seed": 1}, "not supported by Anthropic"),
        ({"type": "anthropic", "model": "c", "temperature": 1.5}, "between 0 and 1"),
        ({"type": "gemini", "model": "g", "stop": ["a"] * 6}, "at most 5"),
        ({"type": "openai", "model": "gpt-4.1", "top_p": 0}, "top_p"),
        ({"type": "openai", "model": "gpt-5", "reasoning_effort": "high", "seed": 1},
         "not supported with api_mode=responses"),
        ({"type": "openai", "model": "gpt-5", "reasoning_effort": "turbo"}, "reasoning_effort"),
        ({"type": "openai", "model": "gpt-4.1", "api_mode": "chat_completions",
          "reasoning_effort": "low"}, "cannot be used with reasoning_effort"),
        ({"type": "openai", "model": "gpt-4.1", "api_key_env": "lower"}, "environment variable"),  # pragma: allowlist secret
        ({"type": "openai", "model": "gpt-4.1", "base_url": "https://u:p@h/v1"}, "manifest-safe endpoint"),
        ({"type": "ollama", "model": "l", "num_ctx": 0}, "positive integer"),
        ({"type": "ollama", "model": "l", "keep_alive": "soon"}, "duration"),
        ({"type": "ollama", "model": "l", "headers": {"A": "b"}}, "unsupported fields"),
        ({"type": "gemini", "model": "g", "api_key": "k"}, "unsupported fields"),
        ({"type": "anthropic", "model": "c", "retry_base_delay_sec": 2,
          "retry_max_delay_sec": 1}, "retry_max_delay_sec"),
        ({"type": "codex", "model": "gpt-5.6-luna", "temperature": 0.1}, "not supported by Codex"),
        ({"type": "ollama", "model": "l", "base_url": "http://h"}, "unsupported fields"),
    ],
)
def test_provider_specs_are_validated_at_parse_time(spec, match):
    with pytest.raises(ValueError, match=match):
        validate_restored_backend_specs([spec])


# -- request parameters -------------------------------------------------------


def test_request_parameters_default_to_codex_and_keep_its_error():
    with pytest.raises(ValueError, match=r"\['seed', 'temperature'\] are not supported by Codex"):
        validate_backend_request_parameters({"temperature": 0.1, "seed": 1}, field_prefix="b")
    assert validate_backend_request_parameters({"type": "codex"}) == {}


@pytest.mark.parametrize(
    ("backend_type", "accepted"),
    [
        ("anthropic", {"temperature", "top_p", "stop"}),
        ("gemini", {"temperature", "top_p", "stop", "seed"}),
        ("openai", {"temperature", "top_p", "stop", "seed"}),
        ("ollama", {"temperature", "top_p", "stop", "seed"}),
    ],
)
def test_request_parameters_are_forwarded_per_provider(backend_type, accepted):
    values = {"temperature": 0.5, "top_p": 0.9, "stop": "END", "seed": 11}
    spec = {"type": backend_type, **{k: v for k, v in values.items() if k in accepted}}
    params = validate_backend_request_parameters(spec)
    expected = {k: v for k, v in values.items() if k in accepted}
    expected["stop"] = ["END"]
    assert params == expected


def test_custom_backends_take_parameters_in_kwargs_only():
    with pytest.raises(ValueError, match="pass custom backend arguments in kwargs"):
        validate_backend_request_parameters({"type": "custom", "temperature": 0.1})


@pytest.mark.parametrize(
    "value",
    [
        {"temperature": float("nan")},
        {"temperature": True},
        {"seed": 2**64},
        {"stop": []},
        {"stop": ["x" * 201]},
        {"unknown": 1},
    ],
)
def test_request_parameter_telemetry_rejects_unsafe_values(value):
    with pytest.raises(ValueError):
        validate_request_parameters_telemetry(value, "request_parameters")


def test_request_parameter_telemetry_accepts_provider_field_names():
    assert validate_request_parameters_telemetry(
        {"temperature": 1.5, "stop_sequences": ["\n\n"], "seed": 3}, "p"
    ) == {"temperature": 1.5, "stop_sequences": ["\n\n"], "seed": 3}


# -- client context --------------------------------------------------------


def test_client_context_is_provider_aware():
    assert validate_backend_client_context(
        {"type": "openai", "base_url": "https://llm.example.test/v1", "project": "proj_1"}
    ) == {"base_url": "https://llm.example.test/v1", "project": "proj_1"}
    assert validate_backend_client_context(
        {"type": "ollama", "host": "http://localhost:11434"}
    ) == {"host": "http://localhost:11434"}
    assert validate_backend_client_context({"type": "gemini", "api_version": "v1"}) == {
        "api_version": "v1"
    }
    for spec in (
        {"base_url": "https://h"},  # untyped means Codex
        {"type": "anthropic", "host": "http://h"},
        {"type": "custom", "base_url": "https://h"},
    ):
        with pytest.raises(ValueError, match="unsupported client context"):
            validate_backend_client_context(spec)


# -- custom backends -------------------------------------------------------


class EchoBackend:
    def __init__(self, model: str = "echo-1", prefix: str = "", prompt_roles=None):
        self.model = model
        self.prefix = prefix
        self.prompt_roles = prompt_roles

    @property
    def name(self) -> str:
        return f"echo/{self.model}"

    def generate(self, prompt: str, **kwargs) -> str:
        return self.prefix + prompt


class NoGenerate:
    name = "broken"


class UnsafeName(EchoBackend):
    @property
    def name(self) -> str:
        return "bad name with spaces"


@pytest.fixture
def custom_module(monkeypatch):
    package = ModuleType("fake_custom_backends")
    package.__path__ = []
    module = ModuleType("fake_custom_backends.echo")
    module.EchoBackend = EchoBackend
    module.NoGenerate = NoGenerate
    module.UnsafeName = UnsafeName
    module.not_a_class = lambda: None
    monkeypatch.setitem(sys.modules, "fake_custom_backends", package)
    monkeypatch.setitem(sys.modules, "fake_custom_backends.echo", module)
    return module


def _custom(path=CUSTOM_PATH, **kwargs):
    return {"type": "custom", "import_path": path, "kwargs": kwargs}


@pytest.mark.parametrize(
    "path",
    [
        "", "os", "os:", ":system", "os.system", "pkg.mod:Cls()", "pkg..mod:Cls",
        "pkg.mod:_Private", "pkg._private:Cls", "pkg.__init__:Cls", "pkg.mod:Cls.attr",
        "pkg/mod:Cls", "pkg.class:Cls", " pkg.mod:Cls", "a" * 300 + ":C", 42, None,
    ],
)
def test_custom_import_paths_are_checked_syntactically(path):
    with pytest.raises(CustomBackendSpecError):
        validate_custom_backend_spec(_custom(path))


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"client": 1}, "reserved"),
        ({"model": "m"}, "reserved"),
        ({"api_key": "x"}, "credential"),
        ({"auth_token": "x"}, "credential"),
        ({"_private": 1}, "public Python identifiers"),
        ({"class": 1}, "public Python identifiers"),
        ({"x": object()}, "JSON-safe"),
        ({"x": float("inf")}, "finite"),
        ({"x": "sk-" + "a" * 40}, "secret-looking"),
        ({"x": [[[[["deep"]]]]]}, "deeper"),
        ({"x": "y" * 5000}, "at most"),
    ],
)
def test_custom_kwargs_are_validated_safely(kwargs, match):
    with pytest.raises(CustomBackendSpecError, match=match):
        validate_custom_backend_spec({"type": "custom", "import_path": CUSTOM_PATH, "kwargs": kwargs})


def test_custom_spec_parsing_never_imports(monkeypatch):
    imported = []
    monkeypatch.setattr("importlib.import_module", lambda name, *a: imported.append(name))
    spec = _custom("would_run_code_on_import.mod:Backend", api_key_env="MY_KEY", retries=2)
    assert validate_custom_backend_spec(spec) == {
        "import_path": "would_run_code_on_import.mod:Backend",
        "kwargs": {"api_key_env": "MY_KEY", "retries": 2},  # pragma: allowlist secret
    }
    validate_restored_backend_specs([spec])
    assert imported == []


def test_custom_backend_requires_explicit_allowlist(custom_module, monkeypatch):
    imported = []
    monkeypatch.setattr("importlib.import_module", lambda name, *a: imported.append(name))
    for allowlist in (None, [], ["fake_custom_backends.echo:Other"]):
        with pytest.raises(CustomBackendNotAllowedError, match="allowlist"):
            build_custom_backend_from_spec(_custom(), allowed_import_paths=allowlist)
    with pytest.raises(CustomBackendNotAllowedError):
        build_registry_backends([_custom()])
    assert imported == []


def test_allowlisted_custom_backend_builds_through_registry(custom_module):
    roles = {"mutation": {"system": "edit"}}
    backends, metadata = build_registry_backends(
        [{**_custom(prefix=">> "), "model": "echo-2", "role": "mutation", "cost": 0.5}],
        prompt_roles=roles,
        custom_backend_allowlist=[CUSTOM_PATH],
    )
    backend = backends[0]
    assert isinstance(backend, EchoBackend)
    assert backend.name == "echo/echo-2"
    assert backend.generate("hi") == ">> hi"
    assert backend.prompt_roles == roles
    assert metadata == [{"cost": 0.5, "latency": 1.0, "depth": 1.0, "role": "mutation"}]


@pytest.mark.parametrize(
    ("path", "kwargs", "error"),
    [
        ("fake_custom_backends.echo:Missing", {}, CustomBackendImportError),
        ("fake_custom_backends.nope:EchoBackend", {}, CustomBackendImportError),
        ("fake_custom_backends.echo:not_a_class", {}, CustomBackendContractError),
        ("fake_custom_backends.echo:NoGenerate", {}, CustomBackendContractError),
        ("fake_custom_backends.echo:UnsafeName", {}, CustomBackendContractError),
        (CUSTOM_PATH, {"unexpected": 1}, CustomBackendSpecError),
    ],
)
def test_custom_backend_build_errors_are_typed(custom_module, path, kwargs, error):
    with pytest.raises(error) as info:
        build_custom_backend_from_spec(_custom(path, **kwargs), allowed_import_paths=[path])
    assert isinstance(info.value, BackendRegistryError)


def test_custom_import_error_is_an_import_error(custom_module):
    path = "fake_custom_backends.nope:EchoBackend"
    with pytest.raises(ImportError):
        build_custom_backend_from_spec(_custom(path), allowed_import_paths=[path])


def test_allowlist_entries_are_validated():
    assert validate_custom_backend_allowlist([CUSTOM_PATH]) == frozenset({CUSTOM_PATH})
    with pytest.raises(CustomBackendSpecError):
        validate_custom_backend_allowlist(CUSTOM_PATH)
    with pytest.raises(CustomBackendSpecError):
        validate_custom_backend_allowlist(["pkg.*"])
