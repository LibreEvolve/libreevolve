"""Offline policy tests for OpenAI-compatible server endpoints."""

import pytest

from libreevolve.llm.openai_compat import (
    OpenAIConfigurationError,
    resolve_openai_client_settings,
    resolve_openai_compat_client_settings,
)


@pytest.mark.parametrize("flavor", ["generic", "vllm", "sglang", "llamacpp"])
@pytest.mark.parametrize("url", ["http://127.0.0.1:8000/v1", "http://127.42.0.1/v1", "http://[::1]:8000/v1", "http://localhost/v1", "https://example.com/v1"])
def test_endpoints_and_flavors(url, flavor):
    settings = resolve_openai_compat_client_settings(base_url=url, provider_flavor=flavor, environ={"OPENAI_API_KEY": "test-key"})
    assert settings.base_url == url
    assert settings.api_key == "test-key"  # pragma: allowlist secret


@pytest.mark.parametrize("url", [None, "", "localhost:8000/v1", "http://example.com/v1", "http://localhost.example.com/v1", "http://localhost./v1", "http://127.0.0.1.example.com/v1", "http://[::2]/v1", "https://user:password@example.com/v1", "https://@example.com/v1", "https://example.com:0/v1", "https://example.com:65536/v1", "https://example.com:/v1", "https://127.1/v1", "https://example..com/v1", "https://example.com\\@localhost/v1", "http://[::1%25lo]/v1"])  # pragma: allowlist secret
def test_invalid_endpoints(url):
    with pytest.raises(OpenAIConfigurationError) as exc:
        resolve_openai_compat_client_settings(base_url=url, environ={"OPENAI_API_KEY": "secret-value"})  # pragma: allowlist secret
    assert "secret-value" not in str(exc.value)
    assert "password" not in str(exc.value)


@pytest.mark.parametrize("flavor", [None, "lmstudio", "VLLM", "", 42])
def test_invalid_flavors(flavor):
    with pytest.raises(OpenAIConfigurationError):
        resolve_openai_compat_client_settings(base_url="https://example.com/v1", provider_flavor=flavor, environ={"OPENAI_API_KEY": "key"})  # pragma: allowlist secret


class NoKeyRead(dict):
    def get(self, key, default=None):
        assert key != "OPENAI_API_KEY"
        return super().get(key, default)


def test_explicit_local_opt_in_never_reads_ambient_key():
    settings = resolve_openai_compat_client_settings(base_url="http://localhost:8000/v1", allow_empty_local_api_key=True, environ=NoKeyRead(OPENAI_API_KEY="secret-value"))
    assert settings.api_key and settings.api_key != "secret-value"  # pragma: allowlist secret
    assert "secret-value" not in repr(settings)
    assert "secret-value" not in repr(settings.client_context())


@pytest.mark.parametrize("url, opt_in", [("https://example.com/v1", True), ("http://localhost/v1", 1), ("http://localhost/v1", "true")])
def test_unsafe_opt_in_rejected(url, opt_in):
    with pytest.raises(OpenAIConfigurationError):
        resolve_openai_compat_client_settings(base_url=url, allow_empty_local_api_key=opt_in, environ=NoKeyRead())


def test_missing_key_requires_credential_without_opt_in():
    with pytest.raises(OpenAIConfigurationError):
        resolve_openai_compat_client_settings(base_url="http://localhost/v1", environ={})
    with pytest.raises(OpenAIConfigurationError):
        resolve_openai_compat_client_settings(base_url="https://example.com/v1", environ={})


def test_invalid_endpoint_does_not_read_credentials():
    with pytest.raises(OpenAIConfigurationError):
        resolve_openai_compat_client_settings(
            base_url="http://example.com/v1", environ=NoKeyRead()
        )


def test_remote_uses_selected_credential_and_hides_it():
    settings = resolve_openai_compat_client_settings(
        base_url="https://example.com/v1", api_key_env="CUSTOM_KEY",  # pragma: allowlist secret
        environ={"CUSTOM_KEY": "secret-value", "OPENAI_API_KEY": "other-key"},  # pragma: allowlist secret
    )
    assert settings.api_key == "secret-value"  # pragma: allowlist secret
    assert "secret-value" not in repr(settings)
    assert "secret-value" not in repr(settings.client_context())


def test_malformed_credentials_are_rejected_without_disclosure():
    with pytest.raises(OpenAIConfigurationError) as exc:
        resolve_openai_compat_client_settings(
            base_url="https://example.com/v1", environ={"OPENAI_API_KEY": " secret-value "}
        )
    assert "secret-value" not in str(exc.value)


def test_openai_defaults_remain_unchanged():
    settings = resolve_openai_client_settings(environ={"OPENAI_API_KEY": "test-key"})
    assert settings.base_url is None
    assert settings.api_key == "test-key"  # pragma: allowlist secret


@pytest.mark.parametrize(
    "key_name, other_name, other_field",
    [
        ("OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "project"),
        ("OPENAI_PROJECT_ID", "OPENAI_ORG_ID", "organization"),
    ],
)
@pytest.mark.parametrize("local", [False, True])
def test_credential_variable_is_excluded_from_metadata(key_name, other_name, other_field, local):
    url = "http://localhost/v1" if local else "https://example.com/v1"
    credential = "fixture123"  # pragma: allowlist secret
    settings = resolve_openai_compat_client_settings(
        base_url=url,
        api_key_env=key_name,
        allow_empty_local_api_key=local,
        environ={key_name: credential, other_name: "public"},
    )
    if local:
        assert settings.api_key != credential
    else:
        assert settings.api_key == credential
    assert settings.api_key not in repr(settings)
    assert settings.client_context() == {"base_url": url, other_field: "public"}


def test_credential_variable_cannot_supply_base_url_fallback():
    settings = resolve_openai_client_settings(
        api_key_env="OPENAI_BASE_URL",  # pragma: allowlist secret
        environ={"OPENAI_BASE_URL": "https://example.com/v1"},
    )
    assert settings.api_key not in repr(settings)
    assert settings.client_context() == {}


def test_explicit_metadata_still_wins_when_key_name_collides():
    settings = resolve_openai_compat_client_settings(
        base_url="https://example.com/v1",
        api_key_env="OPENAI_PROJECT_ID",  # pragma: allowlist secret
        project="explicit",
        environ={"OPENAI_PROJECT_ID": "fixture123"},
    )
    assert settings.client_context()["project"] == "explicit"
