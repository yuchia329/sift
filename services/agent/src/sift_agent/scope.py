"""Where one message may look: the places the owner limited it to, enforced by the tools.

A place is one mailbox (`mail:gmail`), one chat app (`chat:line`) or the owner's photo
library (`photos:icloud`). The app lists them
(`GET /v1/places`) and may send some with a message (`scope.places`); the mail, chat and
media tools then search, count and read only those, and refuse the others with a message
that says so. A message without a scope may look everywhere. The scope never changes the
tool list or the system prompt (both stay cacheable): it reaches the agent as one line of
the message's <context> block, and the tools enforce it whatever the agent does.

Every search and count reports the places it covered (`on_searched`), so the app can show
where a reply looked ("Searched Gmail, LINE") and offer to search again somewhere else.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from .chats.model import APP_NAMES, count_words

if TYPE_CHECKING:
    from .chats.tools import ChatTools
    from .mail.tools import MailTools
    from .media.tools import MediaTools

PlaceKind = Literal["mail", "chat", "photos"]
PLACE_ID = re.compile(r"^(mail|chat|photos):([a-z][a-z0-9-]{0,23})$")
PHOTOS_PLACE = "photos:icloud"
MAX_PLACES = 32

# A search or count covered these places (ids like mail:gmail).
Searched = Callable[[Sequence[str]], None]


@dataclass(frozen=True, slots=True)
class Place:
    id: str  # mail:gmail, chat:line
    kind: PlaceKind
    name: str  # Gmail, LINE
    detail: str | None  # the mailbox's address, or "12 chats"
    items: int  # emails, or chat messages


@dataclass(frozen=True, slots=True)
class Scope:
    """The places one message may look in. None: no limit on that kind; an empty set: none
    of that kind."""

    mailboxes: frozenset[str] | None = None
    chat_apps: frozenset[str] | None = None
    photos: bool | None = None  # the photo library; None: no limit

    @classmethod
    def of(cls, place_ids: Iterable[str] | None) -> Scope:
        """From place ids; None (no scope sent) is everywhere. Ids must be valid."""
        if place_ids is None:
            return EVERYWHERE
        mailboxes: set[str] = set()
        apps: set[str] = set()
        photos = False
        for place_id in place_ids:
            match = PLACE_ID.match(place_id)
            if match is None:
                raise ValueError(f"not a place id: {place_id!r}")
            if match.group(1) == "photos":
                photos = True
            else:
                (mailboxes if match.group(1) == "mail" else apps).add(match.group(2))
        return cls(frozenset(mailboxes), frozenset(apps), photos)

    @property
    def limited(self) -> bool:
        return self.mailboxes is not None or self.chat_apps is not None or self.photos is not None

    @property
    def place_ids(self) -> list[str]:
        return (
            [f"mail:{m}" for m in sorted(self.mailboxes or ())]
            + [f"chat:{a}" for a in sorted(self.chat_apps or ())]
            + ([PHOTOS_PLACE] if self.photos else [])
        )

    @property
    def no_photos(self) -> bool:
        return self.photos is False

    def mailbox_ok(self, account_id: str) -> bool:
        return self.mailboxes is None or account_id in self.mailboxes

    def app_ok(self, app: str) -> bool:
        return self.chat_apps is None or app in self.chat_apps

    @property
    def no_mail(self) -> bool:
        return self.mailboxes is not None and not self.mailboxes

    @property
    def no_chats(self) -> bool:
        return self.chat_apps is not None and not self.chat_apps

    def mail_accounts(self) -> tuple[str, ...] | None:
        """The mailboxes a mail query is limited to; None: all."""
        return None if self.mailboxes is None else tuple(sorted(self.mailboxes))

    def apps(self) -> tuple[str, ...] | None:
        """The chat apps a chat query is limited to; None: all."""
        return None if self.chat_apps is None else tuple(sorted(self.chat_apps))


EVERYWHERE = Scope()


def list_places(
    mail: MailTools | None,
    chats: ChatTools | None,
    *,
    counts: bool = True,
    media: MediaTools | None = None,
) -> list[Place]:
    """Every place there is to search: the connected mailboxes, then the chat apps with
    imported chats (most chats first), then the photo library once photos are collected.
    Without `counts`, the mailboxes come without their address and size, which is cheaper
    (each turn needs only the names)."""
    places: list[Place] = []
    if mail is not None and not counts:
        for account_id, name in mail.account_names().items():
            places.append(Place(f"mail:{account_id}", "mail", name or account_id, None, 0))
    elif mail is not None:
        for account in mail.overview():
            places.append(
                Place(
                    id=f"mail:{account.id}",
                    kind="mail",
                    name=account.display_name or account.id,
                    detail=account.address,
                    items=account.messages,
                )
            )
    if chats is not None:
        counts: dict[str, tuple[int, int, int]] = {}
        for chat in chats.overview():
            n, histories, messages = counts.get(chat.app, (0, 0, 0))
            counts[chat.app] = (
                n + (not chat.history),
                histories + chat.history,
                messages + chat.messages,
            )
        for app, (n, histories, messages) in sorted(
            counts.items(), key=lambda item: -(item[1][0] + item[1][1])
        ):
            places.append(
                Place(
                    id=f"chat:{app}",
                    kind="chat",
                    name=APP_NAMES.get(app, app),
                    detail=count_words(n, histories),
                    items=messages,
                )
            )
    if media is not None:
        library = media.photo_count()
        if library:
            detail = f"{library:,} photos and videos"
            places.append(Place(PHOTOS_PLACE, "photos", "Photos", detail, library))
    return places


def place_name(place_id: str, known: dict[str, Place]) -> str:
    place = known.get(place_id)
    if place is not None:
        return place.name
    kind, _, name = place_id.partition(":")
    return APP_NAMES.get(name, name) if kind == "chat" else name


def context_line(scope: Scope, known: dict[str, Place]) -> str | None:
    """The <context> line that tells the agent where this message may look."""
    if not scope.limited:
        return None
    parts = []
    for place_id in scope.place_ids:
        kind = {"mail": "mailbox", "chat": "chat app"}.get(place_id.partition(":")[0], "library")
        parts.append(f"{place_name(place_id, known)} ({kind})")
    return "search_only: " + ", ".join(parts)


@dataclass(frozen=True, slots=True)
class TurnScope:
    """What the tools of one turn need: the scope, the places there are (for their names and
    for which places a search covered), and where to report the places searched."""

    scope: Scope = EVERYWHERE
    known: Mapping[str, Place] = field(default_factory=dict)
    on_searched: Searched | None = None

    def refusal(self, what: str) -> str:
        """A tool's answer when the agent asks for a place outside the scope."""
        names = ", ".join(place_name(p, self.known) for p in self.scope.place_ids)
        return (
            f"The user limited this message to {names or 'no place'}, so {what} cannot be"
            " searched or read now. Work with those places; if they have nothing, say so and"
            " offer to search everywhere."
        )

    def mail_searched(self, account: str | None = None) -> None:
        """A mail search or count ran, in one mailbox or in every mailbox it may see."""
        if account is not None:
            self._report([f"mail:{account}"])
        else:
            self._report(
                [
                    p.id
                    for p in self.known.values()
                    if p.kind == "mail" and self.scope.mailbox_ok(p.id[5:])
                ]
            )

    def chats_searched(self, apps: Iterable[str] | None = None) -> None:
        """A chat search or count ran, in these apps or in every app it may see."""
        if apps is not None:
            self._report([f"chat:{app}" for app in sorted(set(apps)) if self.scope.app_ok(app)])
        else:
            self._report(
                [
                    p.id
                    for p in self.known.values()
                    if p.kind == "chat" and self.scope.app_ok(p.id[5:])
                ]
            )

    def photos_searched(self) -> None:
        """A search covered the owner's photo library."""
        if not self.scope.no_photos and PHOTOS_PLACE in self.known:
            self._report([PHOTOS_PLACE])

    def _report(self, place_ids: list[str]) -> None:
        if self.on_searched is not None and place_ids:
            self.on_searched(place_ids)


OPEN = TurnScope()
