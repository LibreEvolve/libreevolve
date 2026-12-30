"""Configuration contracts for the bounded engineering preview."""

import copy
import dataclasses
import json

import pytest

from libreevolve.alpha import alpha_config
from libreevolve.core.config import Config, ConfigError


def test_defaults_match_bounded_reference_lane():
    config = Config()
    assert config.max_generations == 3
    assert config.max_evaluations == 4
    assert config.max_runtime_seconds == 900
    assert config.max_llm_calls == config.max_llm_provider_attempts == 3
    assert config.mutation_mode == "full"
    assert config.llm_max_retries == 0
    assert config.llm_max_call_attempts == 1
    assert config.llm_fallback is False
    assert config.parsimony_tiebreaker is False
    assert config.backends == [{"type": "codex", "model": "gpt-5.6-luna",
                                "reasoning_effort": "high"}]


@pytest.mark.parametrize("value", [None, 0, 1, "true"])
def test_parsimony_tiebreaker_requires_boolean(value):
    with pytest.raises(ConfigError, match="parsimony_tiebreaker must be boolean"):
        Config(parsimony_tiebreaker=value)


@pytest.mark.parametrize("field", [
    "max_evaluations", "max_runtime_seconds", "max_llm_calls",
    "max_llm_provider_attempts",
])
def test_run_limits_cannot_be_unset(field):
    with pytest.raises(ConfigError, match="explicit"):
        Config(**{field: None})


@pytest.mark.parametrize("kwargs", [
    {"max_generations": -1}, {"max_generations": True},
    {"max_evaluations": -1}, {"max_runtime_seconds": float("inf")},
    {"max_runtime_seconds": 0}, {"eval_timeout_sec": float("nan")},
    {"max_llm_calls": -1}, {"max_llm_provider_attempts": True},
    {"llm_max_response_chars": 0}, {"max_candidate_workspace_files": 0},
    {"problem_name": "../escape"}, {"problem_name": "bad/name"},
    {"run_id": "bad\nname"}, {"mutation_mode": "bogus"},
])
def test_invalid_bounds_and_identifiers_are_rejected(kwargs):
    with pytest.raises(ConfigError):
        Config(**kwargs)


@pytest.mark.parametrize("kwargs", [
    {"max_llm_tokens": 10}, {"max_llm_cost_microusd": 10},
    {"llm_role_token_limits": {"mutation": 10}},
    {"llm_role_cost_microusd_limits": {"mutation": 10}},
])
def test_subscription_token_and_dollar_caps_are_not_claimed(kwargs):
    with pytest.raises(ConfigError, match="token or dollar caps"):
        Config(**kwargs)


@pytest.mark.parametrize("spec", [
    {"type": "custom", "model": "local", "reasoning_effort": "high"},
    {"type": "codex", "model": "different-model", "reasoning_effort": "high"},
    {"type": "codex", "model": "gpt-5.6-luna", "reasoning_effort": "max"},
    {"type": "codex", "model": "gpt-5.6-luna"},
])
def test_codex_lane_and_unknown_fields_are_still_rejected(spec):
    with pytest.raises(ConfigError):
        Config(backends=[spec])


def test_codex_ensemble_is_accepted_but_subscription_price_is_rejected():
    backend = Config().backends[0]
    config = Config(backends=[dict(backend), dict(backend)])
    assert len(config.backends) == 2
    with pytest.raises(ConfigError, match="charges are unknown"):
        Config(backends=[{**backend, "cost_usd_per_million_tokens": 1}])
    with pytest.raises(ConfigError, match="charges are unknown"):
        Config(backends=[
            {"type": "ollama", "model": "llama3.1", "host": OLLAMA_HOST},
            {**backend, "cost_usd_per_million_tokens": 1},
        ])


# -- multi-provider backends (#593) -------------------------------------------

OLLAMA_HOST = "http://localhost:11434"
PROVIDER_SPECS = {
    "codex": {"type": "codex", "model": "gpt-5.6-luna", "reasoning_effort": "high"},
    "openai": {"type": "openai", "model": "gpt-4.1", "temperature": 0.2, "seed": 7,
               "base_url": "https://llm.example.test/v1", "api_key_env": "OPENAI_API_KEY",  # pragma: allowlist secret
               "provider_max_retries": 0, "cost_usd_per_million_tokens": 2.5},
    "anthropic": {"type": "anthropic", "model": "claude-fake", "temperature": 0.5,
                  "stop": "END", "retry_base_delay_sec": 0.5, "retry_max_delay_sec": 2},
    "gemini": {"type": "gemini", "model": "gemini-2.5-flash", "top_p": 0.9,
               "api_version": "v1beta", "provider_max_retries": 1},
    "ollama": {"type": "ollama", "model": "llama3.1", "host": OLLAMA_HOST,
               "num_ctx": 8192, "keep_alive": "5m", "temperature": 0.1},
}


def test_registry_types_are_the_configurable_types():
    from libreevolve.llm.backend_registry import builtin_backend_registry

    assert set(PROVIDER_SPECS) == set(builtin_backend_registry())
    with pytest.raises(ConfigError) as excinfo:
        Config(backends=[{"type": "mystery", "model": "m"}])
    message = str(excinfo.value)
    assert "backends[0].type must be one of" in message
    for name in (*PROVIDER_SPECS, "custom"):
        assert repr(name) in message


@pytest.mark.parametrize("provider", sorted(PROVIDER_SPECS))
def test_each_registered_provider_is_configurable_alone(provider):
    spec = copy.deepcopy(PROVIDER_SPECS[provider])
    config = Config(backends=[spec])
    assert config.backends == [PROVIDER_SPECS[provider]]


def test_multi_provider_ensemble_with_roles_is_accepted_unchanged():
    specs = [
        {**PROVIDER_SPECS["ollama"], "role": "mutation", "cost": 0.1},
        {**PROVIDER_SPECS["openai"], "role": "mutation", "latency": 2.0},
        {**PROVIDER_SPECS["anthropic"], "role": "critique", "depth": 3.0},
        PROVIDER_SPECS["gemini"],
        PROVIDER_SPECS["codex"],
        {"type": "custom", "import_path": "my_pkg.backends:Echo", "kwargs": {"prefix": ">"}},
    ]
    original = copy.deepcopy(specs)
    config = Config(
        backends=specs,
        llm_role_backend_indices={"mutation": [0, 1], "critique": [2]},
    )
    # Validation never rewrites the config: keep_alive stays "5m", stop
    # stays a string, and nothing is normalized into the recorded backends.
    assert config.backends == original
    assert json.dumps(config.backends, sort_keys=True) == json.dumps(original, sort_keys=True)
    assert config.llm_role_backend_indices == {"critique": [2], "mutation": [0, 1]}
    with pytest.raises(ConfigError, match="between 0 and 5"):
        Config(backends=specs, llm_role_backend_indices={"mutation": [6]})


def test_default_codex_config_stays_byte_identical():
    config = Config()
    assert json.dumps(config.backends) == (
        '[{"type": "codex", "model": "gpt-5.6-luna", "reasoning_effort": "high"}]'
    )
    reference = Config(**alpha_config("gpt-5.6-luna"))
    before = json.dumps(dataclasses.asdict(reference), sort_keys=True, default=str)
    reference.validate()
    assert json.dumps(dataclasses.asdict(reference), sort_keys=True, default=str) == before


@pytest.mark.parametrize(("backends", "match"), [
    ([], "non-empty list"),
    ("codex", "non-empty list"),
    ([None], r"backends\[0\] must be a mapping"),
    ([{1: "codex"}], "keys must be strings"),
    ([{"type": "openai"}], "model"),
    # Raw keys, header values and injected objects never come from config.
    ([{"type": "gemini", "model": "gemini-2.5-flash", "api_key": "k"}], "unsupported fields"),  # pragma: allowlist secret
    ([{"type": "ollama", "model": "l", "host": OLLAMA_HOST, "headers": {"A": "b"}}],
     "unsupported fields"),
    ([{"type": "openai", "model": "gpt-4.1", "client": "obj"}], "unsupported fields"),
    ([{"type": "anthropic", "model": "c", "environ": {}}], "unsupported fields"),
    ([{"type": "openai", "model": "gpt-4.1", "api_key": "sk-x"}], "unsupported fields"),  # pragma: allowlist secret
    ([{"type": "openai", "model": "gpt-4.1", "api_key_env": "sk-lower"}],  # pragma: allowlist secret
     "environment variable"),
    ([{"type": "custom", "import_path": "pkg.mod:Cls", "kwargs": {"api_key": "x"}}],  # pragma: allowlist secret
     "looks like a credential"),
    ([{"type": "custom", "import_path": "pkg.mod:Cls", "kwargs": {"client": 1}}],
     "reserved"),
    ([{"type": "custom", "import_path": "not a path"}], "package.module:Class"),
    ([{"type": "custom"}], "import_path is required"),
    # Provider request-parameter and field bounds come from the registry.
    ([{"type": "anthropic", "model": "c", "seed": 1}], "not supported by Anthropic"),
    ([{"type": "anthropic", "model": "c", "temperature": 1.5}], "between 0 and 1"),
    ([{"type": "gemini", "model": "g", "stop": ["a"] * 6}], "at most 5"),
    ([{"type": "openai", "model": "gpt-5", "reasoning_effort": "high", "seed": 1}],
     "not supported with api_mode=responses"),
    ([{"type": "openai", "model": "gpt-4.1", "base_url": "https://u:p@h/v1"}],
     "manifest-safe endpoint"),
    ([{"type": "ollama", "model": "l", "host": OLLAMA_HOST, "num_ctx": 0}], "positive integer"),
    ([{"type": "ollama", "model": "l", "host": OLLAMA_HOST, "base_url": "http://h"}],
     "unsupported fields"),
    ([{"type": "anthropic", "model": "c", "retry_base_delay_sec": 2,
       "retry_max_delay_sec": 1}], "retry_max_delay_sec"),
    # Malformed metadata and non-finite or negative costs fail closed.
    ([{**PROVIDER_SPECS["openai"], "cost_usd_per_million_tokens": -1}], "cost_usd_per_million_tokens"),
    ([{**PROVIDER_SPECS["openai"], "cost_usd_per_million_tokens": float("nan")}],
     "cost_usd_per_million_tokens"),
    ([{**PROVIDER_SPECS["gemini"], "cost": float("inf")}], "cost"),
    ([{**PROVIDER_SPECS["gemini"], "latency": 0}], "latency"),
    ([{**PROVIDER_SPECS["anthropic"], "role": "bad role!"}], "role"),
    ([{**PROVIDER_SPECS["anthropic"], "max_tokens": 0}], "max_tokens"),
    ([PROVIDER_SPECS["ollama"], {"type": "openai", "model": "gpt-4.1", "top_p": 0}], "top_p"),
    ([PROVIDER_SPECS["ollama"], {"type": "openai", "model": "gpt-4.1", "max_tokens": 0}],
     r"backends\[1\]\.max_tokens"),
])
def test_malformed_or_unsafe_backends_fail_closed(backends, match):
    with pytest.raises(ConfigError, match=match):
        Config(backends=copy.deepcopy(backends))


@pytest.mark.parametrize("host", [
    None,
    "localhost:11434",
    "http://10.0.0.5:11434",
    "http://ollama.example.test:11434",
    "http://0.0.0.0:11434",
    "https://169.254.169.254",
    12,
])
def test_ollama_host_must_be_explicit_and_loopback(host):
    spec = {"type": "ollama", "model": "llama3.1"}
    if host is not None:
        spec["host"] = host
    with pytest.raises(ConfigError, match="explicit loopback Ollama URL"):
        Config(backends=[spec])


@pytest.mark.parametrize("host", [
    "http://localhost:11434", "http://LOCALHOST:11500", "http://127.0.0.1:11434",
    "http://127.0.0.2", "http://[::1]:11434", "https://localhost",
])
def test_loopback_ollama_hosts_are_accepted(host):
    config = Config(backends=[{"type": "ollama", "model": "llama3.1", "host": host}])
    assert config.backends[0]["host"] == host


def test_ollama_host_rejects_credentials_even_on_loopback():
    with pytest.raises(ConfigError, match="credentials|manifest-safe"):
        Config(backends=[{"type": "ollama", "model": "l", "host": "http://u:p@localhost:11434"}])


def test_ollama_host_validation_never_touches_the_network(monkeypatch):
    import socket

    def refuse(*_args, **_kwargs):
        raise AssertionError("config validation must not open sockets or resolve names")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "gethostbyname", refuse)
    Config(backends=[PROVIDER_SPECS["ollama"]])
    with pytest.raises(ConfigError, match="loopback"):
        Config(backends=[{**PROVIDER_SPECS["ollama"], "host": "http://ollama.example.test"}])


def test_custom_allowlist_cannot_come_from_config():
    with pytest.raises(TypeError, match="unexpected keyword"):
        Config(llm_custom_backend_allowlist=["my_pkg.backends:Echo"])
    assert "llm_custom_backend_allowlist" not in {
        item.name for item in dataclasses.fields(Config)
    }


def test_mutated_provider_backend_is_caught_on_revalidation():
    config = Config(backends=[copy.deepcopy(PROVIDER_SPECS["gemini"])])
    config.backends[0]["api_key"] = "late-key"  # pragma: allowlist secret
    with pytest.raises(ConfigError, match="unsupported fields"):
        config.validate()


@pytest.mark.parametrize("field", [
    "plugins", "meta_prompt_evolution", "critique_enabled", "llm_feedback",
])
def test_experimental_configuration_is_absent(field):
    assert field not in {item.name for item in dataclasses.fields(Config)}
    with pytest.raises(TypeError, match="unexpected keyword"):
        Config(**{field: None})


def test_reference_configuration_validation_is_idempotent():
    config = Config(**alpha_config("gpt-5.6-luna"))
    first = dataclasses.asdict(config)
    config.validate()
    assert dataclasses.asdict(config) == first


def test_default_mutable_values_are_run_local():
    first, second = Config(), Config()
    first.backends[0]["model"] = "changed"
    first.validator_env_allowlist.append("EXAMPLE")
    assert second.backends[0]["model"] == "gpt-5.6-luna"
    assert second.validator_env_allowlist == []


def test_revalidation_catches_mutated_backend_before_run():
    config = Config()
    config.backends[0]["model"] = "different-model"
    with pytest.raises(ConfigError):
        config.validate()


RESERVED_DEVICE_COMPONENTS = [
    "CONIN$", "CONOUT$", "COM0", "LPT0", "CON .py", "CON .log", "nul.txt",
    "conin$", "Conout$.txt", "com0.log", "lpt0", "Nul",
]
RESERVED_DEVICE_LOOKALIKES = ["console", "com10.py", "conin.py", "lpt10.log"]


@pytest.mark.parametrize("component", RESERVED_DEVICE_COMPONENTS)
def test_log_dir_rejects_windows_device_components(component):
    with pytest.raises(ConfigError, match="path-safe log directory"):
        Config(log_dir=f"runs/{component}/logs")


@pytest.mark.parametrize("component", RESERVED_DEVICE_COMPONENTS)
def test_run_name_component_rejects_windows_device_names(component):
    with pytest.raises(ConfigError, match="safe run-name component"):
        Config(problem_name=component)


@pytest.mark.parametrize("component", RESERVED_DEVICE_LOOKALIKES)
def test_config_paths_allow_windows_device_lookalikes(component):
    assert Config(log_dir=f"runs/{component}").log_dir == f"runs/{component}"
    assert Config(problem_name=component).problem_name == component


# --- issue #245: ported experimental configuration ---------------------------


def test_async_pipeline_declarations_are_bounded():
    config = Config(
        async_llm_sampling=True,
        async_candidate_evaluation=True,
        async_generation_window=4,
        async_evaluator_workers=3,
    )
    settings = config.async_pipeline_settings()
    assert settings["schema"] == "libreevolve.async_pipeline_settings.v1"
    assert settings["async_generation_window"] == 4
    assert settings["async_evaluator_workers"] == 3
    assert Config().async_pipeline_settings()["async_llm_sampling"] is False
    for bad in (
        {"async_llm_sampling": 1},
        {"async_candidate_evaluation": "yes"},
        {"async_generation_window": 0},
        {"async_generation_window": 65, "async_llm_sampling": True},
        {"async_evaluator_workers": 65},
        {"async_llm_queue_capacity": True},
        {"async_evaluation_queue_capacity": 4097},
    ):
        with pytest.raises(ConfigError):
            Config(**bad)
    with pytest.raises(ConfigError, match="requires async_llm_sampling"):
        Config(async_generation_window=2)


def test_adaptive_mutation_mode_and_policy_fields():
    config = Config(mutation_mode="adaptive", adaptive_mutation_task_preference="diff")
    assert config.mutation_mode == "adaptive"
    for bad in (
        {"adaptive_mutation_task_preference": "rewrite"},
        {"adaptive_mutation_failure_switch_count": 0},
        {"adaptive_mutation_failure_switch_count": 6},
        {"adaptive_mutation_full_max_files": 0},
        {"adaptive_mutation_full_max_chars": -1},
    ):
        with pytest.raises(ConfigError):
            Config(**bad)


def test_external_command_policy_is_normalized():
    default = Config().external_command_policy
    assert default["schema"] == "libreevolve.external_command_policy.v1"
    assert default["mode"] == "allow" and default["allow_shell"] is False
    config = Config(external_command_policy={"mode": "DENY", "commands": ["gcc"]})
    assert config.external_command_policy["mode"] == "deny"
    assert config.external_command_policy["command_allowlist"] == ["gcc"]
    for bad in ({"mode": "maybe"}, {"unknown": 1}, {"max_children": 0}, "deny"):
        with pytest.raises(ConfigError):
            Config(external_command_policy=bad)


def test_compute_budget_is_optional_and_normalized():
    assert Config().compute_budget is None
    config = Config(
        run_id="budget-run",
        compute_budget={"enabled": True, "limits": {"max_compute_hours": 2}},
    )
    assert config.compute_budget["limits"]["max_compute_hours"] == 2.0
    assert len(config.compute_budget_config_sha256()) == 64
    with pytest.raises(ConfigError):
        Config(compute_budget={"enabled": True, "limits": {"max_compute_hours": -1}})
    with pytest.raises(ConfigError):
        Config(compute_budget={"surprise": True})


_RUNNER = {
    "language": "Expression",
    "file_patterns": ["solution.expr"],
    "runner_command": ["{python}", "-I", "{workspace}/run.py", "{primary}"],
    "execution_status": "executable_local_subprocess",
}
_BUILD = {
    "name": "C_Compiler",
    "build_files": ["solution.c", "toolchain.lock"],
    "build_command": ["{toolchain}", "-O2", "solution.c", "-o", "program.exe"],
    "artifact_patterns": ["program.exe"],
    "toolchain_candidates": ["clang", "gcc", "cc"],
    "dependency_lock_sha256": {"toolchain.lock": "a" * 64},
    "execution_status": "executable_local_subprocess",
}


def _runner_stage(**overrides):
    stage = {"name": "run_c", "mode": "candidate_runner",
             "language_runner": "expression", "build_system": "c_compiler"}
    stage.update(overrides)
    return stage


def test_candidate_runner_declarations_and_stage_bindings():
    config = Config(
        candidate_language_runners=[dict(_RUNNER)],
        candidate_build_systems=[dict(_BUILD)],
        eval_stages=[_runner_stage(language_runner="EXPRESSION")],
    )
    assert config.candidate_language_runners[0]["language"] == "expression"
    build = config.candidate_build_systems[0]
    assert build["name"] == "c_compiler"
    assert build["toolchain_version_command"] == ["{toolchain}", "--version"]
    assert build["execution_environment"] == {"type": "host_subprocess_v1"}
    assert config.eval_stages[0]["language_runner"] == "expression"
    # Validation is idempotent on normalized declarations.
    before = dataclasses.asdict(config)
    config.validate()
    assert dataclasses.asdict(config) == before


@pytest.mark.parametrize(("kwargs", "match"), [
    ({"eval_stages": [_runner_stage(language_runner="rust")]}, "unknown candidate language"),
    ({"eval_stages": [_runner_stage(build_system="make")]}, "unknown candidate build"),
    ({"eval_stages": [_runner_stage()], "validator_network_policy": "deny"},
     "validator_network_policy='host'"),
    ({"eval_stages": [{"name": "x", "language_runner": "expression"}]},
     "require mode='candidate_runner'"),
    ({"candidate_build_systems": [{**_BUILD, "toolchain_candidates": []}]},
     "no toolchain_candidates"),
    ({"candidate_build_systems": [{**_BUILD, "execution_environment": {
        "type": "oci_container_v1", "image": "docker.io/library/gcc:14"}}]},
     "immutable OCI image"),
    ({"candidate_language_runners": [{**_RUNNER, "runner_command": ["{cwd}/x"]}]},
     "unknown placeholder"),
])
def test_candidate_runner_configuration_errors(kwargs, match):
    base = {
        "candidate_language_runners": [dict(_RUNNER)],
        "candidate_build_systems": [dict(_BUILD)],
    }
    base.update(kwargs)
    with pytest.raises(ConfigError, match=match):
        Config(**base)


def test_oci_candidate_build_config_is_digest_pinned():
    image = "docker.io/library/gcc@sha256:" + "b" * 64
    config = Config(candidate_build_systems=[{
        **_BUILD,
        "dependency_lock_sha256": {},
        "execution_environment": {"type": "oci_container_v1", "image": image,
                                  "runtime_candidates": ["podman"], "tmpfs_exec": True},
    }])
    environment = config.candidate_build_systems[0]["execution_environment"]
    assert environment["image"] == image
    assert environment["pull_policy"] == "never" and environment["network"] == "none"
    assert environment["tmpfs_exec"] is True


def test_prompt_context_mode_defaults_to_default_and_accepts_semantic_delta():
    assert Config().prompt_context_mode == "default"
    assert Config().semantic_delta_max_entries == 4
    config = Config(prompt_context_mode="semantic_delta", semantic_delta_max_entries=64)
    assert config.prompt_context_mode == "semantic_delta"
    assert config.semantic_delta_max_entries == 64


@pytest.mark.parametrize("mode", ["full_code", "Semantic_Delta", "", None, 1])
def test_prompt_context_mode_rejects_unknown_modes(mode):
    with pytest.raises(ConfigError, match="prompt_context_mode"):
        Config(prompt_context_mode=mode)


@pytest.mark.parametrize("value", [0, -1, 65, True, 2.0, "4", None])
def test_semantic_delta_max_entries_is_a_bounded_integer(value):
    with pytest.raises(ConfigError, match="semantic_delta_max_entries"):
        Config(semantic_delta_max_entries=value)
