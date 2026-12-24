"""Configuration contracts for the bounded engineering preview."""

import dataclasses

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
    assert config.backends == [{"type": "codex", "model": "gpt-5.6-luna",
                                "reasoning_effort": "high"}]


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
    {"type": "openai", "model": "gpt-5.6-luna", "reasoning_effort": "high"},
    {"type": "custom", "model": "local", "reasoning_effort": "high"},
    {"type": "codex", "model": "different-model", "reasoning_effort": "high"},
    {"type": "codex", "model": "gpt-5.6-luna", "reasoning_effort": "max"},
])
def test_only_reference_backend_is_configurable(spec):
    with pytest.raises(ConfigError):
        Config(backends=[spec])


def test_backend_ensemble_and_subscription_price_are_rejected():
    backend = Config().backends[0]
    with pytest.raises(ConfigError, match="one Codex"):
        Config(backends=[dict(backend), dict(backend)])
    with pytest.raises(ConfigError, match="charges are unknown"):
        Config(backends=[{**backend, "cost_usd_per_million_tokens": 1}])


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
