"""Application factory: wires settings, storage, the runner and the turn manager."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import FastAPI
from pydantic import ValidationError

from . import __version__
from .api import install_error_handlers, router
from .auth import BearerAuthMiddleware
from .chats.tools import ChatToolkitSource
from .config import EXIT_CONFIG, ConfigError, Settings, load_settings
from .logs import log_fields, setup_logging
from .mail.tools import MailToolkitSource
from .media.tools import MediaToolkitSource
from .runner import build_runner
from .runner.base import AgentRunner
from .store import Store
from .turns import TurnManager

if TYPE_CHECKING:
    from .semantic.search import MeaningSearch

logger = logging.getLogger(__name__)

SHUTDOWN_GRACE_S = 10.0


def create_app(
    settings: Settings,
    *,
    runner: AgentRunner | None = None,
    startup_warnings: Sequence[str] = (),
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        for warning in startup_warnings:
            logger.warning(warning)
        for path in (settings.data_dir, settings.workspace_dir, settings.claude_config_dir):
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
        store = await Store.open(settings.db_path)
        mail_source: MailToolkitSource | None = None
        chat_source: ChatToolkitSource | None = None
        media_source: MediaToolkitSource | None = None
        manager: TurnManager | None = None
        try:
            swept = await store.sweep_stale_streaming()
            active_runner = runner or build_runner(settings)
            cli_version = await active_runner.self_check()
            meaning = _meaning_search(settings)  # one for mail, chats and files
            mail_source = MailToolkitSource(
                settings.index_path, enabled=settings.mail == "auto", meaning=meaning
            )
            chat_source = ChatToolkitSource(
                settings.chat_index_path, enabled=settings.chats == "auto", meaning=meaning
            )
            media_source = MediaToolkitSource(
                settings.media_index_path,
                settings.media_previews_dir,
                large=settings.media_large_dir,
                enabled=settings.media == "auto",
                meaning=meaning,
            )
            manager = TurnManager(
                store=store,
                runner=active_runner,
                settings=settings,
                toolkit_source=mail_source,
                chat_source=chat_source,
                media_source=media_source,
            )
            manager.start()
            app.state.mail_source = mail_source
            app.state.chat_source = chat_source
            app.state.media_source = media_source
            app.state.settings = settings
            app.state.store = store
            app.state.runner = active_runner
            app.state.manager = manager
            app.state.cli_version = cli_version
            logger.info(
                "sift ready",
                extra=log_fields(
                    version=__version__,
                    revision=settings.revision,
                    runner=active_runner.name,
                    model=settings.model,
                    effort=settings.effort,
                    claude_auth=settings.claude_auth,
                    auth_guard="passed" if settings.runner == "claude" else "skipped (fake runner)",
                    cli_version=cli_version,
                    data_dir=str(settings.data_dir),
                    max_concurrent_turns=settings.max_concurrent_turns,
                    interrupted_on_startup=swept,
                    mail_tools="available" if mail_source() else "none yet",
                    chat_tools="available" if chat_source() else "none yet",
                    media_tools="available" if media_source() else "none yet",
                ),
            )
        except BaseException as exc:
            # Close everything, or a leftover thread keeps the process alive and systemd
            # never restarts it.
            if manager is not None:
                await manager.shutdown(grace=0)
            if mail_source is not None:
                mail_source.close()
            if chat_source is not None:
                chat_source.close()
            if media_source is not None:
                media_source.close()
            await store.close()
            if not isinstance(exc, Exception):
                raise
            # Logged here with type and frames only; the exception uvicorn prints says no more,
            # because its message could quote stored text.
            logger.error("startup failed", exc_info=exc)
            raise RuntimeError("SIFT could not start: see the 'startup failed' log line") from None
        try:
            yield
        finally:
            await manager.shutdown(grace=SHUTDOWN_GRACE_S)
            mail_source.close()
            chat_source.close()
            media_source.close()
            await store.close()
            logger.info("sift stopped")

    docs = settings.enable_docs
    app = FastAPI(
        title="SIFT agent",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs else None,
    )
    install_error_handlers(app)
    app.include_router(router)
    app.add_middleware(BearerAuthMiddleware, token=settings.api_token.get_secret_value())
    return app


def secrets_to_redact(settings: Settings) -> list[str]:
    return [
        settings.api_token.get_secret_value(),
        os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", ""),
        os.environ.get("ANTHROPIC_API_KEY", ""),
    ]


def format_config_error(exc: ConfigError | ValidationError) -> str:
    if isinstance(exc, ValidationError):
        problems = [
            f"SIFT_{'_'.join(str(part) for part in err['loc']).upper()}: {err['msg']}"
            for err in exc.errors(include_input=False, include_url=False)
        ]
        return "invalid settings: " + "; ".join(problems)
    return str(exc)


def create_app_from_env() -> FastAPI:
    """For `uvicorn sift_agent.main:app`. Exits with code 78 on bad configuration."""
    try:
        settings, warnings = load_settings()
    except (ConfigError, ValidationError) as exc:
        print(f"sift: configuration error: {format_config_error(exc)}", file=sys.stderr)
        raise SystemExit(EXIT_CONFIG) from None
    setup_logging(secrets=secrets_to_redact(settings))
    return create_app(settings, startup_warnings=warnings)


def _meaning_search(settings: Settings) -> MeaningSearch | None:
    """Search by meaning (semantic/), unless switched off with SIFT_EMBED=off."""
    if settings.embed == "off":
        return None
    from .semantic.client import EmbedClient
    from .semantic.search import MeaningSearch

    return MeaningSearch(settings.vectors_path, EmbedClient(settings.embed_socket))
