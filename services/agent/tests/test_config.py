from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from sift_agent.app import format_config_error
from sift_agent.config import (
    SUBSCRIPTION_FORBIDDEN_ENV,
    ConfigError,
    Settings,
    claude_env,
    enforce_claude_auth_env,
    load_settings,
)

from .conftest import TOKEN, make_settings

OAUTH = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-" + "y" * 40}


def test_subscription_mode_needs_oauth_token(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, runner="claude")
    with pytest.raises(ConfigError, match="CLAUDE_CODE_OAUTH_TOKEN is missing"):
        enforce_claude_auth_env(settings, {})
    # Passes with the token alone; any warnings depend on managed-settings files on the host.
    assert isinstance(enforce_claude_auth_env(settings, OAUTH), list)


@pytest.mark.parametrize("name", SUBSCRIPTION_FORBIDDEN_ENV)
def test_subscription_mode_refuses_credentials_that_outrank_oauth(
    tmp_path: Path, name: str
) -> None:
    settings = make_settings(tmp_path, runner="claude")
    # Even an empty value counts: the variable's presence alone can change routing.
    with pytest.raises(ConfigError, match=name):
        enforce_claude_auth_env(settings, {**OAUTH, name: ""})


def test_api_key_mode_is_the_reverse(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, runner="claude", claude_auth="api_key")
    with pytest.raises(ConfigError, match="requires ANTHROPIC_API_KEY"):
        enforce_claude_auth_env(settings, {})
    with pytest.raises(ConfigError, match="Remove CLAUDE_CODE_OAUTH_TOKEN"):
        enforce_claude_auth_env(settings, {"ANTHROPIC_API_KEY": "sk-ant-api03-x", **OAUTH})
    with pytest.raises(ConfigError, match="ANTHROPIC_AUTH_TOKEN"):
        enforce_claude_auth_env(
            settings, {"ANTHROPIC_API_KEY": "sk-ant-api03-x", "ANTHROPIC_AUTH_TOKEN": "t"}
        )
    enforce_claude_auth_env(settings, {"ANTHROPIC_API_KEY": "sk-ant-api03-x"})


def test_load_settings_removes_the_api_token_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIFT_API_TOKEN", TOKEN)
    monkeypatch.setenv("SIFT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SIFT_RUNNER", "claude")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH["CLAUDE_CODE_OAUTH_TOKEN"])
    settings, _ = load_settings()
    assert settings.api_token.get_secret_value() == TOKEN
    assert "SIFT_API_TOKEN" not in os.environ  # the CLI subprocess never inherits it


def test_the_web_service_drops_bucket_access_and_sync_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIFT_API_TOKEN", TOKEN)
    monkeypatch.setenv("SIFT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SIFT_RUNNER", "fake")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "SIFT_SECRETS_KEY"):
        monkeypatch.setenv(name, "x" * 40)

    _, warnings = load_settings()

    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "SIFT_SECRETS_KEY"):
        assert name not in os.environ
        assert any(name in w for w in warnings)
        assert not any("x" * 40 in w for w in warnings)


def test_load_settings_runs_the_guard_for_the_claude_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIFT_API_TOKEN", TOKEN)
    monkeypatch.setenv("SIFT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SIFT_RUNNER", "claude")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH["CLAUDE_CODE_OAUTH_TOKEN"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-should-not-be-here")
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        load_settings()


def test_short_token_is_rejected_without_echoing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIFT_API_TOKEN", "short-secret-value")
    with pytest.raises(ValidationError) as caught:
        Settings()
    message = format_config_error(caught.value)
    assert "SIFT_API_TOKEN" in message
    assert "short-secret-value" not in message


def test_claude_env_isolates_the_cli(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    env = claude_env(settings)
    assert env["CLAUDE_CONFIG_DIR"] == str(settings.data_dir / "claude")
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert not any(key.startswith("ANTHROPIC_") for key in env)
