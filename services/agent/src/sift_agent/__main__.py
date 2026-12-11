"""Command line: `python -m sift_agent serve | check | smoke`, plus the mail and chat commands.

Mail and maintenance commands (connect, sync, backup, ...) live in mailcli.py; the chat
import commands in chatcli.py.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from pydantic import ValidationError

from .config import EXIT_CONFIG, ConfigError, Settings, load_settings
from .logs import setup_logging


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sift_agent", description="SIFT agent backend")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the HTTP server (exactly one worker)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8484)
    commands.add_parser("check", help="check the configuration and the Claude CLI (no quota)")
    commands.add_parser(
        "smoke", help="run one tiny real turn and verify the agent has no tools (uses quota)"
    )
    embed = commands.add_parser(
        "embed-serve", help="run the embedding service for search by meaning (no LLM)"
    )
    embed.add_argument(
        "--path", type=Path, help="listen on this socket (default: the one systemd passes)"
    )
    fetch = commands.add_parser(
        "embed-fetch", help="download the embedding model into DIR (checked by SHA-256)"
    )
    fetch.add_argument("dir", type=Path)
    from . import chatcli, mailcli

    mailcli.add_commands(commands)
    chatcli.add_commands(commands)
    args = parser.parse_args(argv)
    if args.command in mailcli.COMMANDS:
        return mailcli.run(args)
    if args.command in chatcli.COMMANDS:
        return chatcli.run(args)
    if args.command == "embed-serve":
        return _embed_serve(args.path)
    if args.command == "embed-fetch":
        from .semantic.model import ModelUnavailable, fetch

        try:
            changed = fetch(args.dir, progress=lambda line: print(line, file=sys.stderr))
        except (ModelUnavailable, OSError) as exc:
            print(f"sift: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:  # network
            print(f"sift: download failed ({type(exc).__name__})", file=sys.stderr)
            return 1
        print(f"embedding model {'downloaded' if changed else 'up to date'} in {args.dir}")
        return 0

    from .app import format_config_error, secrets_to_redact

    try:
        settings, warnings = load_settings()
    except (ConfigError, ValidationError) as exc:
        print(f"sift: configuration error: {format_config_error(exc)}", file=sys.stderr)
        return EXIT_CONFIG
    setup_logging(secrets=secrets_to_redact(settings))

    if args.command == "serve":
        return _serve(settings, warnings, args.host, args.port)
    if args.command == "check":
        return asyncio.run(_check(settings, warnings))
    return asyncio.run(_smoke(settings))


def _embed_serve(path: Path | None) -> int:
    """sift-embed.service. Settings from the environment: SIFT_EMBED_MODEL_DIR (the model
    files, fetched by deploy) and SIFT_EMBED_IDLE_S (exit after this long without requests;
    systemd starts the service again on the next connection)."""
    import os

    from .semantic.model import ModelUnavailable, OnnxEmbedder
    from .semantic.service import listen_socket, serve

    setup_logging(secrets=[])
    model_dir = Path(os.environ.get("SIFT_EMBED_MODEL_DIR", "/opt/sift/models/bge-m3"))
    idle_s = float(os.environ.get("SIFT_EMBED_IDLE_S", "1800"))
    sock = listen_socket()
    if sock is None and path is None:
        print("sift: embed-serve needs --path or a socket from systemd", file=sys.stderr)
        return 2
    try:
        embedder = OnnxEmbedder(model_dir, threads=1)
    except ModelUnavailable as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    serve(embedder, sock=sock, path=path, idle_s=idle_s)
    return 0


def _serve(settings: Settings, warnings: list[str], host: str, port: int) -> int:
    import uvicorn

    from .app import create_app

    uvicorn.run(
        create_app(settings, startup_warnings=warnings),
        host=host,
        port=port,
        workers=1,  # turn state lives in memory
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        timeout_graceful_shutdown=15,
        server_header=False,
        log_config=None,  # keep the JSON logging set up above
    )
    return 0


async def _check(settings: Settings, warnings: list[str]) -> int:
    from .runner import build_runner

    settings.workspace_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    settings.claude_config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    runner = build_runner(settings)
    try:
        cli_version = await runner.self_check()
    except Exception as exc:
        print(f"sift: Claude CLI check failed: {exc}", file=sys.stderr)
        return 1
    summary = {
        "runner": settings.runner,
        "claude_auth": settings.claude_auth,
        "model": settings.model,
        "effort": settings.effort,
        "cli_version": cli_version,
        "data_dir": str(settings.data_dir),
        "warnings": warnings,
    }
    print(json.dumps(summary, indent=2))
    return 0


async def _smoke(settings: Settings) -> int:
    """One real turn: "pong", no tools, billed to the subscription (apiKeySource none)."""
    from .prompting import system_prompt
    from .runner.base import RateLimitSnapshot, RunRequest
    from .runner.claude import ClaudeRunner

    if settings.runner != "claude":
        print("sift: smoke needs SIFT_RUNNER=claude", file=sys.stderr)
        return 1
    settings.workspace_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    settings.claude_config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    class Sink:
        def __init__(self) -> None:
            self.deltas: list[str] = []

        def on_session(self, session_id: str) -> None:
            pass

        def on_status(self, phase: str, detail: str | None = None) -> None:
            pass

        def on_text(self, delta: str) -> None:
            self.deltas.append(delta)

        def on_rate_limit(self, snapshot: RateLimitSnapshot) -> None:
            pass

    runner = ClaudeRunner(settings)
    sink = Sink()
    request = RunRequest(
        prompt="Reply with exactly the word: pong",
        user_text="Reply with exactly the word: pong",
        system_prompt=system_prompt(settings.owner_name),
        resume_session_id=None,
        model=settings.model,
        effort="low",
        max_agent_steps=1,
        timeout_s=120,
    )
    outcome = await runner.run(request, sink, asyncio.Event())
    if outcome.session_id:
        runner.delete_session_files(outcome.session_id)
    diagnostics = outcome.diagnostics
    checks = {
        "completed": outcome.status == "completed",
        "replied_pong": "pong" in outcome.text.lower(),
        "streamed": len(sink.deltas) >= 1,
        "no_tools": diagnostics is not None and diagnostics.tools == (),
        "billing_source_ok": diagnostics is not None
        and (
            diagnostics.api_key_source == "none"
            if settings.claude_auth == "subscription"
            else diagnostics.api_key_source not in (None, "none")
        ),
    }
    report = {
        "checks": checks,
        "error": outcome.error.code.value if outcome.error else None,
        "tools": list(diagnostics.tools) if diagnostics and diagnostics.tools is not None else None,
        "api_key_source": diagnostics.api_key_source if diagnostics else None,
        "model": diagnostics.model if diagnostics else None,
        "cli_version": diagnostics.cli_version if diagnostics else None,
        "duration_ms": outcome.duration_ms,
    }
    print(json.dumps(report, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
