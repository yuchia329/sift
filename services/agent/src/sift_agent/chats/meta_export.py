"""Instagram, Facebook and Threads from Meta's data download ("Download your information" in
Accounts Center, format JSON), read on the owner's Mac by `make collect-meta`.

Meta has no API for a person's own messages, likes or saves, but its download holds them:

- Direct messages (Instagram) and Messenger chats (Facebook): each thread under
  messages/inbox, messages/archived_threads or messages/e2ee_cutover becomes a chat (app
  instagram or messenger), with its photos, videos, voice messages and files. A post shared
  in a message becomes text: "[shared a post by NAME] caption (instagram.com/p/CODE)": a
  post's link without scheme or query (`_post_link`), any other link's domain when it leads
  off Meta. Message requests and filtered threads (mostly strangers and spam) are left
  out.
- The owner's own activity, as one history per app ("Instagram activity", "Facebook
  activity", "Threads activity"; model.py): posts and comments they liked, posts and links
  they saved, accounts and pages they follow, their own posts (with their photos), replies
  and comments, posts they reposted, their searches, the videos and posts Instagram says they
  watched or viewed, links they opened, groups and events, and the topics Meta links to them.
  Threads comes as a download of its own (threads-…), and its files can also sit in a
  threads/ folder of the Instagram download: either way they go to "Threads activity", once.

Meta's layout changes from year to year, so files are recognized by their folder and file
names (_CATEGORIES), and entries by their shape (string_list_data, string_map_data,
label_values, data). A file that is not recognized is not read: `--check` lists such files
with their layout only (archive.shape_of), never their content. Each download (a .zip, a
folder, or one of several folders unpacked side by side) is Instagram's, Facebook's or
Threads' by its name or layout (_platform_of_part).

Meta writes UTF-8 text as if each byte were a Latin-1 character ("é" arrives as "Ã©"):
fix_text undoes that. Messenger's end-to-end encrypted chats (the default since late 2023)
are not in this download; Messenger's own "Download secure storage data" gives them, and
when that file has the same layout it is read the same way.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

from .archive import Archive, ArchiveFile, Member, file_ref, guess_mime, masked_path, shape_of
from .model import App, ChatMessage, shape
from .whatsapp_db import WaChat

PLATFORMS = ("instagram", "facebook", "threads")
MESSAGE_APP: dict[str, App] = {
    "instagram": "instagram",
    "facebook": "messenger",
    "threads": "threads",
}
_PLATFORM_OF_APP = {app: platform for platform, app in MESSAGE_APP.items()}
PLATFORM_NAMES = {"instagram": "Instagram", "facebook": "Facebook", "threads": "Threads"}
ZIP_PREFIXES = ("instagram-", "facebook-", "threads-", "meta-", "messenger-")
# Folders that hold Threads' files, in its own download or in Instagram's.
_THREADS_FOLDERS = frozenset({"threads", "your_threads_activity", "your_activity_across_threads"})

_THREAD = re.compile(
    r"(?:^|/)messages/(inbox|archived_threads|e2ee_cutover)/([^/]+)/message_\d+\.json$"
)
_SKIPPED_THREADS = re.compile(r"(?:^|/)messages/(message_requests|filtered_threads)/")
_FILE_KINDS = {
    "photos": "photo",
    "videos": "video",
    "audio_files": "voice message",
    "gifs": "GIF",
    "files": "file",
}
# Text Meta puts on a message that only carries a photo or file ("You sent an attachment.").
_PLACEHOLDER = re.compile(
    r"\bsent (?:an? )?(?:attachment|photo|video|voice message|audio|gif|sticker)s?\.?$", re.I
)
# Meta's own sites: a link there says nothing the tag does not already say.
_OWN_DOMAINS = {
    "instagram.com",
    "facebook.com",
    "fb.com",
    "fb.me",
    "messenger.com",
    "fb.watch",
    "threads.com",
    "threads.net",
}


class MetaError(ValueError):
    """The download cannot be read. The message never contains content."""


@dataclass(frozen=True, slots=True)
class _Category:
    name: str  # for the report: "liked posts"
    tag: str  # starts each message: "[you liked a post]"
    about: bool  # the entry's account is the message's sender (else the owner)
    match: Callable[[list[str], str], bool]  # (folders, file name), lowercase
    files: bool = False  # the entry's photos and videos go with it (the owner's own posts)
    undated: bool = False  # entries carry no date: the download's date stands in
    platforms: tuple[str, ...] = ()  # only in these apps' files (names too plain elsewhere)
    # For a file whose name no category takes: words in its JSON's top-level keys
    # ({"friends_v2": […]}), which Meta keeps when it renames a file.
    keys: tuple[str, ...] = ()


# The owner's own posts: posts_1.json, reels.json, archived_posts.json, posts.json (not
# posts_you're_not_interested_in.json or reels_preferences.json).
_OWN_POSTS = re.compile(
    r"(?:posts|reels|archived_posts|your_videos|your_uncategorized_photos)(?:_\d+)?\.json"
)


def _name_starts(*prefixes: str) -> Callable[[list[str], str], bool]:
    return lambda folders, name: name.startswith(prefixes)


_CATEGORIES: tuple[_Category, ...] = (
    _Category(
        "liked posts", "[you liked a post]", True, _name_starts("liked_posts", "liked_threads")
    ),
    _Category("liked comments", "[you liked a comment]", True, _name_starts("liked_comments")),
    _Category("liked stories", "[you liked a story]", True, _name_starts("story_likes")),
    _Category(
        "reactions",
        "[you reacted]",
        False,
        lambda d, f: "likes_and_reactions" in d or f.startswith("likes_and_reactions"),
    ),
    _Category(
        "pages",
        "[you like or follow this page]",
        True,
        _name_starts("pages_you've_liked", "pages_youve_liked", "pages_you_follow"),
        keys=("pages_followed", "pages_liked"),
    ),
    _Category(
        "saved posts",
        "[you saved a post]",
        True,
        _name_starts("saved_posts", "saved_collections", "saved_threads"),
    ),
    _Category("saved items", "[you saved]", False, _name_starts("your_saved_items")),
    _Category(
        "following",
        "[you follow]",
        True,
        _name_starts("following", "who_you've_followed", "who_you_follow", "people_you_follow"),
    ),
    _Category(
        "comments",
        "[your comment]",
        False,
        lambda d, f: (
            ("comments" in d or ("comments_and_reactions" in d and "comment" in f))
            and not f.startswith("liked")
        ),
    ),
    _Category(
        "posts viewed",
        "[you viewed a post]",
        True,
        _name_starts("posts_viewed", "posts_seen"),
        keys=("posts_seen",),
    ),
    _Category(
        "reposts", "[you reposted]", True, _name_starts("reposts", "your_reposts", "reposted")
    ),
    _Category("videos watched", "[you watched a video]", True, _name_starts("videos_watched")),
    _Category(
        "posts",
        "[your post]",
        False,
        lambda d, f: (
            (_OWN_POSTS.fullmatch(f) is not None and not any("insights" in x for x in d))
            or f.startswith(("your_posts", "threads_and_replies"))
            or "album" in d
        ),
        files=True,
        keys=("other_photos", "videos_v2"),
    ),
    _Category(
        "stories",
        "[your story]",
        False,
        lambda d, f: False,
        files=True,
        keys=("ig_stories", "archived_stories"),
    ),
    _Category(
        "searches", "[you searched]", False, lambda d, f: "recent_searches" in d or "search" in f
    ),
    _Category("links opened", "[you opened a link]", False, _name_starts("link_history")),
    _Category(
        "liked posts", "[you liked a post]", True, _name_starts("likes"), platforms=("threads",)
    ),
    _Category(
        "saved posts", "[you saved a post]", True, _name_starts("saved"), platforms=("threads",)
    ),
    _Category(
        "posts",
        "[your post]",
        False,
        _name_starts("quotes", "replies", "your_replies"),
        files=True,
        platforms=("threads",),
    ),
    _Category("friends", "[you are friends]", True, lambda d, f: False, keys=("friends_v2",)),
    _Category(
        "apps",
        "[an app or site you use with {platform}]",
        True,
        lambda d, f: False,
        keys=("installed_apps",),
    ),
    # People: who follows the owner, friend requests, close friends, profiles they visited
    _Category(
        "followers",
        "[follows you]",
        True,
        lambda d, f: f.startswith("followers") and not f.startswith("followers_and_following"),
        keys=("followers",),
    ),
    _Category(
        "friend requests sent",
        "[you sent a friend request]",
        True,
        _name_starts("sent_friend_requests"),
        keys=("sent_requests",),
    ),
    _Category(
        "friend requests received",
        "[sent you a friend request]",
        True,
        _name_starts("received_friend_requests"),
        keys=("received_requests",),
    ),
    _Category("close friends", "[on your close friends list]", True, _name_starts("close_friends")),
    _Category("profiles visited", "[you visited a profile]", True, _name_starts("profile_visits")),
    # Stories the owner watched or answered (polls, quizzes, questions, sliders)
    _Category("stories viewed", "[you viewed a story]", True, _name_starts("stories_viewed")),
    _Category(
        "story answers",
        "[you answered a story]",
        True,
        lambda d, f: (
            "story_interactions" in d
            and f.startswith(("polls", "quizzes", "questions", "emoji_sliders"))
        ),
    ),
    # Places, events and groups
    _Category(
        "tagged places", "[you were tagged at a place]", False, _name_starts("places_you_have")
    ),
    _Category(
        "cities", "[a city you checked into]", False, _name_starts("cities_you"), undated=True
    ),
    _Category("event links", "[an event]", False, _name_starts("your_event_invitation_links")),
    _Category(
        "groups and events visited",
        "[you visited a group or event]",
        True,
        _name_starts("groups_and_events_you"),
    ),
    # Facebook Marketplace and shops
    _Category(
        "items viewed",
        "[you looked at an item for sale]",
        False,
        lambda d, f: f.startswith(("items_viewed", "your_marketplace_listing_history")),
    ),
    _Category(
        "items reacted",
        "[you reacted to an item for sale]",
        False,
        _name_starts("items_reacted"),
        undated=True,
    ),
    _Category(
        "seller chats",
        "[you messaged a seller]",
        True,
        _name_starts("conversations_you_had_as_a_buyer"),
    ),
    _Category(
        "saved collections",
        "[your saved collection]",
        False,
        lambda d, f: f == "collections.json" and "saved_items_and_collections" in d,
    ),
    _Category("groups", "[you joined a group]", False, lambda d, f: "group_membership" in f),
    _Category("events", "[you answered an event]", False, lambda d, f: "event_responses" in f),
    _Category(
        "topics",
        "[a topic {platform} links to you]",
        False,
        lambda d, f: (
            "topics" in f
            or f.startswith(
                ("ads_interests", "other_categories_used_to_reach_you", "ad_preferences")
            )
        ),
        undated=True,
    ),
)

# Folder and file names of Meta's own layout, shown as they are by --check (others masked).
LAYOUT = frozenset(
    """your_instagram_activity your_activity_across_facebook your_facebook_activity messages
    inbox archived_threads e2ee_cutover message_requests filtered_threads photos videos audio
    files gifs likes saved comments content media connections followers_and_following
    logged_information recent_searches link_history ads_information ads_and_topics
    instagram_ads_and_businesses preferences your_topics personal_information
    information_about_you story_interactions likes_and_reactions comments_and_reactions
    saved_items_and_collections search pages groups events posts reels stories threads
    security_and_login_information apps_and_websites_off_of_instagram
    apps_and_websites_off_of_facebook other_activity your_topics.json
    recommended_topics.json liked_posts.json liked_comments.json saved_posts.json
    saved_collections.json following.json followers_N.json following_hashtags.json
    post_comments_N.json reels_comments.json posts_N.json reels.json stories.json
    message_N.json posts_viewed.json videos_watched.json ads_viewed.json
    word_or_phrase_searches.json account_searches.json tag_searches.json
    profile_searches.json your_search_history.json your_saved_items.json comments.json
    likes_and_reactions_N.json your_posts__check_ins__photos_and_videos_N.json
    link_history.json story_likes.json ads_interests.json
    other_categories_used_to_reach_you.json ad_preferences.json
    your_group_membership_activity.json your_event_responses.json
    pages_you've_liked.json pages_you_follow.json who_you've_followed.json
    personal_information.json your_threads_activity your_activity_across_threads
    threads_and_replies.json liked_threads.json saved_threads.json reposts.json likes.json
    saved.json quotes.json replies.json posts.json profile.json followers.json
    followers_and_following followers_and_following.json blocked_profiles.json
    blocked_profiles_N.json recently_unfollowed_profiles.json
    recently_unfollowed_profiles_N.json profile_information profile_information.json
    login_and_profile_creation content media""".split()
)
_PRIVATE_AFTER = frozenset({"inbox", "archived_threads", "e2ee_cutover", "message_requests"})
# Meta's own names (your_friends.json, other_logged_information), shown by --check: the
# owner's own names (a message thread's, a download's folder) have capitals, digits or dashes.
_META_NAME = re.compile(r"[a-z][a-z_']{0,59}(?:_N)?(?:\.json)?")


@dataclass(slots=True)
class MetaSummary:
    """One chat or history, for --list (names on the owner's terminal only)."""

    chat_id: str
    kind: str  # one-to-one, group, history
    app: str
    name: str
    messages: int
    files: int
    newest: datetime | None
    skipped: bool


@dataclass(slots=True)
class MetaReport:
    """What a download holds, without content: for the terminal and --check."""

    parts: Counter[str] = field(default_factory=Counter)  # platform: downloads read
    threads: Counter[str] = field(default_factory=Counter)  # app: threads
    requests_left_out: int = 0
    categories: Counter[tuple[str, str]] = field(default_factory=Counter)  # (platform, name)
    unread: list[tuple[str, Any]] = field(default_factory=list)  # (masked path, layout)
    empty: list[tuple[str, Any]] = field(default_factory=list)  # known name, nothing read
    missing_files: int = 0  # referenced by a message or post but not in the download
    repeated_files: int = 0  # everything in them was read from another download already
    shares: dict[str, Counter[str]] = field(default_factory=dict)  # app: posts shared in chats
    owners: dict[str, str] = field(default_factory=dict)  # platform: the owner's name


def fix_text(value: Any) -> Any:
    """Undo Meta's encoding slip on every string in the JSON (see the module's notes)."""
    if isinstance(value, str):
        try:
            return value.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return value
    if isinstance(value, list):
        return [fix_text(v) for v in value]
    if isinstance(value, dict):
        return {fix_text(k): fix_text(v) for k, v in value.items()}
    return value


def chat_key(app: str, thread: str) -> str:
    return hashlib.sha256(f"{app}:{thread}".encode()).hexdigest()[:20]


def chat_id_for_key(app: str, key: str) -> str:
    return f"{app}-{key[:10]}"


def history_id(platform: str) -> str:
    return f"{platform}-activity"


class MetaDownload:
    def __init__(
        self, archive: Archive, *, platform: str | None = None, describe: bool = False
    ) -> None:
        """`platform` (instagram, facebook or threads) for a download whose name and layout
        do not say; `describe`: note the layout of files that are not read (--check)."""
        self.archive = archive
        self.describe = describe
        self.report = MetaReport()
        self._platform_of: dict[tuple[int, str], str] = {}
        self._repeated = 0  # entries already read from another download
        parts: dict[tuple[int, str], list[str]] = {}
        labels: dict[tuple[int, str], str] = {}
        for member in archive.members.values():
            part = (member.source, member.root)
            parts.setdefault(part, []).append(member.path[len(member.root) :].lower())
            labels.setdefault(part, archive.source_name(member))
        for part in sorted(parts):
            found = _platform_of_part(labels[part], parts[part]) or platform
            if found is None:
                raise MetaError(
                    "cannot tell whether this is an Instagram, Facebook or Threads download:"
                    " say which with APP=instagram, APP=facebook or APP=threads"
                )
            self._platform_of[part] = found
            self.report.parts[found] += 1

    def platform(self, member: Member) -> str:
        """The app a file belongs to: its download's, except Threads' files in a threads
        folder of another download."""
        if _THREADS_FOLDERS & set(member.path.lower().split("/")[:-1]):
            return "threads"
        return self._platform_of[(member.source, member.root)]

    def read(
        self,
        *,
        me: str | None = None,
        skip: set[str] | frozenset[str] = frozenset(),
        files_since: datetime | None = None,
        chats: bool = True,
        history: bool = True,
    ) -> list[WaChat]:
        """Every thread and history, except those on the skip list. `me`: the owner's name
        in the messages, when it cannot be found out (see _owners)."""
        threads = self._threads() if chats else {}
        owners = self._owners(threads, me)
        self.report.owners = owners
        out: list[WaChat] = []
        for (app, folder), members in sorted(threads.items()):
            key = chat_key(app, folder)
            chat_id = chat_id_for_key(app, key)
            if chat_id in skip:
                continue
            owner = _owner(owners, _PLATFORM_OF_APP[app])
            chat = self._thread_chat(app, key, members, owner, files_since)
            if chat is not None:
                out.append(chat)
        if history:
            for chat in self._histories(owners, files_since).values():
                if chat.chat_id not in skip and chat.messages:
                    out.append(chat)
        return out

    def summaries(self, skip: set[str] | frozenset[str], *, me: str | None = None) -> list[Any]:
        chats = self.read(me=me)
        return sorted(
            (
                MetaSummary(
                    chat_id=c.chat_id,
                    kind="history" if c.history else ("group" if c.is_group else "one-to-one"),
                    app=c.app,
                    name=c.title,
                    messages=len(c.messages),
                    files=len(c.file_refs),
                    newest=max((m.date for m in c.messages), default=None),
                    skipped=c.chat_id in skip,
                )
                for c in chats
            ),
            key=lambda s: -s.messages,
        )

    # ----- messages -----

    def _threads(self) -> dict[tuple[str, str], list[Member]]:
        threads: dict[tuple[str, str], list[Member]] = {}
        requests: set[str] = set()
        for member in self.archive.members.values():
            match = _THREAD.search(member.path)
            if match is not None:
                app = MESSAGE_APP[self.platform(member)]
                threads.setdefault((app, match.group(2)), []).append(member)
            elif _SKIPPED_THREADS.search(member.path) and member.path.endswith(".json"):
                requests.add(member.path.rsplit("/", 1)[0])
        for (app, _), _members in threads.items():
            self.report.threads[app] += 1
        self.report.requests_left_out = len(requests)
        return threads

    def _owners(
        self, threads: dict[tuple[str, str], list[Member]], me: str | None
    ) -> dict[str, str]:
        """The owner's name in each platform's messages: `me` when given; else the name the
        download's profile file gives, or that Facebook writes as the author of the owner's
        comments and reactions, when it is in the threads; else the one person in every
        thread; else the person who wrote in the most threads."""
        owners: dict[str, str] = {}
        profile = self._profile_names()
        for platform in PLATFORMS:
            app = MESSAGE_APP[platform]
            common: set[str] | None = None
            writers: Counter[str] = Counter()
            for (thread_app, _), members in threads.items():
                if thread_app != app:
                    continue
                people: set[str] = set()
                senders: set[str] = set()
                for member in members:
                    data = self.archive.json(member.path, fix=fix_text)
                    if not isinstance(data, dict):
                        continue
                    for person in data.get("participants") or []:
                        if isinstance(person, dict) and isinstance(person.get("name"), str):
                            people.add(person["name"])
                    for message in data.get("messages") or []:
                        if isinstance(message, dict) and isinstance(
                            message.get("sender_name"), str
                        ):
                            senders.add(message["sender_name"])
                common = people if common is None else common & people
                writers.update(senders)
            named = [
                name
                for name, _ in profile.get(platform, Counter()).most_common()
                if name in writers or (common is not None and name in common)
            ]
            if me:
                owners[platform] = me
            elif named:
                owners[platform] = named[0]
            elif common is None and profile.get(platform):
                owners[platform] = profile[platform].most_common(1)[0][0]  # no threads read
            elif common is not None and len(common) == 1:
                owners[platform] = next(iter(common))
            elif writers:
                owners[platform] = writers.most_common(1)[0][0]
        return owners

    def _profile_names(self) -> dict[str, Counter[str]]:
        """Names the download gives the owner: its profile file's, and the author of their
        own comments and reactions (Facebook writes the owner's name there)."""
        names: dict[str, Counter[str]] = {}
        for member in self.archive.members.values():
            path = member.path.lower()
            name = path.rsplit("/", 1)[-1]
            profile = name in (
                "profile_information.json",
                "personal_information.json",
                "profile.json",
            )
            own = "comments" in path or "likes_and_reactions" in path
            if not (profile or own) or member.size > 20_000_000 or "/messages/" in f"/{path}":
                continue
            data = self.archive.json(member.path, fix=fix_text)
            found = names.setdefault(self.platform(member), Counter())
            keys = ("full_name", "name") if profile else ("author", "actor")
            for key, value in _walk_strings(data):
                if key in keys or (profile and key.lower() == "name"):
                    found[value] += 1
        return names

    def _thread_chat(
        self,
        app: App,
        key: str,
        members: list[Member],
        owner: str | None,
        files_since: datetime | None,
    ) -> WaChat | None:
        title = ""
        people: list[str] = []
        thread_type = ""
        raw: list[dict[str, Any]] = []
        for member in sorted(members, key=lambda m: m.path):
            data = self.archive.json(member.path, fix=fix_text)
            if not isinstance(data, dict):
                continue
            title = title or (data.get("title") if isinstance(data.get("title"), str) else "")
            thread_type = thread_type or str(data.get("thread_type") or "")
            for person in data.get("participants") or []:
                if isinstance(person, dict) and isinstance(person.get("name"), str):
                    if person["name"] not in people:
                        people.append(person["name"])
            raw += [m for m in data.get("messages") or [] if isinstance(m, dict)]
        others = [p for p in people if p != owner]
        chat = WaChat(
            key=key,
            chat_id=chat_id_for_key(app, key),
            title=(title or ", ".join(others) or "(no name)")[:200],
            is_group=len(people) > 2 or thread_type == "RegularGroup",
            app=app,
            me=owner,
        )
        seen: set[tuple[Any, ...]] = set()
        for message in raw:
            stamp = message.get("timestamp_ms")
            if not isinstance(stamp, int) or isinstance(stamp, bool) or stamp <= 0:
                continue
            if message.get("is_unsent") or "call_duration" in message:
                continue
            sender = (
                message.get("sender_name") if isinstance(message.get("sender_name"), str) else ""
            )
            content = message.get("content") if isinstance(message.get("content"), str) else ""
            mark = (stamp, sender, content, len(message))
            if mark in seen:  # the same thread in inbox and e2ee_cutover
                continue
            seen.add(mark)
            date = datetime.fromtimestamp(stamp / 1000, UTC)
            self._add_message(chat, message, date, sender or "(unknown)", content, files_since)
        if not chat.messages:
            return None
        chat.messages.sort(key=lambda m: m.date)
        chat.fingerprint = _fingerprint(chat)
        return chat

    def _add_message(
        self,
        chat: WaChat,
        message: dict[str, Any],
        date: datetime,
        sender: str,
        content: str,
        files_since: datetime | None,
    ) -> None:
        attached = [
            (label, item)
            for kind, label in _FILE_KINDS.items()
            for item in message.get(kind) or []
            if isinstance(item, dict) and isinstance(item.get("uri"), str)
        ]
        if str(message.get("type") or "") in ("Subscribe", "Unsubscribe"):
            if content:
                chat.messages.append(ChatMessage(date, "", content, "system"))
            return
        share = message.get("share")
        carries = attached or isinstance(share, dict) or isinstance(message.get("sticker"), dict)
        if content and not (carries and _PLACEHOLDER.search(content)):
            chat.messages.append(ChatMessage(date, sender, content, "text"))
        if isinstance(share, dict):
            text = _share_text(share)
            chat.messages.append(ChatMessage(date, sender, text, "text"))
            counts = self.report.shares.setdefault(chat.app, Counter())
            counts["shared"] += 1
            counts["with words"] += bool(
                isinstance(share.get("share_text"), str) and share["share_text"].strip()
            )
            counts["with a post link"] += bool(_post_link(str(share.get("link") or "")))
        if isinstance(message.get("sticker"), dict):
            chat.messages.append(ChatMessage(date, sender, "[sticker]", "media"))
        caption = content if content and not _PLACEHOLDER.search(content) else ""
        for label, item in attached:
            self._attach(chat, item["uri"], label, date, sender, caption[:1000], files_since)

    def _attach(
        self,
        chat: WaChat,
        uri: str,
        label: str,
        date: datetime,
        sender: str,
        caption: str,
        files_since: datetime | None,
    ) -> None:
        ref = file_ref(uri)
        name = uri.rsplit("/", 1)[-1]
        shown = name if label == "file" else f"{label}{_suffix(name)}"
        text = f"[file: {shown}]" if label == "file" else f"[{label}]"
        chat.messages.append(ChatMessage(date, sender, text, "media"))
        chat.file_refs.add(ref)
        member = self.archive.find(uri)
        if member is None:
            self.report.missing_files += 1
            return
        if files_since is not None and date < files_since:
            return
        chat.files.append(
            ArchiveFile(
                ref=ref,
                date=date,
                sender=sender,
                name=shown,
                caption=caption,
                mime=_mime(name, label),
                size=member.size,
                _archive=self.archive,
                _path=member.path,
            )
        )

    # ----- activity -----

    def _histories(self, owners: dict[str, str], files_since: datetime | None) -> dict[str, WaChat]:
        histories: dict[str, WaChat] = {}
        seen: dict[str, set[tuple[Any, ...]]] = {}  # the same entry in two downloads: once
        for member in sorted(self.archive.members.values(), key=lambda m: m.path):
            path = member.path.lower()
            if not path.endswith(".json") or "/messages/" in f"/{path}":
                continue
            *folders, name = path.split("/")
            platform = self.platform(member)
            category = next(
                (
                    c
                    for c in _CATEGORIES
                    if (not c.platforms or platform in c.platforms) and c.match(folders, name)
                ),
                None,
            )
            data: Any = None
            if category is None and member.size < 50_000_000:
                data = self.archive.json(member.path, fix=fix_text)
                category = _category_of_keys(data, platform)
            if category is None:
                self._note_unread(member, data)
                continue
            if data is None:
                data = self.archive.json(member.path, fix=fix_text)
            entries = _entries(data)
            owner = _owner(owners, platform) or "Me"
            chat = histories.get(platform)
            if chat is None:
                key = chat_key(platform, "history")
                chat = histories[platform] = WaChat(
                    key=key,
                    chat_id=history_id(platform),
                    title=f"{PLATFORM_NAMES[platform]} activity",
                    is_group=False,
                    app=platform,  # type: ignore[arg-type]
                    history=True,
                    me=owner,
                )
            added = 0
            repeated = self._repeated
            for entry in entries:
                added += self._add_entry(
                    chat,
                    entry,
                    category,
                    platform,
                    owner,
                    member.mtime,
                    files_since,
                    seen.setdefault(platform, set()),
                )
            self.report.categories[(platform, category.name)] += added
            if not added and self._repeated > repeated:
                self.report.repeated_files += 1  # all of it was in another download
            elif not added and len(self.report.empty) < 100:
                self.report.empty.append(
                    (self._masked(member), shape_of(data) if self.describe else "…")
                )
        for chat in histories.values():
            chat.messages.sort(key=lambda m: m.date)
            chat.fingerprint = _fingerprint(chat)
        return histories

    def _add_entry(
        self,
        chat: WaChat,
        entry: dict[str, Any],
        category: _Category,
        platform: str,
        owner: str,
        fallback: datetime | None,
        files_since: datetime | None,
        seen: set[tuple[Any, ...]],
    ) -> int:
        stamp = _stamp(entry)
        if stamp is not None:
            date = datetime.fromtimestamp(stamp, UTC)
        elif category.undated and fallback is not None:
            date = fallback.astimezone(UTC)
        else:
            return 0
        author = _author(entry) if category.about else ""
        sender = (author or "(unknown)") if category.about else owner
        tag = category.tag.format(platform=PLATFORM_NAMES[platform])
        text = _entry_text(entry, tag, author=author, owner=owner, about=category.about)
        media = _media(entry) if category.files else []
        if text == tag and not category.about and not media:
            return 0  # a search or comment with no words left: nothing to keep
        mark = (date, sender[:200], text, media[0][0] if media else "")
        if mark in seen:
            self._repeated += 1
            return 0
        seen.add(mark)
        chat.messages.append(ChatMessage(date, sender[:200], text, "text"))
        if media:
            for uri, label in media:
                self._attach(chat, uri, label, date, owner, "", files_since)
        return 1

    def _note_unread(self, member: Member, data: Any) -> None:
        if len(self.report.unread) >= 200:
            return
        shown = shape_of(data) if self.describe and data else "…"
        self.report.unread.append((self._masked(member), shown))

    def _masked(self, member: Member) -> str:
        """The file's path for --check: its download's folder masked (the owner's name is in
        it), then Meta's own folder and file names (lowercase words) as they are."""
        rest = member.path[len(member.root) :]
        shown = masked_path(rest, LAYOUT, _PRIVATE_AFTER, plain=_META_NAME)
        return f"{shape(member.root.rstrip('/'), 60)}/{shown}" if member.root else shown


def _category_of_keys(data: Any, platform: str) -> _Category | None:
    """The category a file's top-level keys name ({"friends_v2": […]}), for a file whose
    name names none."""
    if not isinstance(data, dict):
        return None
    keys = [str(k).lower() for k in data]
    return next(
        (
            c
            for c in _CATEGORIES
            if c.keys
            and (not c.platforms or platform in c.platforms)
            and any(word in key for word in c.keys for key in keys)
        ),
        None,
    )


def _owner(owners: dict[str, str], platform: str) -> str | None:
    """The owner's name in an app's files: a Threads profile is an Instagram one, so
    Instagram's name stands in when Threads' files do not give it."""
    return owners.get(platform) or (owners.get("instagram") if platform == "threads" else None)


def _platform_of_part(label: str, names: list[str]) -> str | None:
    """Whose download this is, from its name (`label`: the .zip file's or folder's) and its
    files' paths (lowercase, from the download's root): None when neither says."""
    label = label.lower()
    if label.startswith("threads"):
        return "threads"

    def has(*folders: str) -> bool:
        return any(n.startswith(folders) or any(f"/{f}" in n for f in folders) for n in names)

    if has("your_instagram_activity/"):
        return "instagram"
    if has("your_activity_across_facebook/", "your_facebook_activity/"):
        return "facebook"
    if has("your_threads_activity/", "your_activity_across_threads/") or any(
        n.startswith("threads/") for n in names
    ):
        return "threads"
    if label.startswith("instagram"):
        return "instagram"
    if label.startswith(("facebook", "messenger")):
        return "facebook"
    return None


# ----- entries -----


def _entries(data: Any) -> list[dict[str, Any]]:
    """The records of a file: a list of them, or the lists a dict holds ({"likes_media_likes":
    [...]}, {"topics_v2": ["Music", …]}), or the dict itself when it is one record (as a
    {"label_values": […]} dict is). A record that is only a list of names ({"label_values":
    [{"label": "Name", "vec": [{"value": "Music"}, …]}]}) gives one record per name."""
    if isinstance(data, list):
        return [r for e in data if isinstance(e, dict) for r in _split_names(e)]
    if isinstance(data, dict):
        if isinstance(data.get("label_values"), list):
            return _split_names(data)
        lists = [
            v
            for v in data.values()
            if isinstance(v, list) and v and all(isinstance(x, dict) for x in v[:5])
        ]
        if lists:
            return [e for v in lists for e in v if isinstance(e, dict)]
        names = [v for v in data.values() if isinstance(v, list) and v and isinstance(v[0], str)]
        if names:
            return [{"title": n} for v in names for n in v if isinstance(n, str) and n.strip()]
        return [data] if _stamp(data) is not None else []
    return []


def _split_names(record: dict[str, Any]) -> list[dict[str, Any]]:
    items = record.get("label_values")
    if not isinstance(items, list) or not items:
        return [record]
    names: list[str] = []
    for item in items:
        vec = item.get("vec") if isinstance(item, dict) else None
        if not isinstance(vec, list) or not vec or "value" in item or item.get("dict"):
            return [record]
        for inner in vec:
            if not isinstance(inner, dict) or set(inner) != {"value"}:
                return [record]
            if isinstance(inner["value"], str) and inner["value"].strip():
                names.append(inner["value"])
    stamp = {"timestamp": record["timestamp"]} if "timestamp" in record else {}
    return [{"title": name, **stamp} for name in names]


def _stamp(value: Any, depth: int = 0) -> float | None:
    """Seconds since 1970: the record's own time, or the first one found inside it (an
    event's start sits six levels down: label_values, its group, the group's fields)."""
    if depth > 8:
        return None
    if isinstance(value, dict):
        for key in (
            "timestamp",
            "creation_timestamp",
            "timestamp_ms",
            "timestamp_value",
            "added_timestamp",
        ):
            found = value.get(key)
            if isinstance(found, int | float) and not isinstance(found, bool) and found > 0:
                return found / 1000 if key == "timestamp_ms" or found > 1e11 else float(found)
        for inner in value.values():
            found = _stamp(inner, depth + 1)
            if found is not None:
                return found
    elif isinstance(value, list):
        for inner in value[:5]:
            found = _stamp(inner, depth + 1)
            if found is not None:
                return found
    return None


_ACCOUNT_LABELS = {
    "username",
    "owner",
    "author",
    "media owner",
    "account",
    "name",
    "page",
    "名稱",  # Facebook in Chinese: "name"
    "名称",
    "用戶名稱",
}
# A group of fields about the account a record is about ({"title": "Owner", "dict": […]}).
_OWNER_TITLES = {"owner", "author", "seller", "賣家", "卖家"}
# Fields that say nothing worth keeping (a poll's colors and font sizes, a link's validity).
_NOISE_LABEL = re.compile(
    r"(?i)(?:font size|colou?r|^type|^anonymous poll|仍然有效的連結|已看過|已允許通話)$"
)


def _author(entry: dict[str, Any]) -> str:
    """The account, page or person a like, save or follow is about."""
    titled = _titled_account(entry)
    if titled:
        return titled
    title = entry.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    for item in entry.get("string_list_data") or []:
        if isinstance(item, dict) and isinstance(item.get("value"), str) and item["value"].strip():
            return item["value"].strip()
    labelled = [(label.lower(), value) for label, value in _labelled(entry)]
    for label, value in sorted(labelled, key=lambda pair: pair[0] != "username"):
        if label in _ACCOUNT_LABELS and value.strip() and not _is_url(value):
            return value.strip()
    name = entry.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return next(filter(None, map(_threads_account, _hrefs(entry))), "")


def _titled_account(entry: dict[str, Any]) -> str:
    """The username (else the name) in a record's "Owner" or "Seller" group of fields, at
    any depth: a story's owner (inside its "Media" group for a quiz), a Marketplace item's
    seller."""
    for group in _owner_groups(entry.get("label_values"), 0):
        pairs = [
            (label.lower(), value.strip())
            for label, value in _labelled({"label_values": [group]})
            if value.strip() and not _is_url(value)
        ]
        for wanted in ("username", "name", "名稱", "名称"):
            for label, value in pairs:
                if label == wanted:
                    return value
    return ""


def _owner_groups(items: Any, depth: int) -> Iterator[dict[str, Any]]:
    if depth > 4 or not isinstance(items, list):
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        if isinstance(title, str) and title.strip().lower() in _OWNER_TITLES:
            yield item
        else:
            yield from _owner_groups(item.get("dict"), depth + 1)


def _threads_account(href: str) -> str:
    """The account a Threads link is about: threads.com/@name/post/… gives "name"."""
    try:
        url = urlparse(href.strip())
    except ValueError:
        return ""
    host = (url.hostname or "").lower()
    if not host.endswith(("threads.com", "threads.net")) or not url.path.startswith("/@"):
        return ""
    return url.path[2:].split("/", 1)[0][:100]


def _labelled(value: Any, depth: int = 0) -> Iterator[tuple[str, str]]:
    """(label, text) pairs of a record, in its order: string_map_data, label_values (nested
    too), string_list_data, and Facebook's data list ({"comment": {"comment": "…"}})."""
    if depth > 6 or not isinstance(value, dict):
        return
    smd = value.get("string_map_data")
    if isinstance(smd, dict):
        for label, item in smd.items():
            if isinstance(item, dict) and isinstance(item.get("value"), str):
                yield str(label), item["value"]
    for item in value.get("string_list_data") or []:
        if isinstance(item, dict) and isinstance(item.get("value"), str):
            yield "", item["value"]
    for item in value.get("label_values") or []:
        if not isinstance(item, dict):
            continue
        label = item.get("label") or item.get("title") or ""
        if isinstance(item.get("value"), str):
            yield str(label), item["value"]
        for nested in ("dict", "vec"):
            for inner in item.get(nested) or []:
                if isinstance(inner, dict):
                    if any(k in inner for k in ("label", "value", "dict", "vec")):
                        yield from _labelled({"label_values": [inner]}, depth + 1)
                    else:
                        yield from _labelled(inner, depth + 1)
    for item in value.get("data") or []:
        if not isinstance(item, dict):
            continue
        for key, inner in item.items():
            if isinstance(inner, str):
                yield key, inner
            elif isinstance(inner, dict):
                for inner_key, text in inner.items():
                    if isinstance(text, str) and inner_key not in ("author", "actor"):
                        yield inner_key, text
    for attachment in value.get("attachments") or []:
        if not isinstance(attachment, dict):
            continue
        for item in attachment.get("data") or []:
            context = item.get("external_context") if isinstance(item, dict) else None
            if isinstance(context, dict):
                for key in ("name", "url", "source"):
                    if isinstance(context.get(key), str):
                        yield key, context[key]


def _walk_strings(value: Any, key: str = "", depth: int = 0) -> Iterator[tuple[str, str]]:
    """(key, text) of every string in the JSON; a label_values or string_map_data item's
    text comes with its label as the key."""
    if depth > 8:
        return
    if isinstance(value, dict):
        label = value.get("label")
        if isinstance(label, str) and isinstance(value.get("value"), str):
            yield label, value["value"]
        for inner_key, inner in value.items():
            if isinstance(inner, str):
                yield inner_key, inner
            elif isinstance(inner, dict) and isinstance(inner.get("value"), str):
                yield inner_key, inner["value"]  # string_map_data: {"Name": {"value": …}}
            else:
                yield from _walk_strings(inner, inner_key, depth + 1)
    elif isinstance(value, list):
        for inner in value:
            yield from _walk_strings(inner, key, depth + 1)


def _hrefs(value: Any, depth: int = 0) -> Iterator[str]:
    if depth > 6:
        return
    if isinstance(value, dict):
        for key in ("href", "url", "link"):
            if isinstance(value.get(key), str):
                yield value[key]
        for inner in value.values():
            if isinstance(inner, dict | list):
                yield from _hrefs(inner, depth + 1)
    elif isinstance(value, list):
        for inner in value:
            yield from _hrefs(inner, depth + 1)


def _entry_text(entry: dict[str, Any], tag: str, *, author: str, owner: str, about: bool) -> str:
    """ "[you liked a post] ❤️", "[your comment] Comment: so good · Media Owner: amy",
    "[you saved] A guitar lesson (justinguitar.com)"."""
    pairs: list[tuple[str, str]] = []
    seen: set[str] = {author, owner, ""}
    if not about:
        for key in ("title", "description"):
            caption = entry.get(key)
            if isinstance(caption, str) and caption.strip() and caption.strip() not in seen:
                pairs.append(("", caption.strip()))
                seen.add(caption.strip())
    for label, value in _labelled(entry):
        value = " ".join(value.split())
        if value in seen or _is_url(value) or _NOISE_LABEL.search(label.strip()):
            continue
        seen.add(value)
        pairs.append((label, value))
    if not about and not pairs:
        for item in entry.get("media") or []:
            if isinstance(item, dict) and isinstance(item.get("title"), str) and item["title"]:
                pairs.append(("", " ".join(item["title"].split())))
                break
    if len(pairs) > 1:
        words = " · ".join(f"{label}: {value}" if label else value for label, value in pairs)
    else:
        words = " ".join(value for _, value in pairs)
    hrefs = list(_hrefs(entry))
    domains = list(dict.fromkeys(d for d in map(_post_link, hrefs) if d))[:1]
    domains += [d for d in dict.fromkeys(map(_domain, hrefs)) if d]
    text = f"{tag} {words}".strip()
    if domains:
        text += f" ({', '.join(domains[:3])})"
    return text[:4000]


def _media(entry: dict[str, Any]) -> list[tuple[str, str]]:
    """The photos and videos of the owner's own post: (path in the download, label)."""
    items: list[Any] = list(entry.get("media") or [])
    if isinstance(entry.get("uri"), str):
        items.append(entry)
    for attachment in entry.get("attachments") or []:
        for item in (attachment.get("data") or []) if isinstance(attachment, dict) else []:
            if isinstance(item, dict) and isinstance(item.get("media"), dict):
                items.append(item["media"])
    out = []
    for item in items:
        uri = item.get("uri") if isinstance(item, dict) else None
        if isinstance(uri, str) and uri and not uri.startswith(("http:", "https:")):
            label = "video" if guess_mime(uri).startswith("video/") else "photo"
            out.append((uri, label))
    return list(dict.fromkeys(out))


def _share_text(share: dict[str, Any]) -> str:
    owner = share.get("original_content_owner")
    words = share.get("share_text") if isinstance(share.get("share_text"), str) else ""
    link = share.get("link") if isinstance(share.get("link"), str) else ""
    head = f"[shared a post by {owner}]" if isinstance(owner, str) and owner else "[shared a link]"
    domain = _post_link(link) or _domain(link)
    tail = f" ({domain})" if domain else ""
    return f"{head} {' '.join(words.split())}".strip() + tail


# A post on Instagram or Threads: the address holds only the post's code (no token).
_INSTAGRAM_POST = re.compile(r"/(p|reels?|tv)/([A-Za-z0-9_-]{1,64})/?")
_THREADS_POST = re.compile(r"/(@[A-Za-z0-9._]{1,64})/post/([A-Za-z0-9_-]{1,64})/?")


def _post_link(url: str) -> str:
    """ "instagram.com/p/CODE" for a link to an Instagram post or reel (and Threads' like it):
    no scheme, which the server would reduce to the domain, and no query, which holds who
    shared it (igsh=…). Empty for any other link."""
    if not _is_url(url):
        return ""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return ""
    host = re.sub(r"^(www|m)\.", "", (parsed.hostname or "").lower())
    if host == "instagram.com" and (found := _INSTAGRAM_POST.fullmatch(parsed.path)):
        kind = "reel" if found[1].startswith("reel") else found[1]
        return f"instagram.com/{kind}/{found[2]}"
    if host in ("threads.com", "threads.net") and (found := _THREADS_POST.fullmatch(parsed.path)):
        return f"threads.com/{found[1]}/post/{found[2]}"
    return ""


def _domain(url: str) -> str:
    """The site a link leads to, when that is not Meta's own (Facebook's l.php redirects are
    followed to their target)."""
    if not _is_url(url):
        return ""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if host.endswith("facebook.com") and parsed.path.startswith("/l.php"):
        target = parse_qs(parsed.query).get("u", [""])[0]
        return _domain(target) if target else ""
    host = re.sub(r"^(www\d?|m|l|lm)\.", "", host)
    if not host or host in _OWN_DOMAINS or any(host.endswith("." + d) for d in _OWN_DOMAINS):
        return ""
    return host


def _is_url(value: str) -> bool:
    return value.strip().lower().startswith(("http://", "https://"))


def _suffix(name: str) -> str:
    return "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _mime(name: str, label: str) -> str:
    guessed = guess_mime(name)
    if guessed != "application/octet-stream":
        return guessed
    return {"photo": "image/jpeg", "video": "video/mp4", "voice message": "audio/mp4"}.get(
        label, guessed
    )


def _fingerprint(chat: WaChat) -> str:
    digest = hashlib.sha256()
    for m in chat.messages:
        digest.update(f"{int(m.date.timestamp() * 1000)}|{m.kind}|{m.sender}|{m.text}\n".encode())
    for ref in sorted(chat.file_refs):
        digest.update(f"f|{ref}\n".encode())
    return digest.hexdigest()[:20]
