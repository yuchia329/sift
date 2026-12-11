"""Runs one turn through the Claude Agent SDK (bundled `claude` CLI), locked down.

The agent gets no built-in tools, only the in-process mcp__sift__* tools of the turn's
toolkit (M2: read-only mail tools), each listed by name in the allowlist.

Lockdown layers (any one of them is enough to keep built-in tools out):
1. tools=[]               the CLI gets `--tools=` and loads no built-in tools
2. permission_mode        "dontAsk": anything not pre-approved is denied, never prompted
3. PreToolUse hook        denies every tool not in the allowlist (exact names)
4. cwd                    an empty, dedicated workspace directory
Settings isolation: setting_sources=[], strict_mcp_config=True, a dedicated CLAUDE_CONFIG_DIR.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import json
import logging
import os
import re
import shutil
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import claude_agent_sdk
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, ClaudeSDKError, HookMatcher

from .. import __version__
from ..config import Settings, claude_env
from ..logs import OperatorError, describe_exception
from .base import RunOutcome, RunRequest, RunSink
from .mapping import TurnMapper

logger = logging.getLogger(__name__)

INTERRUPT_GRACE_S = 10.0  # after Stop or timeout, how long the CLI gets to wind down
STARTUP_ALLOWANCE_S = 60.0  # CLI start and handshake, on top of the turn timeout
STDERR_LINES = 50
TRANSCRIPT_RETENTION_DAYS = 3650  # Claude Code deletes transcripts after 30 days by default
DENY_REASON = "This tool is not available in SIFT."
_SESSION_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")

HookFn = Callable[[Any, str | None, Any], Any]


def bundled_cli_path() -> Path:
    return Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"


def deny_unlisted_tools(allowed: Sequence[str]) -> HookFn:
    """PreToolUse hook: allow only tool names matching the allowlist patterns."""
    patterns = tuple(allowed)

    async def hook(input_data: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        name = str(input_data.get("tool_name", ""))
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns):
            return {}
        logger.warning("denied a tool call", extra={"fields": {"tool": name}})
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": DENY_REASON,
            }
        }

    return hook


class ClaudeRunner:
    name = "claude"

    def __init__(
        self,
        settings: Settings,
        *,
        allowed_tools: Sequence[str] = (),
        mcp_servers: Mapping[str, Any] | None = None,
        client_factory: Callable[..., Any] = ClaudeSDKClient,
    ) -> None:
        self._settings = settings
        self._allowed_tools = tuple(allowed_tools)
        self._mcp_servers = dict(mcp_servers or {})
        self._client_factory = client_factory

    def allowed_tools(self, req: RunRequest) -> tuple[str, ...]:
        toolkit_tools = req.toolkit.allowed_tools if req.toolkit else ()
        return (*self._allowed_tools, *toolkit_tools)

    def build_options(self, req: RunRequest, stderr: Callable[[str], None]) -> ClaudeAgentOptions:
        allowed = self.allowed_tools(req)
        servers = dict(self._mcp_servers)
        if req.toolkit is not None:
            servers.update(req.toolkit.mcp_servers(req.client_tz))
        return ClaudeAgentOptions(
            model=req.model,
            effort=req.effort,  # type: ignore[arg-type]
            system_prompt=req.system_prompt,
            tools=[],
            allowed_tools=list(allowed),
            mcp_servers=servers,
            strict_mcp_config=True,
            permission_mode="dontAsk",
            setting_sources=[],
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[deny_unlisted_tools(allowed)])]},
            cwd=str(self._settings.workspace_dir),
            resume=req.resume_session_id,
            include_partial_messages=True,
            max_turns=req.max_agent_steps,
            env=claude_env(self._settings),
            stderr=stderr,
            settings=json.dumps({"cleanupPeriodDays": TRANSCRIPT_RETENTION_DAYS}),
            client_app=f"sift-agent/{__version__}",
        )

    async def self_check(self) -> str | None:
        """Run `claude --version` with the service's environment. Uses no quota."""
        cli = bundled_cli_path()
        if not cli.exists():
            raise OperatorError(f"bundled Claude CLI not found at {cli}")
        process = await asyncio.create_subprocess_exec(
            str(cli),
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self._settings.workspace_dir,
            env={**os.environ, **claude_env(self._settings)},
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
        except TimeoutError:
            process.kill()
            raise OperatorError("`claude --version` did not finish within 60 s") from None
        if process.returncode != 0:
            raise OperatorError(
                f"`claude --version` exited with {process.returncode}: "
                + stderr.decode(errors="replace").strip()[-500:]
            )
        output = stdout.decode(errors="replace").strip()
        return output.split()[0] if output else None

    async def run(self, req: RunRequest, sink: RunSink, cancel: asyncio.Event) -> RunOutcome:
        stderr_lines: deque[str] = deque(maxlen=STDERR_LINES)
        mapper = TurnMapper(sink, describe_tool=req.toolkit.describe if req.toolkit else None)
        options = self.build_options(req, stderr_lines.append)
        loop = asyncio.get_running_loop()
        stopper = _Stopper()
        hard_timeout = False
        failure: BaseException | None = None
        # The soft timeout (req.timeout_s) interrupts the run cleanly; this hard limit only
        # catches a CLI that hangs while starting or ignores the interrupt.
        hard_limit = req.timeout_s + STARTUP_ALLOWANCE_S + INTERRUPT_GRACE_S
        try:
            async with asyncio.timeout(hard_limit) as deadline:
                async with self._client_factory(options=options) as client:
                    if not cancel.is_set():
                        await client.query(req.prompt)
                        watcher = asyncio.create_task(
                            stopper.watch(client, cancel, req.timeout_s, deadline, loop)
                        )
                        try:
                            # Never break out of this loop: it ends after the ResultMessage.
                            async for message in client.receive_response():
                                mapper.feed(message)
                        finally:
                            watcher.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await watcher
        except TimeoutError:
            hard_timeout = True
        except ClaudeSDKError as exc:
            failure = exc
        except Exception as exc:  # anything else from the SDK; keep the server alive
            failure = exc
            logger.exception("unexpected error from the Agent SDK")

        outcome = mapper.outcome(
            cancelled=cancel.is_set(),
            timed_out=stopper.timed_out or hard_timeout,
            exception=failure,
            stderr_tail="\n".join(stderr_lines),
        )
        if outcome.status == "failed":
            logger.warning(
                "claude run failed",
                extra={
                    "fields": {
                        "error_code": outcome.error.code.value if outcome.error else None,
                        # type and frames only: an SDK error can quote a stream line,
                        # which may hold email text from a tool result
                        "exception": describe_exception(failure) if failure else None,
                        "api_error_status": mapper.result.api_error_status
                        if mapper.result
                        else None,
                        "stderr_tail": "\n".join(list(stderr_lines)[-10:]),
                    }
                },
            )
        return outcome

    def session_exists(self, session_id: str) -> bool:
        return bool(self._transcripts(session_id))

    def delete_session_files(self, session_id: str) -> None:
        for path in self._transcripts(session_id):
            path.unlink(missing_ok=True)
            sibling = path.with_suffix("")  # per-session folder (tool results, subagents)
            if sibling.is_dir():
                shutil.rmtree(sibling, ignore_errors=True)

    def _transcripts(self, session_id: str) -> list[Path]:
        if not _SESSION_ID.fullmatch(session_id):
            return []
        projects = self._settings.claude_config_dir / "projects"
        return sorted(projects.glob(f"*/{session_id}.jsonl"))


class _Stopper:
    """Interrupts the run when the user cancels or the soft timeout passes."""

    def __init__(self) -> None:
        self.timed_out = False

    async def watch(
        self,
        client: Any,
        cancel: asyncio.Event,
        timeout_s: float,
        deadline: asyncio.Timeout,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        try:
            await asyncio.wait_for(cancel.wait(), timeout=timeout_s)
        except TimeoutError:
            self.timed_out = True
        # Bound how long the interrupted run may take to wind down.
        grace_end = loop.time() + INTERRUPT_GRACE_S
        when = deadline.when()
        if when is None or grace_end < when:
            deadline.reschedule(grace_end)
        try:
            await client.interrupt()
        except Exception:
            logger.warning("interrupt failed", exc_info=True)
