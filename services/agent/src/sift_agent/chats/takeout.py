"""Google and YouTube from Google Takeout (takeout.google.com), read on the owner's Mac by
`make collect-google`.

Google offers no API for a person's own search history outside Europe, but Takeout holds it.
What is read, as histories of the owner's own activity (model.py), one per product:

- My Activity, in JSON (Takeout's default for it is HTML: choose "Multiple formats" > JSON):
  Search, with Image and Video Search ("Google Search history"); YouTube, with YouTube's own
  watch and search history ("YouTube history", app youtube); Maps ("Google Maps history");
  Chrome ("Chrome history"); everything else together ("Google activity": Discover, Play,
  Shopping, News, Lens, Gemini Apps…). A record's text is its title as Google wrote it
  ("Searched for guitar chords", "Watched …"), with the site of a visited page. A watched
  video's sender is its channel and a visited page's its site; the owner's otherwise. Ads
  Google showed (details "From Google Ads") and where the owner was are left out.
- Gemini Apps, from My Activity: each conversation (its gemini.google.com/app link) becomes a
  chat of its own, app google, title "Gemini: " and the first prompt: the owner's prompts, with
  the names of files attached, and Gemini's answers (Takeout gives them as HTML, kept as
  plain text). Gemini entries without a conversation link (cleared, created) stay in "Google
  activity". The files attached are not sent.
- Chrome's browsing history (History.json): page titles and sites, never the addresses
  (they can carry tokens).
- Maps: saved places and reviews. Labeled places (home, work) are left out.
- YouTube subscriptions (a CSV file).

Takeout names its folders in the account's language, so files are recognized by what is in
them, never by where they are. A JSON file that is not recognized is not read; `--check`
lists such files with their layout only (archive.shape_of).
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urlparse

from .archive import Archive, Member, masked_path, shape_of
from .model import ChatMessage
from .whatsapp_db import WaChat

ZIP_PREFIXES = ("takeout-",)

# (app, SIFT id, title) of each history
SEARCH = ("google", "google-search", "Google Search history")
YOUTUBE = ("youtube", "youtube-history", "YouTube history")
MAPS = ("google", "google-maps", "Google Maps history")
CHROME = ("google", "google-chrome", "Chrome history")
OTHER = ("google", "google-activity", "Google activity")
HISTORIES = (SEARCH, YOUTUBE, MAPS, CHROME, OTHER)
HISTORY_IDS = frozenset(h[1] for h in HISTORIES)
GEMINI = "gemini"  # on the skip list: every Gemini conversation
SKIP_IDS = HISTORY_IDS | {GEMINI}
GEMINI_SENDER = "Gemini"
_GEMINI_LINK = re.compile(r"^https://gemini\.google\.com/app/([A-Za-z0-9_-]{6,64})$")
_PROMPT_MAX = 8000  # a prompt can hold a pasted document
_ANSWER_MAX = 16000

_GOOGLE_HOSTS = re.compile(r"(^|\.)(google\.[a-z.]+|youtube\.com|youtu\.be|goo\.gl|gstatic\.com)$")
_SEARCH_PRODUCTS = {"search", "image search", "video search"}

LAYOUT = frozenset(
    """Takeout My Activity Search YouTube Maps Chrome Discover Image Search Video Search
    MyActivity.json MyActivity.html History.json YouTube and YouTube Music history
    watch-history.json search-history.json subscriptions subscriptions.csv
    Maps (your places) Saved Places.json Reviews.json""".split()
) | frozenset(
    {
        "My Activity",
        "Image Search",
        "Video Search",
        "YouTube and YouTube Music",
        "Maps (your places)",
        "Saved Places.json",
        "Google Play Store",
        "Gemini Apps",
    }
)


@dataclass(slots=True)
class TakeoutReport:
    """What a Takeout holds, without content: for the terminal and --check."""

    histories: Counter[str] = field(default_factory=Counter)  # SIFT id: entries
    gemini_conversations: int = 0
    gemini_messages: int = 0  # prompts and answers
    ads_left_out: int = 0
    duplicates: int = 0
    activity_html: int = 0  # My Activity files in HTML: Takeout must be asked for JSON
    unread: list[tuple[str, Any]] = field(default_factory=list)  # (masked path, layout)
    other_json: int = 0


class Takeout:
    def __init__(self, archive: Archive, *, describe: bool = False) -> None:
        self.archive = archive
        self.describe = describe
        self.report = TakeoutReport()

    def read(
        self, *, me: str = "Me", skip: set[str] | frozenset[str] = frozenset()
    ) -> list[WaChat]:
        chats: dict[str, WaChat] = {}
        seen: set[tuple[str, str]] = set()
        visits: set[tuple[int, str]] = set()  # My Activity's Chrome visits, by second and site
        browser: list[tuple[Member, Any]] = []
        gemini: dict[str, WaChat] = {}

        def gemini_for(conversation: str) -> WaChat:
            chat = gemini.get(conversation)
            if chat is None:
                key = hashlib.sha256(f"gemini:{conversation}".encode()).hexdigest()[:20]
                chat = gemini[conversation] = WaChat(
                    key=key,
                    chat_id=f"gemini-{key[:10]}",
                    title="Gemini",
                    is_group=False,
                    app="google",
                    me=me,
                )
            return chat

        def chat_for(history: tuple[str, str, str]) -> WaChat:
            app, chat_id, title = history
            chat = chats.get(chat_id)
            if chat is None:
                chat = chats[chat_id] = WaChat(
                    key=hashlib.sha256(f"google:{chat_id}".encode()).hexdigest()[:20],
                    chat_id=chat_id,
                    title=title,
                    is_group=False,
                    app=app,  # type: ignore[arg-type]
                    history=True,
                    me=me,
                )
            return chat

        for member in sorted(self.archive.members.values(), key=lambda m: m.path):
            lower = member.path.lower()
            if lower.endswith(".html"):
                if self._is_activity_html(member):
                    self.report.activity_html += 1
                continue
            if lower.endswith(".csv") and "youtube" in lower and member.size < 5_000_000:
                self._subscriptions(member, chat_for(YOUTUBE))
                continue
            if not lower.endswith(".json"):
                continue
            data = self.archive.json(member.path)
            if _is_activity(data):
                for entry in data:
                    self._activity(entry, chat_for, me, seen, visits, gemini_for)
            elif isinstance(data, dict) and isinstance(data.get("Browser History"), list):
                browser.append((member, data["Browser History"]))
            elif _is_places(data):
                self._places(data, chat_for(MAPS))
            else:
                self._note_unread(member, data)
        for _, entries in browser:  # after My Activity, whose Chrome visits they repeat
            self._browser(entries, chat_for(CHROME), visits)
        out = []
        for chat in chats.values():
            if chat.chat_id in skip or not chat.messages:
                continue
            chat.messages.sort(key=lambda m: m.date)
            chat.fingerprint = _fingerprint(chat)
            self.report.histories[chat.chat_id] = len(chat.messages)
            out.append(chat)
        if GEMINI not in skip:
            for chat in gemini.values():
                chat.messages.sort(key=lambda m: m.date)
                first = next((m.text for m in chat.messages if m.sender == me), "")
                chat.title = f"Gemini: {_short(first.split(chr(10) + '[attached: ')[0])}"
                chat.fingerprint = _fingerprint(chat)
                self.report.gemini_conversations += 1
                self.report.gemini_messages += len(chat.messages)
                out.append(chat)
        return out

    # ----- My Activity -----

    def _activity(
        self,
        entry: Any,
        chat_for: Any,
        me: str,
        seen: set[tuple[str, str]],
        visits: set[tuple[int, str]],
        gemini_for: Any = None,
    ) -> None:
        if not isinstance(entry, dict):
            return
        title = entry.get("title")
        when = _date(entry.get("time"))
        if not isinstance(title, str) or not title.strip() or when is None:
            return
        details = entry.get("details") or []
        if any(isinstance(d, dict) and "Google Ads" in str(d.get("name", "")) for d in details):
            self.report.ads_left_out += 1
            return
        mark = (str(entry.get("time")), title)
        if mark in seen:  # YouTube's own history repeats My Activity's YouTube records
            self.report.duplicates += 1
            return
        seen.add(mark)
        header = entry.get("header") if isinstance(entry.get("header"), str) else ""
        products = [p for p in entry.get("products") or [] if isinstance(p, str)]
        conversation = _gemini_conversation(entry, products, header)
        if conversation and gemini_for is not None:
            self._gemini(entry, title, when, gemini_for(conversation), me)
            return
        history = _route(products[0] if products else header, header)
        url = entry.get("titleUrl") if isinstance(entry.get("titleUrl"), str) else ""
        site = _site(url)
        sender = me
        if history is YOUTUBE:
            channel = next(
                (
                    s["name"]
                    for s in entry.get("subtitles") or []
                    if isinstance(s, dict) and isinstance(s.get("name"), str) and s["name"]
                ),
                "",
            )
            sender = channel or me
        elif site:
            sender = site
        text = " ".join(title.split())
        if site and site not in text:
            text += f" ({site})"
        if history is CHROME and site:
            visits.add((int(when.timestamp()), site))
        chat_for(history).messages.append(ChatMessage(when, sender[:200], text[:4000], "text"))

    def _gemini(
        self, entry: dict[str, Any], title: str, when: datetime, chat: WaChat, me: str
    ) -> None:
        """A prompt and Gemini's answer. Takeout's title is "Prompted " and the prompt (in an
        English account); the answer is HTML in safeHtmlItem."""
        prompt = title.strip()
        if prompt.startswith("Prompted "):
            prompt = prompt[len("Prompted ") :].strip()
        prompt = _cut(prompt, _PROMPT_MAX)
        files = [
            " ".join(f.split())[:100]
            for f in entry.get("attachedFiles") or []
            if isinstance(f, str) and f.strip()
        ]
        if files:
            prompt += f"\n[attached: {', '.join(files)}]"
        chat.messages.append(ChatMessage(when, me, prompt, "text"))
        html = "\n".join(
            item["html"]
            for item in entry.get("safeHtmlItem") or []
            if isinstance(item, dict) and isinstance(item.get("html"), str)
        )
        answer = _cut(html_text(html), _ANSWER_MAX)
        if answer:
            later = when + timedelta(milliseconds=1)  # after its prompt
            chat.messages.append(ChatMessage(later, GEMINI_SENDER, answer, "text"))

    def _browser(self, entries: list[Any], chat: WaChat, visits: set[tuple[int, str]]) -> None:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            usec = entry.get("time_usec")
            url = entry.get("url") if isinstance(entry.get("url"), str) else ""
            site = _site(url)
            if not isinstance(usec, int) or usec <= 0 or not site:
                continue
            when = datetime.fromtimestamp(usec / 1_000_000, UTC)
            if (int(when.timestamp()), site) in visits:
                self.report.duplicates += 1
                continue
            title = entry.get("title") if isinstance(entry.get("title"), str) else ""
            words = " ".join(title.split()) or site
            chat.messages.append(ChatMessage(when, site, f"[you visited] {words}"[:4000], "text"))

    # ----- Maps, YouTube subscriptions -----

    def _places(self, data: dict[str, Any], chat: WaChat) -> None:
        for feature in data.get("features") or []:
            props = feature.get("properties") if isinstance(feature, dict) else None
            if not isinstance(props, dict):
                continue
            when = _date(props.get("date") or props.get("Published"))
            location = props.get("location") if isinstance(props.get("location"), dict) else {}
            name = _first_text(location.get("name"), location.get("business_name"))
            name = name or _first_text(props.get("Title"), props.get("name"))
            if when is None or not name:
                continue  # labeled places (home, work) carry no date
            address = _first_text(location.get("address"))
            rating = props.get("five_star_rating_published")
            review = _first_text(props.get("review_text_published"))
            if isinstance(rating, int) or review:
                stars = f", {rating}★" if isinstance(rating, int) else ""
                text = f"[your review{stars}] {name}" + (f": {review}" if review else "")
            else:
                text = f"[you saved a place] {name}" + (f", {address}" if address else "")
            chat.messages.append(ChatMessage(when, name[:200], text[:4000], "text"))

    def _subscriptions(self, member: Member, chat: WaChat) -> None:
        try:
            text = self.archive.read(member.path).decode("utf-8-sig")
        except (OSError, UnicodeDecodeError):
            return
        when = (member.mtime or datetime.now(UTC)).astimezone(UTC)
        for row in csv.reader(io.StringIO(text)):
            if len(row) < 3 or "youtube.com" not in row[1].lower() or not row[2].strip():
                continue
            channel = row[2].strip()[:200]
            chat.messages.append(
                ChatMessage(when, channel, "[you subscribe to this channel]", "text")
            )

    # ----- what is not read -----

    def _is_activity_html(self, member: Member) -> bool:
        if member.size < 200:
            return False
        try:
            head = self.archive.head(member.path, 512 * 1024)  # styles come first: ~140 KB
        except OSError:
            return False
        return b"mdl-" in head and (b"outer-cell" in head or b"content-cell" in head)

    def _note_unread(self, member: Member, data: Any) -> None:
        self.report.other_json += 1
        if len(self.report.unread) < 50:
            # Keys are shown only in Google's own folders: elsewhere (Drive, or folder names
            # in another language) the file may be the owner's own, and so may its keys.
            ours = all(part in LAYOUT for part in member.path.split("/")[:-1])
            layout = "…"
            if self.describe and data is not None:
                layout = shape_of(data, mask_keys=not ours)
            self.report.unread.append((masked_path(member.path, LAYOUT, frozenset()), layout))


def _is_activity(data: Any) -> bool:
    if not isinstance(data, list) or not data:
        return False
    sample = [e for e in data[:20] if isinstance(e, dict)]
    return (
        bool(sample)
        and all("time" in e and "title" in e for e in sample)
        and any("header" in e or "products" in e for e in sample)
    )


def _is_places(data: Any) -> bool:
    if not isinstance(data, dict) or data.get("type") != "FeatureCollection":
        return False
    features = [f for f in data.get("features") or [] if isinstance(f, dict)]
    return any(isinstance(f.get("properties"), dict) for f in features)


def _route(product: str, header: str) -> tuple[str, str, str]:
    words = f"{product} {header}".lower()
    if "youtube" in words:
        return YOUTUBE
    if product.lower() in _SEARCH_PRODUCTS:
        return SEARCH
    if "maps" in words:
        return MAPS
    if "chrome" in words:
        return CHROME
    return OTHER


def _gemini_conversation(entry: dict[str, Any], products: list[str], header: str) -> str:
    """The id of the Gemini conversation an entry belongs to, from its link; "" for others."""
    if "gemini" not in " ".join([*products, header]).lower():
        return ""
    for detail in entry.get("details") or []:
        url = detail.get("url") if isinstance(detail, dict) else None
        match = _GEMINI_LINK.match(url) if isinstance(url, str) else None
        if match:
            return match.group(1)
    return ""


_BLOCKS = frozenset("p div h1 h2 h3 h4 h5 h6 ul ol table blockquote hr section".split())


class _PlainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.pre = 0
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag == "br":
            self.parts.append("\n")
        elif tag in ("td", "th"):
            at_start = not self.parts or self.parts[-1].endswith("\n")
            self.parts.append("| " if at_start else " | ")
        elif tag == "pre":
            self.pre += 1
            self.parts.append("\n")
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)
        elif tag in ("pre", "tr"):
            self.pre = max(0, self.pre - (tag == "pre"))
            self.parts.append("\n")
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data if self.pre else re.sub(r"\s+", " ", data))


def html_text(html: str) -> str:
    """Plain text of an HTML answer: paragraphs and list items on lines of their own, table
    cells between bars, code blocks as they are."""
    if not html.strip():
        return ""
    parser = _PlainText()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n (?=\S)", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _short(text: str, limit: int = 60) -> str:
    """The start of a prompt for a title: one line, cut at a word."""
    line = " ".join(text.split())
    if len(line) <= limit:
        return line or "conversation"
    cut = line[:limit].rsplit(" ", 1)[0] if " " in line[:limit] else line[:limit]
    return cut.rstrip(" ,.;:") + "…"


def _site(url: str) -> str:
    """The site a link leads to (Google's own redirects followed), when it is not Google's."""
    if not url.lower().startswith(("http://", "https://")):
        return ""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if re.search(r"(^|\.)google\.[a-z.]+$", host) and parsed.path == "/url":
        target = parse_qs(parsed.query).get("q", [""])[0]
        return _site(target) if target else ""
    host = re.sub(r"^(www\d?|m)\.", "", host)
    if not host or _GOOGLE_HOSTS.search(host):
        return ""
    return host


def _date(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _first_text(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return ""


def _fingerprint(chat: WaChat) -> str:
    digest = hashlib.sha256()
    for m in chat.messages:
        digest.update(f"{int(m.date.timestamp() * 1000)}|{m.sender}|{m.text}\n".encode())
    return digest.hexdigest()[:20]
