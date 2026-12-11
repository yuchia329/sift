"""The tools of one turn: the mail tools (once a mailbox is connected), the chat tools (once
a chat is imported), the media tools (once a file is indexed) and the action tools (unless
switched off).

Both live in the one in-process MCP server named `sift`, so every tool is `mcp__sift__*`,
and each is allowlisted by its exact name. The emails the mail tools show the agent are
reported to the turn (`on_source`), which lists them under the reply, and so are the files
the agent shows the owner with show_media (`on_media`). With the media tools present,
read_chat and get_email also give the ids of the files in a conversation or email.

The owner may limit a message to some places (scope.py): the tools then search and read
only those, the message's <context> block names them, and every search reports the places
it covered (`on_searched`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from claude_agent_sdk import create_sdk_mcp_server

from . import __version__
from .actions import ACTION_TOOLS, PREFIX, SERVER_NAME, ActionTools, zone
from .chats.tools import ALLOWED_TOOLS as CHAT_TOOLS
from .chats.tools import ChatTools
from .mail.tools import MailTools, SourceSeen
from .media.tools import ALLOWED_TOOLS as MEDIA_TOOLS
from .media.tools import MediaShown, MediaTools
from .scope import EVERYWHERE, Place, Scope, Searched, TurnScope, context_line

NO_MAIL = (
    "- No mailbox is connected yet, so you cannot read email. You have no access to files,"
    " photos, contacts or the web either: if a request needs one of these, say so plainly"
    " instead of guessing."
)
NO_OTHER_TOOLS = (
    "- You have no other tools: no files, photos, contacts or web. If a request needs one"
    " of these, say so plainly instead of guessing."
)
NO_MAIL_WITH_CHATS = "- No mailbox is connected yet, so you cannot read email."
SCOPE_NOTE = (
    "- When the <context> block has a search_only line, the user limited this message to"
    " those mailboxes and chat apps: the tools refuse the others. If those places have"
    " nothing, say so and offer to search everywhere. A question asked again with"
    " search_only wants a fresh search there, not the earlier answer repeated. Without the"
    " line, every place is open again."
)
NO_OTHER_TOOLS_WITH_MEDIA = (
    "- You have no other tools: no contacts, no photo library beyond the indexed files, no"
    " web. If a request needs one of these, say so plainly instead of guessing."
)


class TurnToolkit:
    """Implements the runners' Toolkit protocol for one turn."""

    def __init__(
        self,
        mail: MailTools | None,
        actions: ActionTools | None,
        *,
        on_source: SourceSeen | None = None,
        chats: ChatTools | None = None,
        media: MediaTools | None = None,
        on_media: MediaShown | None = None,
        scope: Scope = EVERYWHERE,
        places: Sequence[Place] = (),
        chats_in_scope: frozenset[str] | None = None,
        on_searched: Searched | None = None,
    ) -> None:
        """`places`: every mailbox and chat app there is (scope.list_places), for their names
        and for which ones a search covered; `chats_in_scope`: the ids of the chats in the
        scope's apps (None: no limit on chats)."""
        self._mail = mail
        self._actions = actions
        self._chats = chats
        self._media = media
        self._on_source = on_source
        self._on_media = on_media
        self._scope = TurnScope(scope, {place.id: place for place in places}, on_searched)
        self._chats_in_scope = chats_in_scope
        self.allowed_tools: tuple[str, ...] = (
            *(mail.allowed_tools if mail is not None else ()),
            *(chats.allowed_tools if chats is not None else ()),
            *(media.allowed_tools if media is not None else ()),
            *(actions.allowed_tools if actions is not None else ()),
        )

    @property
    def mail(self) -> MailTools | None:
        return self._mail

    def context_line(self) -> str | None:
        """The <context> line naming the places this message is limited to, if any."""
        if self._mail is None and self._chats is None and self._media is None:
            return None
        return context_line(self._scope.scope, dict(self._scope.known))

    def mcp_servers(self, tz_name: str) -> dict[str, Any]:
        tz = zone(tz_name)
        media = self._media
        scope = self._scope
        tools = [
            *(
                self._mail.build(
                    tz,
                    on_source=self._on_source,
                    files=media.email_files if media else None,
                    scope=scope,
                )
                if self._mail
                else []
            ),
            *(
                self._chats.build(tz, files=media.chat_files if media else None, scope=scope)
                if self._chats
                else []
            ),
            *(
                media.build(
                    tz, on_show=self._on_media, scope=scope, chats_in_scope=self._chats_in_scope
                )
                if media
                else []
            ),
            *(self._actions.build(tz) if self._actions else []),
        ]
        return {SERVER_NAME: create_sdk_mcp_server(SERVER_NAME, __version__, tools)}

    def describe(self, name: str, args: dict[str, Any] | None) -> str:
        if self._actions is not None and _full(name) in ACTION_TOOLS:
            return self._actions.describe(name, args)
        if self._chats is not None and _full(name) in CHAT_TOOLS:
            return self._chats.describe(name, args)
        if self._media is not None and _full(name) in MEDIA_TOOLS:
            return self._media.describe(name, args)
        if self._mail is not None:
            return self._mail.describe(name, args)
        return "Using a tool"

    def prompt_section(self) -> str:
        parts = [self._mail.prompt_section()] if self._mail is not None else []
        if self._chats is not None:
            parts.append(self._chats.prompt_section())
        if self._media is not None:
            parts.append(self._media.prompt_section())
        if self._actions is not None:
            parts.append(self._actions.prompt_section())
        if self._mail is None and self._chats is None and self._media is None:
            parts.append(NO_MAIL)
        else:
            if self._mail is None:
                parts.append(NO_MAIL_WITH_CHATS)
            parts.append(SCOPE_NOTE)
            parts.append(NO_OTHER_TOOLS_WITH_MEDIA if self._media else NO_OTHER_TOOLS)
        return "\n".join(parts)

    async def call(self, name: str, args: dict[str, Any], tz_name: str = "UTC") -> str:
        """Run one tool directly (the fake runner uses this)."""
        if self._actions is not None and _full(name) in ACTION_TOOLS:
            return await self._actions.call(name, args, tz_name)
        media = self._media
        if self._chats is not None and _full(name) in CHAT_TOOLS:
            return await self._chats.call(
                name, args, tz_name, files=media.chat_files if media else None, scope=self._scope
            )
        if media is not None and _full(name) in MEDIA_TOOLS:
            result = await media.call(
                name,
                args,
                tz_name,
                on_show=self._on_media,
                scope=self._scope,
                chats_in_scope=self._chats_in_scope,
            )
            return "\n".join(
                part.get("text", "") if part.get("type") == "text" else "[preview image]"
                for part in result.get("content", [])
            )
        if self._mail is None:
            raise KeyError(name)
        return await self._mail.call(
            name.removeprefix(PREFIX),
            args,
            tz_name,
            on_source=self._on_source,
            files=media.email_files if media else None,
            scope=self._scope,
        )


def _full(name: str) -> str:
    return name if name.startswith(PREFIX) else PREFIX + name
