"""Mail integrations: Gmail (Gmail API, or IMAP with an app password: gmail-imap), Outlook
(Microsoft Graph), iCloud Mail (IMAP).

Each provider module exports:
    ACCOUNT_ID: str      the integration's name ("gmail") and its default mailbox name
    DISPLAY_NAME: str
    def build(ctx, *, account=ACCOUNT_ID) -> MailConnector
                         only called when credentials are stored for `account`
    async def connect(ctx, io, *, account=ACCOUNT_ID) -> str
                         interactive sign-in; stores credentials under `account` (with
                         "integration": ACCOUNT_ID); returns the mailbox address

A mailbox ("account") has its own name, so one integration can hold several: `outlook`
and `hotmail` can both be Outlook.com mailboxes. The name is the index's account id and
the SecretStore name suffix. Sign-ins stored before names existed have no "integration"
field: their name is the integration's own name.
"""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass
from types import ModuleType

import httpx

from ..config import SyncSettings
from .base import MailConnector
from .secrets import SecretStore

# Integration names, as in `make connect-<name>`; a hyphen is an underscore in the module name.
PROVIDERS: tuple[str, ...] = ("gmail", "outlook", "icloud", "gmail-imap")
# Lowercase so it is safe in a shell command, a log line and an email key ("hotmail:<id>").
ACCOUNT_NAME = re.compile(r"[a-z][a-z0-9-]{0,23}")


@dataclass(slots=True)
class ConnectorContext:
    settings: SyncSettings
    secrets: SecretStore
    http: httpx.AsyncClient


def secret_name(account_id: str) -> str:
    return f"account:{account_id}"


def check_account_name(name: str, integration: str | None = None) -> str:
    """The name, or ValueError with a message for the owner."""
    if not ACCOUNT_NAME.fullmatch(name):
        raise ValueError(
            f"{name!r} is not a valid mailbox name: use 1-24 lowercase letters, digits or"
            " hyphens, starting with a letter (for example: hotmail, work-gmail)."
        )
    if name in PROVIDERS and integration is not None and name != integration:
        raise ValueError(f"{name!r} is reserved for the {name} integration; pick another name.")
    return name


def provider_module(name: str) -> ModuleType:
    if name not in PROVIDERS:
        raise KeyError(f"unknown integration {name!r}; choose one of {', '.join(PROVIDERS)}")
    return importlib.import_module(f"{__name__}.{name.replace('-', '_')}")


def integration_of(secrets: SecretStore, account: str) -> str | None:
    """Which integration a stored sign-in belongs to (None: no sign-in under that name)."""
    record = secrets.get(secret_name(account))
    if record is None:
        return None
    integration = record.get("integration")
    if integration in PROVIDERS:
        return str(integration)
    return account if account in PROVIDERS else None


def display_name(base: str, integration: str, account: str) -> str:
    """The integration's name for its default mailbox, "Outlook (hotmail)" for a named one."""
    return base if account == integration else f"{base} ({account})"


def reconnect_hint(integration: str, account: str) -> str:
    named = "" if account == integration else f" NAME={account}"
    return f"Run `make connect-{integration}{named}` again."


def connected(secrets: SecretStore) -> list[str]:
    """Mailbox names with a stored sign-in: default names first, then the others by name."""
    prefix = secret_name("")
    names = [n[len(prefix) :] for n in secrets.names() if n.startswith(prefix)]
    usable = [n for n in names if ACCOUNT_NAME.fullmatch(n) and integration_of(secrets, n)]
    return [p for p in PROVIDERS if p in usable] + sorted(n for n in usable if n not in PROVIDERS)


def connector_names(secrets: SecretStore, only: str | None = None) -> list[str]:
    """The mailboxes to sync: every connected one, or just `only` if it is connected."""
    if only is not None:
        return [only] if integration_of(secrets, only) is not None else []
    return connected(secrets)


def account_module(secrets: SecretStore, account: str) -> ModuleType:
    """The integration module for a mailbox name (its stored sign-in says which)."""
    integration = integration_of(secrets, account)
    if integration is None:
        if account not in PROVIDERS:
            raise KeyError(f"no mailbox named {account!r} is connected")
        integration = account
    return provider_module(integration)


def build_connector(ctx: ConnectorContext, name: str) -> MailConnector:
    """May raise SyncError (for example a missing OAuth client id)."""
    return account_module(ctx.secrets, name).build(ctx, account=name)


def build_connectors(ctx: ConnectorContext, only: str | None = None) -> list[MailConnector]:
    return [build_connector(ctx, name) for name in connector_names(ctx.secrets, only)]
