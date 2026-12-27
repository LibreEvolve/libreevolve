"""Config profiles, env-var API key references and override layering (#308).

All offline: environment variables hold fake sentinel strings set with
``monkeypatch``, provider SDKs are the fakes from ``tests.llm.provider_fakes``
and sockets are blocked.  No real key is used and no provider is called.
"""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import yaml

from libreevolve.alpha import alpha_config
from libreevolve.core.config import Config, ConfigError
from libreevolve.core.config_profiles import (
    CONFIG_PROFILE_SOURCE_SCHEMA,
    CREDENTIAL_ENV_REFERENCES_SCHEMA,
    ConfigProfile,
    ConfigProfileError,
    apply_cli_config_layers,
    build_effective_config_mapping,
    credential_env_references,
    find_literal_credentials,
    is_literal_credential_key,
    load_config_profile,
    merge_config_layers,
    parse_backend_shorthand,
    reject_literal_credentials,
    validate_profile_mapping,
)
from libreevolve.core.loop import evolve
from libreevolve.llm import openai as openai_module
from libreevolve.problems.loader import Problem
from tests.llm.provider_fakes import offline_providers  # noqa: F401

# Fake values only: shaped like provider keys so the redaction grammar and
# the scanner both see them, but they authenticate nothing.
FAKE_ENV_NAME = "LIBREEVOLVE_TEST_FAKE_PROVIDER_KEY"
FAKE_ENV_VALUE = "fake-env-value-7f3c9a1e-never-persist"  # pragma: allowlist secret
FAKE_KEY_SHAPED = "sk-proj-FAKEFAKEFAKEFAKEFAKE0000"  # pragma: allowlist secret
TOKEN_SHAPED_ENV_NAME = "GHP_" + "A" * 16
EDIT = "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"


def _write(path: Path, text: str) -> Path:
    path.write_bytes(text.encode("utf-8"))
    return path


# -- literal credential rejection ------------------------------------------


@pytest.mark.parametrize(
    "key",
    ["api_key", "API-KEY", "apikey", "openai_api_key", "token", "password",
     "db_password", "authorization", "client_secret", "private_key", "credentials",
     "x_api_key", "refresh_token"],
)
def test_credential_keys_are_detected(key):
    assert is_literal_credential_key(key)


@pytest.mark.parametrize(
    "key",
    ["api_key_env", "OPENAI_API_KEY_ENV", "max_tokens", "max_llm_tokens",
     "context_window_tokens", "reserved_output_tokens", "llm_role_token_limits",
     "auth_name", "auth_homes", "auth_registry_path", "model"],
)
def test_env_references_and_budget_fields_are_not_credentials(key):
    assert not is_literal_credential_key(key)


@pytest.mark.parametrize(
    ("values", "path"),
    [
        ({"backends": [{"type": "openai", "model": "m", "api_key": FAKE_KEY_SHAPED}]},
         "backends[0].api_key"),
        ({"openai_api_key": FAKE_ENV_VALUE}, "openai_api_key"),
        ({"plugins": [{"kwargs": {"token": FAKE_ENV_VALUE}}]}, "plugins[0].kwargs.token"),
        ({"backends": [{"type": "openai", "model": "m", "base_url": FAKE_KEY_SHAPED}]},
         "backends[0].base_url"),
    ],
)
def test_literal_credentials_are_rejected_without_echoing_values(values, path):
    assert find_literal_credentials(values) == [path]
    with pytest.raises(ConfigProfileError) as excinfo:
        reject_literal_credentials(values, source="config.yaml")
    message = str(excinfo.value)
    assert path in message and "api_key_env" in message
    assert FAKE_ENV_VALUE not in message and FAKE_KEY_SHAPED not in message
    assert isinstance(excinfo.value, ConfigError)


def test_secret_shaped_key_names_are_not_echoed_in_paths():
    values = {"backends": [{FAKE_KEY_SHAPED: "x"}]}
    with pytest.raises(ConfigProfileError) as excinfo:
        validate_profile_mapping(values)
    assert FAKE_KEY_SHAPED not in str(excinfo.value)
    assert "backends[0].<key>" in str(excinfo.value)


def test_env_reference_must_be_a_variable_name_not_a_value():
    values = {"backends": [{"type": "openai", "model": "m", "api_key_env": "lower-case-key"}]}  # pragma: allowlist secret
    with pytest.raises(ConfigProfileError, match=r"backends\[0\]\.api_key_env must be an upper-case"):
        validate_profile_mapping(values)
    # A key-shaped value is caught by the secret scan before the name check.
    values["backends"][0]["api_key_env"] = FAKE_KEY_SHAPED
    with pytest.raises(ConfigProfileError) as excinfo:
        validate_profile_mapping(values)
    assert FAKE_KEY_SHAPED not in str(excinfo.value)


def test_config_rejects_literal_backend_key_with_env_hint():
    with pytest.raises(ConfigError) as excinfo:
        Config(backends=[{"type": "openai", "model": "gpt-4.1", "api_key": FAKE_KEY_SHAPED}])
    message = str(excinfo.value)
    assert "unsupported fields ['api_key']" in message
    assert "set api_key_env to an environment variable name" in message
    assert FAKE_KEY_SHAPED not in message


def test_config_unsupported_non_credential_field_keeps_plain_message():
    with pytest.raises(ConfigError) as excinfo:
        Config(backends=[{"type": "openai", "model": "gpt-4.1", "flavour": "x"}])
    assert str(excinfo.value).endswith("has unsupported fields ['flavour']")


def test_default_and_alpha_init_configs_pass_profile_validation_unchanged():
    defaults = {f.name: getattr(Config(), f.name) for f in dataclasses.fields(Config)
                if f.name != "run_id"}
    assert validate_profile_mapping(defaults) == defaults
    alpha = alpha_config("gpt-5.6-luna", codex_cwd="codex-cwd")
    before = yaml.safe_dump(alpha, sort_keys=False)
    assert build_effective_config_mapping(alpha) == alpha
    assert yaml.safe_dump(alpha, sort_keys=False) == before


# -- profile files -----------------------------------------------------------


def test_load_config_profile_records_manifest_safe_source(tmp_path):
    text = (
        "max_llm_calls: 2\n"
        "backends:\n"
        "  - type: openai\n"
        "    model: gpt-4.1\n"
        f"    api_key_env: {FAKE_ENV_NAME}\n"
    )
    path = _write(tmp_path / "openai-profile.yaml", text)

    profile = load_config_profile(path)

    assert profile.values["backends"][0]["api_key_env"] == FAKE_ENV_NAME
    assert profile.source["schema"] == CONFIG_PROFILE_SOURCE_SCHEMA
    assert profile.source["path"] == "openai-profile.yaml"
    assert profile.source["bytes"] == len(text.encode("utf-8"))
    assert len(profile.source["sha256"]) == 64
    assert str(tmp_path) not in json.dumps(profile.source)
    assert "gpt-4.1" not in repr(profile)  # repr shows keys, never values


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("- a\n- b\n", "YAML mapping at the top level"),
        ("seed: 1\nseed: 2\n", "duplicate key"),
        ("a: &x 1\nb: *x\n", "anchors are not supported"),
        ("1: x\n", "keys must be strings"),
        (f"backends:\n  - type: openai\n    model: m\n    api_key: {FAKE_KEY_SHAPED}\n",
         "must not contain literal credentials"),
    ],
)
def test_load_config_profile_rejects_bad_files(tmp_path, text, match):
    path = _write(tmp_path / "bad.yaml", text)
    with pytest.raises(ConfigProfileError, match=match) as excinfo:
        load_config_profile(path)
    assert FAKE_KEY_SHAPED not in str(excinfo.value)
    assert str(tmp_path) not in str(excinfo.value)


def test_load_config_profile_rejects_missing_non_utf8_and_directories(tmp_path):
    with pytest.raises(ConfigProfileError, match="does not exist"):
        load_config_profile(tmp_path / "missing.yaml")
    (tmp_path / "dir.yaml").mkdir()
    with pytest.raises(ConfigProfileError, match="regular file"):
        load_config_profile(tmp_path / "dir.yaml")
    bad = tmp_path / "latin1.yaml"
    bad.write_bytes(b"seed: \xff\n")
    with pytest.raises(ConfigProfileError, match="not UTF-8"):
        load_config_profile(bad)


def test_load_config_profile_rejects_links(tmp_path):
    target = _write(tmp_path / "real.yaml", "seed: 3\n")
    link = tmp_path / "link.yaml"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform")
    with pytest.raises(ConfigProfileError, match="must not be a link"):
        load_config_profile(link)


def test_empty_profile_is_an_empty_layer(tmp_path):
    profile = load_config_profile(_write(tmp_path / "empty.yaml", ""))
    assert profile.values == {}


# -- --backend shorthand -----------------------------------------------------


def test_backend_shorthand_codex_selects_preview_lane():
    assert parse_backend_shorthand("codex") == {
        "type": "codex", "model": "gpt-5.6-luna", "reasoning_effort": "high",
    }


def test_backend_shorthand_with_model_and_env_reference():
    assert parse_backend_shorthand("openai:gpt-4.1", api_key_env=FAKE_ENV_NAME) == {
        "type": "openai", "model": "gpt-4.1", "api_key_env": FAKE_ENV_NAME,
    }


@pytest.mark.parametrize("env_name", [None, FAKE_ENV_NAME])
def test_gemini_shorthand_preserves_model_and_optional_env(env_name):
    expected = {"type": "gemini", "model": "gemini-2.5-Flash"}
    if env_name is not None:
        expected["api_key_env"] = env_name
    backend = parse_backend_shorthand("gemini:gemini-2.5-Flash", api_key_env=env_name)
    assert backend == expected
    if env_name is None:
        assert Config(backends=[backend]).backends == [expected]
    else:
        with pytest.raises(ConfigError, match="unsupported fields.*api_key_env"):
            Config(backends=[backend])


def test_gemini_override_replaces_profile_backend_and_records_only_env_name(tmp_path, monkeypatch):
    monkeypatch.setenv(FAKE_ENV_NAME, FAKE_ENV_VALUE)
    profile = _write(tmp_path / "profile.yaml", "backends:\n  - type: openai\n    model: old\n")
    effective, source = apply_cli_config_layers(
        {}, {}, allowed_keys={"backends"}, profile_path=profile,
        backend="gemini:gemini-2.5-Flash", api_key_env=FAKE_ENV_NAME,
    )
    expected = {"type": "gemini", "model": "gemini-2.5-Flash", "api_key_env": FAKE_ENV_NAME}
    assert effective["backends"] == [expected]
    with pytest.raises(ConfigError, match="unsupported fields.*api_key_env"):
        Config(**effective)
    assert source["backend_override"] == expected
    references = credential_env_references(effective["backends"])
    assert references["references"] == [{
        "backend_index": 0, "type": "gemini", "field": "api_key_env",
        "env_var": FAKE_ENV_NAME, "present": True,
    }]
    assert FAKE_ENV_VALUE not in json.dumps([effective, source, references])


@pytest.mark.parametrize("backend", ["gemini:gemini-2.5-flash", "openai:gpt-4.1", "anthropic:c"])
def test_backend_override_rejects_token_shaped_env_name_without_echoing_it(backend):
    with pytest.raises(ConfigProfileError, match="--api-key-env") as exc:
        apply_cli_config_layers(
            {}, {}, allowed_keys={"backends"}, backend=backend, api_key_env=TOKEN_SHAPED_ENV_NAME
        )
    assert TOKEN_SHAPED_ENV_NAME not in str(exc.value)


@pytest.mark.parametrize("env_name", ["lowercase", "1INVALID", "BAD-NAME", ""])
def test_gemini_shorthand_rejects_invalid_env_names(env_name):
    with pytest.raises(ConfigProfileError, match="upper-case environment variable"):
        parse_backend_shorthand("gemini:gemini-2.5-flash", api_key_env=env_name)


def test_ollama_shorthand_supplies_an_explicit_loopback_host(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "https://remote.example.test")
    backend = parse_backend_shorthand("ollama:llama3.1")
    assert backend == {"type": "ollama", "model": "llama3.1", "host": "http://localhost:11434"}
    assert Config(backends=[backend]).backends == [backend]


@pytest.mark.parametrize(
    ("spec", "kwargs", "match"),
    [
        ("", {}, "TYPE or TYPE:MODEL"),
        ("openai", {}, "needs a model"),
        ("openai:", {}, "needs a model after"),
        ("gemini", {}, "needs a model"),
        ("gemini:", {}, "needs a model after"),
        ("OpenAI:gpt", {}, "lower-case backend type"),
        ("custom:pkg.mod:Cls", {}, "cannot select a custom backend"),
        (f"openai:{FAKE_KEY_SHAPED}", {}, "secret-looking"),
        ("ollama:llama3.1", {"api_key_env": FAKE_ENV_NAME}, "not supported for the ollama"),
        ("codex", {"api_key_env": FAKE_ENV_NAME}, "not supported for the codex"),
        ("openai:gpt-4.1", {"api_key_env": "not a name"}, "upper-case environment variable"),  # pragma: allowlist secret
    ],
)
def test_backend_shorthand_rejects_bad_specs(spec, kwargs, match):
    with pytest.raises(ConfigProfileError, match=match) as excinfo:
        parse_backend_shorthand(spec, **kwargs)
    assert FAKE_KEY_SHAPED not in str(excinfo.value)


def test_backend_shorthand_still_goes_through_config_validation():
    effective = build_effective_config_mapping({}, backend="azure:gpt-4.1")
    with pytest.raises(ConfigError, match="type must be one of"):
        Config(**effective)


# -- layering ----------------------------------------------------------------


def test_layers_merge_by_top_level_key_in_precedence_order():
    problem = {"seed": 1, "max_llm_calls": 5, "backends": [{"type": "codex", "model": "gpt-5.6-luna",
                                                           "reasoning_effort": "high"}]}
    profile = ConfigProfile(
        values={"seed": 2, "max_runtime_seconds": 60.0,
                "backends": [{"type": "ollama", "model": "a", "host": "http://127.0.0.1:11434"},
                             {"type": "ollama", "model": "b", "host": "http://127.0.0.1:11434"}]},
        source={},
    )
    effective = build_effective_config_mapping(
        problem,
        profile=profile,
        backend="openai:gpt-4.1",
        api_key_env=FAKE_ENV_NAME,
        overrides={"seed": 3, "max_llm_calls": None},
    )
    assert effective == {
        "seed": 3,                      # explicit CLI flag wins
        "max_llm_calls": 5,             # None means "flag not given"
        "max_runtime_seconds": 60.0,    # from the profile
        "backends": [{"type": "openai", "model": "gpt-4.1", "api_key_env": FAKE_ENV_NAME}],
    }
    # Inputs are not mutated.
    assert problem["seed"] == 1 and len(profile.values["backends"]) == 2


def test_profile_backends_replace_problem_backends_whole():
    merged = merge_config_layers({"backends": [1, 2, 3], "a": 1}, {"backends": [9]}, None)
    assert merged == {"backends": [9], "a": 1}


def test_no_layers_keeps_problem_config_identical():
    problem = {"seed": 7, "max_llm_calls": 2}
    assert build_effective_config_mapping(problem) == problem
    assert build_effective_config_mapping(None) == {}


def test_api_key_env_without_backend_is_refused():
    with pytest.raises(ConfigProfileError, match="requires --backend"):
        build_effective_config_mapping({}, api_key_env=FAKE_ENV_NAME)


def test_every_layer_is_scanned_for_credentials():
    with pytest.raises(ConfigProfileError, match="config.yaml must not contain"):
        build_effective_config_mapping({"password": FAKE_ENV_VALUE})
    with pytest.raises(ConfigProfileError, match="config profile must not contain"):
        build_effective_config_mapping({}, profile={"api_key": FAKE_ENV_VALUE})
    with pytest.raises(ConfigProfileError, match="CLI overrides must not contain"):
        build_effective_config_mapping({}, overrides={"token": FAKE_ENV_VALUE})


# -- env references and redaction -------------------------------------------


def test_credential_env_references_skip_token_shaped_names():
    backends = [{"type": "gemini", "api_key_env": TOKEN_SHAPED_ENV_NAME}]
    assert credential_env_references(backends)["references"] == []


def test_credential_env_references_report_presence_never_values(monkeypatch):
    monkeypatch.setenv(FAKE_ENV_NAME, FAKE_ENV_VALUE)
    monkeypatch.delenv("LIBREEVOLVE_TEST_UNSET_KEY", raising=False)
    backends = [
        {"type": "openai", "model": "gpt-4.1", "api_key_env": FAKE_ENV_NAME},
        {"type": "anthropic", "model": "c", "api_key_env": "LIBREEVOLVE_TEST_UNSET_KEY"},  # pragma: allowlist secret
        {"type": "codex", "model": "gpt-5.6-luna", "reasoning_effort": "high"},
    ]
    record = credential_env_references(backends)
    assert record["schema"] == CREDENTIAL_ENV_REFERENCES_SCHEMA
    assert [(r["backend_index"], r["env_var"], r["present"]) for r in record["references"]] == [
        (0, FAKE_ENV_NAME, True),
        (1, "LIBREEVOLVE_TEST_UNSET_KEY", False),
    ]
    assert FAKE_ENV_VALUE not in json.dumps(record)


def test_config_repr_and_str_never_contain_env_values(monkeypatch):
    monkeypatch.setenv(FAKE_ENV_NAME, FAKE_ENV_VALUE)
    effective = build_effective_config_mapping(
        {}, backend="openai:gpt-4.1", api_key_env=FAKE_ENV_NAME
    )
    config = Config(**effective)
    assert FAKE_ENV_NAME in repr(config)
    for rendered in (repr(config), str(config), repr(effective)):
        assert FAKE_ENV_VALUE not in rendered


def _problem(tmp_path: Path) -> Problem:
    problem_dir = tmp_path / "profile_problem"
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "validate.py").write_text(
        "def evaluate(code):\n"
        "    return {'score': 1.0 if 'x=2' in code else 0.25, 'is_valid': True}\n",
        encoding="utf-8",
    )
    return Problem(
        name="profile_problem",
        task_description="Improve x.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=["x=1\n"],
        problem_dir=problem_dir,
    )


def _profile_config(tmp_path: Path, run_name: str) -> Config:
    profile = load_config_profile(_write(
        tmp_path / "profile.yaml",
        "max_generations: 1\n"
        "mutation_mode: diff\n"
        f"log_dir: {json.dumps(str(tmp_path / 'runs'))}\n"
        "backends:\n"
        "  - type: openai\n"
        "    model: gpt-4.1\n"
        "    provider_max_retries: 0\n"
        f"    api_key_env: {FAKE_ENV_NAME}\n",
    ))
    effective = build_effective_config_mapping({}, profile=profile)
    effective["problem_name"] = run_name
    return Config(**effective)


def _all_run_text(run_dir: Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(run_dir.rglob("*"))
        if path.is_file()
    )


def test_env_key_value_never_reaches_run_artifacts(tmp_path, offline_providers, monkeypatch):
    monkeypatch.setenv(FAKE_ENV_NAME, FAKE_ENV_VALUE)
    offline_providers.replies["openai"] = EDIT
    config = _profile_config(tmp_path, "profile_ok")

    best = evolve(_problem(tmp_path), config)

    assert best is not None
    run_dir = tmp_path / "runs" / "profile_ok"
    assert (run_dir / "manifest.json").is_file()
    assert (run_dir / "llm_calls.jsonl").is_file()
    # The key reached the (fake) client from the named env var ...
    assert [c["api_key"] for c in offline_providers.constructed["openai"]] == [
        FAKE_ENV_VALUE
    ] * len(offline_providers.constructed["openai"])
    # ... but no artifact holds it, while the manifest keeps the env var name.
    assert FAKE_ENV_VALUE not in _all_run_text(run_dir)
    assert FAKE_ENV_NAME in (run_dir / "manifest.json").read_text(encoding="utf-8")


def test_env_key_value_echoed_by_a_failing_provider_is_redacted(
    tmp_path, offline_providers, monkeypatch
):
    monkeypatch.setenv(FAKE_ENV_NAME, FAKE_ENV_VALUE)
    sdk = ModuleType("openai")

    class AuthenticationError(Exception):
        """Shaped like the SDK's 401 error: it carries ``status_code``."""

        status_code = 401

    class OpenAI:
        def __init__(self, **kwargs):
            key = kwargs["api_key"]

            def create(**_request):
                raise AuthenticationError(f"invalid key {key} for request")

            self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))

    sdk.OpenAI = OpenAI
    monkeypatch.setattr(openai_module, "_load_openai_sdk", lambda: sdk)
    config = _profile_config(tmp_path, "profile_fail")

    try:
        evolve(_problem(tmp_path), config)
    except Exception as exc:  # a failed run may raise: its trace must be clean too
        assert FAKE_ENV_VALUE not in repr(exc) and FAKE_ENV_VALUE not in str(exc)

    run_dir = tmp_path / "runs" / "profile_fail"
    calls_text = (run_dir / "llm_calls.jsonl").read_text(encoding="utf-8")
    assert "HTTP 401" in calls_text and "[REDACTED]" in calls_text
    assert FAKE_ENV_VALUE not in _all_run_text(run_dir)
