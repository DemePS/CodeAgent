"""Which Claude service the agent uses: Foundry whenever its endpoint is set, else Anthropic's own API."""

import os
import subprocess
import sys

import anthropic
import httpx
import pytest

from seedagent import config, errors

FOUNDRY = "https://x.services.ai.azure.com/anthropic"


@pytest.fixture
def env(monkeypatch):
    for name in ("ANTHROPIC_FOUNDRY_ENDPOINT", "ANTHROPIC_FOUNDRY_API_KEY", "ANTHROPIC_FOUNDRY_DEPLOYMENT",
                 "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "CODEAGENT_PROVIDER", "DEEPSEEK_API_KEY",
                 "OPENAI_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    config.clear()
    yield monkeypatch
    config.clear()


def model_with(**settings) -> str:
    """MODEL as a fresh process reads it at import (empty values count as unset, and block any .env)."""
    names = ("ANTHROPIC_FOUNDRY_ENDPOINT", "ANTHROPIC_FOUNDRY_DEPLOYMENT", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL")
    environment = {**os.environ, **{name: settings.get(name, "") for name in names}}
    return subprocess.run([sys.executable, "-c", "from seedagent.config import get_model; print(get_model())"],
                          env=environment, capture_output=True, text=True, check=True).stdout.strip()


def test_foundry_with_key_stays_on_foundry_even_with_an_anthropic_key(env):
    env.setenv("ANTHROPIC_FOUNDRY_ENDPOINT", FOUNDRY)
    env.setenv("ANTHROPIC_FOUNDRY_API_KEY", "foundry-key")
    env.setenv("ANTHROPIC_API_KEY", "anthropic-key")  # set for some other tool
    assert not config.uses_anthropic_api()
    client = config._get_client()
    assert isinstance(client, anthropic.AnthropicFoundry)
    assert str(client.base_url).startswith(FOUNDRY)
    assert FOUNDRY in errors.connection_summary() and "deployment" in errors.connection_summary()


def test_anthropic_api_when_no_foundry_endpoint(env):
    env.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    assert config.uses_anthropic_api()
    client = config._get_client()
    assert type(client) is anthropic.Anthropic
    assert client.api_key == "anthropic-key"
    assert "Anthropic API" in errors.connection_summary()


def test_neither_keeps_todays_missing_endpoint_error(env):
    assert not config.uses_anthropic_api()
    with pytest.raises(KeyError) as raised:
        config._get_client()
    message = errors.describe(raised.value)
    assert "ANTHROPIC_FOUNDRY_ENDPOINT is not set" in message and "ANTHROPIC_API_KEY" in message


def test_model_setting_follows_the_service():
    assert model_with(ANTHROPIC_FOUNDRY_ENDPOINT=FOUNDRY, ANTHROPIC_FOUNDRY_DEPLOYMENT="my-deployment",
                      ANTHROPIC_API_KEY="k", ANTHROPIC_MODEL="ignored-on-foundry") == "my-deployment"
    assert model_with(ANTHROPIC_API_KEY="k", ANTHROPIC_MODEL="claude-sonnet-5",
                      ANTHROPIC_FOUNDRY_DEPLOYMENT="ignored-without-foundry") == "claude-sonnet-5"
    assert model_with(ANTHROPIC_API_KEY="k") == "claude-sonnet-5"


def test_the_context_window_default_by_model(env, monkeypatch):
    """Matched by model id alone, not by provider: any model in VERIFIED_CONTEXT_WINDOWS gets its real window,
    whoever is serving it -- Claude on Anthropic's API, DeepSeek, or (if the name happens to match) Foundry."""
    monkeypatch.setattr(config, "get_model", lambda: "claude-sonnet-5")
    assert config._model_context_window() == 1_000_000
    monkeypatch.setattr(config, "get_model", lambda: "claude-sonnet-5-20261101")  # a dated id of the same model
    assert config._model_context_window() == 1_000_000
    monkeypatch.setattr(config, "get_model", lambda: "claude-haiku-4-5")  # the one current-model exception: 200,000
    assert config._model_context_window() == 200_000
    monkeypatch.setattr(config, "get_model", lambda: "my-foundry-deployment")  # tells us nothing about the model
    assert config._model_context_window() == 200_000
    monkeypatch.setattr(config, "get_model", lambda: "deepseek-flash")  # verified directly against api.deepseek.com
    assert config._model_context_window() == 1_048_576
    monkeypatch.setattr(config, "get_model", lambda: "deepseek-v4-pro")
    assert config._model_context_window() == 1_048_576


def test_access_denied_names_the_right_key(env):
    env.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(401, request=request)
    error = anthropic.AuthenticationError("invalid x-api-key", response=response, body=None)
    assert "ANTHROPIC_API_KEY" in errors.describe(error)


# --- DeepSeek: the Anthropic client on DeepSeek's base URL -------------------------------------------------------------------

@pytest.fixture
def deepseek_env(env):
    for name in ("DEEPSEEK_API_KEY", "CODEAGENT_PROVIDER", "ANTHROPIC_BASE_URL"):
        env.delenv(name, raising=False)
    return env


def test_a_deepseek_key_alone_selects_deepseek(deepseek_env):
    deepseek_env.setenv("DEEPSEEK_API_KEY", "ds-key")
    assert config.uses_deepseek() and config.uses_anthropic_api() and config.active_provider() == "deepseek"
    client = config._get_client()
    assert type(client) is anthropic.Anthropic and client.api_key == "ds-key"
    assert str(client.base_url).startswith(config.DEEPSEEK_BASE_URL)
    assert config.get_model() == "deepseek-flash"
    assert "DeepSeek" in errors.connection_summary() and "DEEPSEEK_API_KEY" in config.key_location()


def test_other_services_keep_their_priority_over_a_deepseek_key(deepseek_env):
    deepseek_env.setenv("DEEPSEEK_API_KEY", "ds-key")
    deepseek_env.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    assert config.active_provider() == "anthropic" and not config.uses_deepseek()
    assert config._get_client().api_key == "anthropic-key" and config.get_model() == "claude-sonnet-5"
    config.clear()
    deepseek_env.delenv("ANTHROPIC_API_KEY")
    deepseek_env.setenv("ANTHROPIC_FOUNDRY_ENDPOINT", FOUNDRY)
    assert config.active_provider() == "foundry"


def test_the_provider_setting_chooses_deepseek_over_the_others(deepseek_env):
    deepseek_env.setenv("DEEPSEEK_API_KEY", "ds-key")
    deepseek_env.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    deepseek_env.setenv("ANTHROPIC_FOUNDRY_ENDPOINT", FOUNDRY)
    deepseek_env.setenv("CODEAGENT_PROVIDER", "deepseek")
    assert config.active_provider() == "deepseek" and config.current_api_key() == "ds-key"


def test_a_key_given_to_configure_wins_over_deepseek(deepseek_env):
    deepseek_env.setenv("DEEPSEEK_API_KEY", "ds-key")
    config.configure(api_key="typed-key")
    assert config.active_provider() == "anthropic" and config.current_api_key() == "typed-key"


def test_a_base_url_on_deepseek_com_counts_as_deepseek(deepseek_env):
    deepseek_env.setenv("ANTHROPIC_API_KEY", "ds-key")
    deepseek_env.setenv("ANTHROPIC_BASE_URL", config.DEEPSEEK_BASE_URL)
    assert config.uses_deepseek() and config.active_provider() == "deepseek"
    assert str(config._get_client().base_url).startswith(config.DEEPSEEK_BASE_URL)
    assert config.get_model() == "claude-sonnet-5"                  # DeepSeek maps the name itself (to deepseek-flash)


def test_deepseek_gets_no_web_search_tool_and_no_cache_control(deepseek_env):
    from seedagent import loop, state
    state.tool_names = None
    assert any(t["name"] == "web_search" for t in loop.active_tools()) or config.WEB_SEARCH == "off"
    assert loop.caching_options() == {"cache_control": {"type": "ephemeral"}}
    deepseek_env.setenv("DEEPSEEK_API_KEY", "ds-key")
    assert all(t["name"] != "web_search" for t in loop.active_tools()) and loop.caching_options() == {}


def test_the_cache_lifetime_setting(deepseek_env):
    from seedagent import loop
    deepseek_env.delenv("AGENT_CACHE_TTL", raising=False)
    assert loop.caching_options() == {"cache_control": {"type": "ephemeral"}}
    deepseek_env.setenv("AGENT_CACHE_TTL", "1h")
    assert loop.caching_options() == {"cache_control": {"type": "ephemeral", "ttl": "1h"}}
    deepseek_env.setenv("AGENT_CACHE_TTL", "2h")
    with pytest.raises(config.SettingError, match="5m or 1h"):
        loop.caching_options()


def test_the_provider_setting_claude_never_uses_deepseek(deepseek_env):
    deepseek_env.setenv("DEEPSEEK_API_KEY", "ds-key")
    deepseek_env.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    for value in ("claude", "Claude", "anthropic"):                      # "anthropic" is accepted as the same
        deepseek_env.setenv("CODEAGENT_PROVIDER", value)
        config.clear()
        assert config.chosen_provider() == "claude"
        assert config.active_provider() == "anthropic" and config.current_api_key() == "anthropic-key" and not config.uses_deepseek()
    deepseek_env.delenv("ANTHROPIC_API_KEY")                              # only a DeepSeek key: the setting still wins
    config.clear()
    assert config.active_provider() is None and config.current_api_key() is None


def test_an_unknown_provider_setting_is_ignored_and_the_keys_decide(deepseek_env):
    deepseek_env.setenv("DEEPSEEK_API_KEY", "ds-key")
    deepseek_env.setenv("CODEAGENT_PROVIDER", "mistral")  # a brand name, not one of the accepted values
    assert config.chosen_provider() is None and config.active_provider() == "deepseek"


# --- An OpenAI-compatible provider: a different client, not the Anthropic one on a different base_url ------------------------

@pytest.fixture
def openai_env(env):
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEAGENT_PROVIDER"):
        env.delenv(name, raising=False)
    return env


def test_an_openai_compatible_key_and_url_alone_select_it(openai_env):
    from seedagent.providers.openai_compat import OpenAICompatClient
    openai_env.setenv("OPENAI_API_KEY", "oa-key")
    openai_env.setenv("OPENAI_BASE_URL", "https://api.mistral.ai/v1")
    openai_env.setenv("ANTHROPIC_MODEL", "mistral-small-latest")
    assert config.uses_openai_compat() and not config.uses_anthropic_api() and config.active_provider() == "openai"
    client = config._get_client()
    assert isinstance(client, OpenAICompatClient)
    assert "api.mistral.ai" in config.provider_label() and "OPENAI_API_KEY" in config.key_location()
    assert "api.mistral.ai" in errors.connection_summary() and config.get_model() == "mistral-small-latest"


def test_the_key_alone_does_nothing_without_a_base_url(openai_env):
    openai_env.setenv("OPENAI_API_KEY", "oa-key")
    assert not config.uses_openai_compat() and config.active_provider() is None


def test_other_services_keep_their_priority_over_an_openai_compatible_key(openai_env):
    openai_env.setenv("OPENAI_API_KEY", "oa-key")
    openai_env.setenv("OPENAI_BASE_URL", "https://api.mistral.ai/v1")
    openai_env.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    assert config.active_provider() == "anthropic" and not config.uses_openai_compat()
    config.clear()
    openai_env.delenv("ANTHROPIC_API_KEY")
    openai_env.setenv("DEEPSEEK_API_KEY", "ds-key")
    assert config.active_provider() == "deepseek" and not config.uses_openai_compat()


def test_the_provider_setting_chooses_openai_compat_over_the_others(openai_env):
    openai_env.setenv("OPENAI_API_KEY", "oa-key")
    openai_env.setenv("OPENAI_BASE_URL", "https://api.mistral.ai/v1")
    openai_env.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    openai_env.setenv("DEEPSEEK_API_KEY", "ds-key")
    openai_env.setenv("CODEAGENT_PROVIDER", "openai")
    openai_env.setenv("ANTHROPIC_MODEL", "mistral-small-latest")
    assert config.active_provider() == "openai" and config.current_api_key() == "oa-key"


def test_a_key_given_to_configure_wins_over_an_openai_compatible_key(openai_env):
    openai_env.setenv("OPENAI_API_KEY", "oa-key")
    openai_env.setenv("OPENAI_BASE_URL", "https://api.mistral.ai/v1")
    config.configure(api_key="typed-key")
    assert config.active_provider() == "anthropic" and config.current_api_key() == "typed-key"


def test_a_missing_model_setting_is_a_clear_error(openai_env):
    openai_env.setenv("OPENAI_API_KEY", "oa-key")
    openai_env.setenv("OPENAI_BASE_URL", "https://api.mistral.ai/v1")
    with pytest.raises(config.SettingError, match="ANTHROPIC_MODEL"):
        config.get_model()


def test_openai_compat_gets_no_web_search_tool_and_no_cache_control(openai_env):
    from seedagent import loop, state
    state.tool_names = None
    openai_env.setenv("OPENAI_API_KEY", "oa-key")
    openai_env.setenv("OPENAI_BASE_URL", "https://api.mistral.ai/v1")
    openai_env.setenv("ANTHROPIC_MODEL", "mistral-small-latest")
    assert all(t["name"] != "web_search" for t in loop.active_tools()) and loop.caching_options() == {}
