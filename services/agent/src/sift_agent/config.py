"""Settings, the subscription-auth guard, and the environment passed to the Claude CLI."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# EX_CONFIG. systemd uses RestartPreventExitStatus=78 so a bad config does not restart-loop.
EXIT_CONFIG = 78

# Credentials that outrank CLAUDE_CODE_OAUTH_TOKEN or swap the model provider. If any of
# these is present (even empty), requests could silently be billed somewhere other than
# the owner's Claude subscription, so subscription mode refuses to start.
SUBSCRIPTION_FORBIDDEN_ENV: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_IDENTITY_TOKEN",
    "ANTHROPIC_IDENTITY_TOKEN_FILE",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)

# In API-key mode these would outrank or replace ANTHROPIC_API_KEY.
API_KEY_FORBIDDEN_ENV: tuple[str, ...] = (
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)

# Managed settings can inject credentials (for example apiKeyHelper).
MANAGED_SETTINGS_PATHS: tuple[Path, ...] = (
    Path("/etc/claude-code/managed-settings.json"),
    Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
)

MIN_TOKEN_LENGTH = 32


class ConfigError(Exception):
    """The service must not start with this configuration."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SIFT_", extra="ignore")

    api_token: SecretStr
    data_dir: Path = Path("/var/lib/sift")
    # Where the mail index lives (default: data_dir). On the server /var/lib/sift-mail, the one
    # directory the web service shares with the sync job, which runs as another user.
    mail_dir: Path | None = None
    runner: Literal["claude", "fake"] = "claude"
    claude_auth: Literal["subscription", "api_key"] = "subscription"
    model: str = "claude-opus-5-5"
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    # Finding an event in a chat, reading around it and checking a few files takes 6 to 10.
    max_agent_steps: int = Field(default=20, ge=1, le=50)
    turn_timeout_s: float = Field(default=480, gt=0)
    max_concurrent_turns: int = Field(default=2, ge=1, le=16)
    max_turns_per_hour: int = Field(default=120, ge=1)
    turn_retention_s: float = Field(default=900, ge=0)
    max_message_chars: int = Field(default=32_000, ge=1)
    owner_name: str = ""
    enable_docs: bool = False
    revision: str | None = None
    fake_words_per_second: float = Field(default=30, gt=0)
    # "auto": give the agent the mail tools when a sync has created the index; "off": never.
    mail: Literal["auto", "off"] = "auto"
    # "on": the agent can propose calendar events, which the owner adds in the app.
    actions: Literal["on", "off"] = "on"
    # "auto": give the agent the chat tools once a chat has been imported; "off": never.
    chats: Literal["auto", "off"] = "auto"
    media: Literal["auto", "off"] = "auto"  # the media tools, once a file is indexed
    # Search by meaning (semantic/): "auto" uses the embedding service when it answers.
    embed: Literal["auto", "off"] = "auto"
    embed_socket: Path = Path("/run/sift-embed.sock")

    @field_validator("api_token")
    @classmethod
    def _token_is_long_enough(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_TOKEN_LENGTH:
            raise ValueError(f"SIFT_API_TOKEN must be at least {MIN_TOKEN_LENGTH} characters")
        return value

    @property
    def db_path(self) -> Path:
        return self.data_dir / "sift.db"

    @property
    def workspace_dir(self) -> Path:
        return self.data_dir / "workspace"

    @property
    def claude_config_dir(self) -> Path:
        return self.data_dir / "claude"

    @property
    def index_path(self) -> Path:
        return (self.mail_dir or self.data_dir) / "index.db"

    @property
    def chat_index_path(self) -> Path:
        """Imported chats: next to the mail index, written by the same user (sift-sync)."""
        return (self.mail_dir or self.data_dir) / "chats.db"

    @property
    def media_index_path(self) -> Path:
        return (self.mail_dir or self.data_dir) / "media.db"

    @property
    def media_previews_dir(self) -> Path:
        return (self.mail_dir or self.data_dir) / "media" / "previews"

    @property
    def media_large_dir(self) -> Path:
        """Large copies (photos and PDF pages, at most 1600 px), next to the previews."""
        return (self.mail_dir or self.data_dir) / "media" / "large"

    @property
    def vectors_path(self) -> Path:
        return (self.mail_dir or self.data_dir) / "vectors.db"


# Only the sync job and the connect command need these; the web service must not hold them.
SYNC_ONLY_SECRETS: tuple[str, ...] = (
    "SIFT_SECRETS_KEY",
    "SIFT_GMAIL_CLIENT_SECRET",
    # S3 access: the bucket holds the originals as they are, so the web service never gets it.
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
)


class SyncSettings(BaseSettings):
    """Settings for `python -m sift_agent sync | connect | disconnect`.

    On the server these come from /etc/sift/sync.env, which only the sift-sync service and
    the connect command load: the web service never sees the credential key or the OAuth
    client secrets.
    """

    model_config = SettingsConfigDict(env_prefix="SIFT_", extra="ignore")

    data_dir: Path = Path("/var/lib/sift")  # on the server: /var/lib/sift-sync (user sift-sync)
    mail_dir: Path | None = None  # see Settings.mail_dir
    secrets_key: SecretStr | None = None
    gmail_client_id: str = ""
    gmail_client_secret: SecretStr | None = None
    outlook_client_id: str = ""
    outlook_tenant: str = "consumers"
    icloud_imap_host: str = "imap.mail.me.com"
    icloud_imap_port: int = 993
    gmail_imap_host: str = "imap.gmail.com"
    gmail_imap_port: int = 993
    mail_backfill_days: int = Field(default=3650, ge=1)
    mail_body_max_chars: int = Field(default=20_000, ge=1_000)
    sync_max_seconds: float = Field(default=1500, gt=0)
    connect_port: int = Field(default=8765, ge=1024, le=65535)
    # Media originals: "s3" (SIFT_MEDIA_BUCKET, the instance role's access), "local"
    # (development) or "off" (previews and text only, no originals kept).
    media_store: Literal["off", "local", "s3"] = "off"
    media_bucket: str = ""
    media_prefix: str = "sift/"
    media_region: str = ""
    media_max_bytes: int = Field(default=100 * 1024 * 1024, ge=1024)
    # Search by meaning: the sync job embeds new email through the embedding service.
    embed: Literal["auto", "off"] = "auto"
    embed_socket: Path = Path("/run/sift-embed.sock")

    @property
    def index_path(self) -> Path:
        return (self.mail_dir or self.data_dir) / "index.db"

    @property
    def chat_index_path(self) -> Path:
        return (self.mail_dir or self.data_dir) / "chats.db"

    @property
    def media_index_path(self) -> Path:
        return (self.mail_dir or self.data_dir) / "media.db"

    @property
    def media_previews_dir(self) -> Path:
        return (self.mail_dir or self.data_dir) / "media" / "previews"

    @property
    def media_large_dir(self) -> Path:
        """Large copies (photos and PDF pages, at most 1600 px), next to the previews."""
        return (self.mail_dir or self.data_dir) / "media" / "large"

    @property
    def vectors_path(self) -> Path:
        return (self.mail_dir or self.data_dir) / "vectors.db"

    @property
    def media_objects_dir(self) -> Path:
        """Originals when SIFT_MEDIA_STORE=local (development): sync-only, like sync_dir."""
        return self.data_dir / "media-objects"

    @property
    def sync_dir(self) -> Path:
        """Sync-only files. On the server they belong to the sift-sync user, and the web
        service's unit cannot see the directory either."""
        return self.data_dir / "sync"

    @property
    def credentials_path(self) -> Path:
        return self.sync_dir / "credentials.enc"

    @property
    def sync_lock_path(self) -> Path:
        return self.sync_dir / "sync.lock"


def enforce_claude_auth_env(settings: Settings, environ: Mapping[str, str]) -> list[str]:
    """Refuse configurations that could bill the wrong account. Returns warnings."""
    if settings.claude_auth == "subscription":
        present = [name for name in SUBSCRIPTION_FORBIDDEN_ENV if name in environ]
        if present:
            raise ConfigError(
                "Subscription mode, but these variables are set: "
                + ", ".join(present)
                + ". They outrank CLAUDE_CODE_OAUTH_TOKEN and would bill another account."
                " Remove them (or set SIFT_CLAUDE_AUTH=api_key on purpose)."
            )
        if not environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip():
            raise ConfigError(
                "CLAUDE_CODE_OAUTH_TOKEN is missing. Run `claude setup-token` on a machine with"
                " a browser and put the token in the service environment."
            )
    else:
        present = [name for name in API_KEY_FORBIDDEN_ENV if name in environ]
        if present:
            raise ConfigError("API-key mode, but these variables are set: " + ", ".join(present))
        if not environ.get("ANTHROPIC_API_KEY", "").strip():
            raise ConfigError("SIFT_CLAUDE_AUTH=api_key requires ANTHROPIC_API_KEY.")
        if "CLAUDE_CODE_OAUTH_TOKEN" in environ:
            raise ConfigError("Remove CLAUDE_CODE_OAUTH_TOKEN in API-key mode.")

    return [
        f"Managed Claude Code settings found at {path}; they can override credentials."
        for path in MANAGED_SETTINGS_PATHS
        if path.exists()
    ]


def load_settings() -> tuple[Settings, list[str]]:
    """Load settings from the process environment and run the auth guard.

    Removes SIFT_API_TOKEN from the environment afterwards so the Claude CLI subprocess
    never inherits it. Raises ConfigError or pydantic.ValidationError on bad config.
    """
    settings = Settings()
    warnings: list[str] = []
    if settings.runner == "claude":
        warnings = enforce_claude_auth_env(settings, os.environ)
    os.environ.pop("SIFT_API_TOKEN", None)
    for name in SYNC_ONLY_SECRETS:
        if os.environ.pop(name, None) is not None:
            warnings.append(f"{name} is set for the web service; it belongs in /etc/sift/sync.env")
    return settings, warnings


def claude_env(settings: Settings) -> dict[str, str]:
    """Environment overlay for the Claude CLI subprocess (merged over the inherited env)."""
    return {
        "CLAUDE_CONFIG_DIR": str(settings.claude_config_dir),
        "CLAUDE_CODE_PROJECT_DIR_NAME": "sift",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
        "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
    }
