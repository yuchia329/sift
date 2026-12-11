"""Chat import commands of `python -m sift_agent`.

  chat-parse FILE    on the owner's Mac: read a WhatsApp or LINE export and print the parsed
                     chat as JSON (or, with --preview, only what was found)
  import-chat        on the server: store a parsed chat read from stdin (replaces an earlier
                     import of the same chat)
  chat-status        imported chats as JSON
  remove-chat ID     delete an imported chat
  chat-note ID       on the server: store the owner's note on what a chat is for, read from
                     stdin (empty removes it)
  dev-chats          load the fictional sample chats into a local index
  collect-whatsapp   on the owner's Mac: send new and changed chats and their files from
                     WhatsApp for Mac's database to import-bundle on the server, over SSH
  collect-imessage   on the owner's Mac: the same for Messages (iMessage and SMS), from
                     ~/Library/Messages (needs Full Disk Access for the terminal)
  collect-line       on the owner's Mac: the same for LINE, from the newest Finder backup
                     of the iPhone (chats on the skip list never leave the Mac)
  import-bundle      on the server: store the chats, histories and files collect-whatsapp,
                     collect-imessage, collect-line, collect-meta and collect-google send
  line-backup-check  on the owner's Mac: report what a Finder backup of the iPhone holds for
                     LINE, as masked folders, counts, sizes and table layouts only
  collect-meta       on the owner's Mac: send Instagram, Facebook and Threads from Meta's
                     data download: messages and their files as chats, the owner's likes,
                     saves, follows, posts, comments and searches as histories
  collect-google     on the owner's Mac: send Google Search, YouTube, Maps and Chrome
                     history from Google Takeout, as histories
  collect-photos     on the owner's Mac: send their photo library (iCloud Photos): images,
                     text read in them, video key frames and speech, Photos' details

`make import-chat FILE=…` pipes chat-parse on the Mac into import-chat on the server, so the
export file itself never leaves the Mac. Nothing here logs or prints message text; chat-parse
shows names only on the owner's own terminal.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .chats.model import APP_NAMES, APPS, EXPORT_APPS, KINDS, ChatMessage

COMMANDS = (
    "chat-parse",
    "import-chat",
    "chat-status",
    "remove-chat",
    "chat-note",
    "dev-chats",
    "collect-whatsapp",
    "collect-imessage",
    "collect-line",
    "import-bundle",
    "line-backup-check",
    "collect-meta",
    "collect-google",
    "collect-photos",
)
CHAT_ID = re.compile(r"[a-z][a-z0-9-]{0,39}")
MAX_PAYLOAD_BYTES = 256 * 1024 * 1024
MAX_MESSAGES = 2_000_000


def add_commands(commands: Any) -> None:
    parse = commands.add_parser("chat-parse", help="parse a WhatsApp or LINE export (on the Mac)")
    parse.add_argument("file", type=Path)
    parse.add_argument("--tz", required=True, help="the time zone the phone was in (IANA name)")
    parse.add_argument("--me", help="your name as the chat shows it")
    parse.add_argument("--title", help="the chat's name (default: from the file)")
    parse.add_argument("--app", choices=EXPORT_APPS, help="default: detected")
    parse.add_argument(
        "--date-order",
        choices=("mdy", "dmy"),
        default="mdy",
        help="for files whose dates never show it (default mdy)",
    )
    parse.add_argument("--preview", action="store_true", help="only show what was found")
    imp = commands.add_parser("import-chat", help="store a parsed chat read from stdin")
    imp.add_argument("--name", help="the chat's id (default: from the app and the chat's name)")
    commands.add_parser("chat-status", help="imported chats as JSON")
    remove = commands.add_parser("remove-chat", help="delete an imported chat")
    remove.add_argument("chat_id")
    remove.add_argument("--yes", action="store_true")
    note = commands.add_parser(
        "chat-note", help="note what a chat is for (the note is read from stdin; empty removes it)"
    )
    note.add_argument("chat_id")
    dev = commands.add_parser("dev-chats", help="load the sample chats into a local index")
    dev.add_argument("--data-dir", type=Path, required=True)
    collect = commands.add_parser(
        "collect-whatsapp", help="send WhatsApp for Mac's chats and files to the server"
    )
    collect.add_argument("--container", type=Path, help="WhatsApp's folder (default: the Mac's)")
    _collect_options(collect)
    imessage = commands.add_parser(
        "collect-imessage", help="send Messages' chats (iMessage, SMS) and files to the server"
    )
    imessage.add_argument(
        "--messages-dir", type=Path, help="Messages' folder (default: ~/Library/Messages)"
    )
    imessage.add_argument(
        "--address-book", type=Path, help="Contacts' folder, for names (default: the Mac's)"
    )
    _collect_options(imessage)
    line_collect = commands.add_parser(
        "collect-line", help="send LINE's chats and files from an iPhone backup to the server"
    )
    line_collect.add_argument("--root", type=Path, help="the backups' folder (default: Finder's)")
    line_collect.add_argument("--backup", type=int, default=1, help="which backup, newest first")
    line_collect.add_argument(
        "--list", action="store_true", help="list the chats with their names (your eyes only)"
    )
    line_collect.add_argument("--find", help="with --list: only chats whose name contains this")
    line_collect.add_argument(
        "--skip", action="append", default=[], help="never send this chat (an id from --list)"
    )
    line_collect.add_argument(
        "--unskip", action="append", default=[], help="take a chat off the skip list"
    )
    line_collect.add_argument(
        "--skip-none", action="store_true", help="start an empty skip list (send every chat)"
    )
    line_collect.add_argument("--skip-file", type=Path, help="where the skip list is kept")
    line_collect.add_argument(
        "--open-chats", action="store_true", help="also send open chats (communities)"
    )
    line_collect.add_argument(
        "--files-since", help="send only files of messages from this date on (YYYY-MM-DD)"
    )
    for option, extra in (
        ("--host", {"help": "the server's SSH host"}),
        ("--remote-command", {"help": "the import-bundle command on the server"}),
        ("--me", {"default": "Me", "help": "the sender name for your own messages"}),
        ("--state", {"type": Path, "help": "where to remember what was sent"}),
    ):
        line_collect.add_argument(option, **extra)  # type: ignore[arg-type]
    for flag, text in (
        ("--preview", "only count what would be sent"),
        ("--no-media", "send the chats only"),
        ("--all", "send every chat again"),
    ):
        line_collect.add_argument(flag, action="store_true", help=text)
    meta = commands.add_parser(
        "collect-meta",
        help="send Instagram, Facebook and Threads (messages, activity) from Meta's download",
    )
    meta.add_argument("paths", nargs="*", type=Path, help=".zip files or folders of the download")
    meta.add_argument(
        "--app",
        choices=("instagram", "facebook", "threads"),
        help="when the download does not say which",
    )
    meta.add_argument(
        "--check", action="store_true", help="counts, and the layout of files not read (no content)"
    )
    meta.add_argument(
        "--files-since", help="send only files of messages and posts from this date on"
    )
    meta.add_argument("--no-history", action="store_true", help="send the messages only")
    meta.add_argument("--no-chats", action="store_true", help="send the activity only")
    _list_and_skip_options(meta)
    _send_options(meta, me_default=None)
    google = commands.add_parser(
        "collect-google", help="send Google Search, YouTube, Maps and Chrome history (Takeout)"
    )
    google.add_argument("paths", nargs="*", type=Path, help=".zip files or folders of Takeout")
    google.add_argument(
        "--check", action="store_true", help="counts, and the layout of files not read (no content)"
    )
    _list_and_skip_options(google)
    _send_options(google, me_default="Me")
    google.set_defaults(no_media=True, files_since=None)
    photos = commands.add_parser(
        "collect-photos", help="send the photo library (iCloud Photos), new and changed items"
    )
    photos.add_argument(
        "--check", action="store_true", help="counts and timings only, sends nothing"
    )
    photos.add_argument(
        "--preview", action="store_true", help="show a few items as sent (your eyes only)"
    )
    photos.add_argument("--limit", type=int, help="at most this many items (newest first)")
    photos.add_argument("--since", help="only items from this date on (YYYY-MM-DD)")
    photos.add_argument("--only", choices=("photos", "videos", "screenshots"))
    photos.add_argument("--workers", type=int, default=3, help="items made at once (default 3)")
    photos.add_argument("--all", action="store_true", help="send every item again")
    photos.add_argument(
        "--prune", action="store_true", help="forget many photos deleted from Photos at once"
    )
    photos.add_argument(
        "--originals", action="store_true", help="also copy originals to the bucket (S3)"
    )
    photos.add_argument("--no-ocr", action="store_true", help="do not read text in images")
    photos.add_argument("--no-speech", action="store_true", help="do not transcribe videos")
    photos.add_argument(
        "--no-details", action="store_true", help="skip Photos' own details (osxphotos)"
    )
    photos.add_argument("--language", help="the speech's language for whisper (default zh)")
    photos.add_argument("--state", type=Path, help="the Mac's state file")
    photos.add_argument("--host", help="SSH host of the server")
    photos.add_argument("--remote-command", help="the server command (import-bundle)")
    commands.add_parser("import-bundle", help="store chats and files sent by collect-whatsapp")
    line = commands.add_parser(
        "line-backup-check", help="what an iPhone backup holds for LINE (layout only)"
    )
    line.add_argument("--root", type=Path, help="the backups' folder (default: Finder's)")
    line.add_argument("--backup", type=int, default=1, help="which backup, newest first")
    line.add_argument(
        "--names",
        action="store_true",
        help="print only the chats with the most photo messages, with their names (your eyes only)",
    )
    line.add_argument(
        "--last",
        type=int,
        default=0,
        help="with --names: also print this many newest messages of one of those chats",
    )
    line.add_argument("--chat", type=int, default=1, help="with --last: which chat, by rank")


def _list_and_skip_options(parser: Any) -> None:
    parser.add_argument(
        "--list", action="store_true", help="list the chats with their names (your eyes only)"
    )
    parser.add_argument("--find", help="with --list: only chats whose name contains this")
    parser.add_argument(
        "--skip", action="append", default=[], help="never send this chat (an id from --list)"
    )
    parser.add_argument(
        "--unskip", action="append", default=[], help="take a chat off the skip list"
    )
    parser.add_argument("--skip-file", type=Path, help="where the skip list is kept")


def _send_options(parser: Any, *, me_default: str | None) -> None:
    parser.add_argument("--host", help="the server's SSH host")
    parser.add_argument("--remote-command", help="the import-bundle command on the server")
    parser.add_argument(
        "--me", default=me_default, help="your name in the messages (default: found out)"
    )
    parser.add_argument("--state", type=Path, help="where to remember what was sent")
    parser.add_argument("--preview", action="store_true", help="only count what would be sent")
    parser.add_argument("--no-media", action="store_true", help="send the chats only")
    parser.add_argument("--all", action="store_true", help="send every chat again")


def _collect_options(collect: Any) -> None:
    collect.add_argument("--host", help="the server's SSH host")
    collect.add_argument("--remote-command", help="the import-bundle command on the server")
    collect.add_argument("--me", default="Me", help="the sender name for your own messages")
    collect.add_argument("--preview", action="store_true", help="only count what would be sent")
    collect.add_argument("--check", action="store_true", help="report the database layout")
    collect.add_argument("--no-media", action="store_true", help="send the chats only")
    collect.add_argument("--all", action="store_true", help="send every chat again")
    collect.add_argument("--state", type=Path, help="where to remember what was sent")


def run(args: argparse.Namespace) -> int:
    if args.command == "chat-parse":
        return _parse(args)
    if args.command == "dev-chats":
        return _dev_chats(args.data_dir)
    if args.command == "collect-whatsapp":
        return _collect_whatsapp(args)
    if args.command == "collect-imessage":
        return _collect_imessage(args)
    if args.command == "line-backup-check":
        return _line_backup_check(args)
    if args.command == "collect-line":
        return _collect_line(args)
    if args.command == "collect-meta":
        return _collect_meta(args)
    if args.command == "collect-google":
        return _collect_google(args)
    if args.command == "collect-photos":
        from .photos.collect import main as collect_photos

        if not args.check and not args.preview and not (args.host and args.remote_command):
            print("sift: --host and --remote-command are needed to send", file=sys.stderr)
            return 2
        return collect_photos(args)
    from pydantic import ValidationError

    from .config import EXIT_CONFIG, SyncSettings

    try:
        settings = SyncSettings()
    except ValidationError as exc:
        print(f"sift: configuration error: {exc.error_count()} problem(s)", file=sys.stderr)
        return EXIT_CONFIG
    from .mailcli import _setup_logging

    _setup_logging(settings)
    if args.command == "import-chat":
        return import_chat(settings.chat_index_path, sys.stdin.buffer, name=args.name)
    if args.command == "chat-status":
        return _status(settings.chat_index_path)
    if args.command == "import-bundle":
        return _import_bundle(settings)
    if args.command == "chat-note":
        return chat_note(settings.chat_index_path, args.chat_id, sys.stdin.buffer)
    if args.command == "remove-chat":
        return _remove(
            settings.chat_index_path, args.chat_id, assume_yes=args.yes, settings=settings
        )
    raise AssertionError(args.command)


# ----- on the Mac -----


def _line_backup_check(args: argparse.Namespace) -> int:
    from .chats.line_backup import BACKUP_ROOT, BackupError, check, find_backups, summary

    try:
        backups = find_backups(args.root or BACKUP_ROOT)
        if not backups:
            raise BackupError("no iPhone backups found (Finder > iPhone > Back Up Now)")
        if not 1 <= args.backup <= len(backups):
            raise BackupError(f"--backup must be between 1 and {len(backups)}")
        chosen = backups[args.backup - 1]
        password = None
        if chosen.encrypted:
            import getpass

            password = getpass.getpass("iPhone backup password (not shown, not stored): ")
            print("unlocking the backup (this takes about 10-30 seconds)…", file=sys.stderr)
        report = {"backups": summary(backups), "checked": args.backup}
        if args.last and not args.names:
            raise BackupError("--last needs --names (it prints names and messages)")
        if not 0 <= args.last <= 200:
            raise BackupError("--last must be between 1 and 200")
        report.update(
            check(chosen, password, names=args.names, last=args.last, chat_rank=args.chat)
        )
    except BackupError as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return 1
    if args.names:
        found = report.get("links", {})
        report = {"chats_with_most_photo_messages": found.get("chats_with_most_photo_messages", [])}
        print(json.dumps(report, indent=2, ensure_ascii=False))
        last = found.get("last_messages")
        if last:
            print(f"\nnewest messages of chat #{last['rank']}: {last['name']} ({last['type']})")
            print("\n".join(last["lines"]))
        elif args.last:
            print(f"\nno chat #{args.chat} among the chats with photo messages")
        return 0
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


_LINE_CHAT_ID = re.compile(r"line-[0-9a-f]{10}")


def _collect_line(args: argparse.Namespace) -> int:
    from .chats.collect import LINE_STATE_PATH, load_state
    from .chats.line_backup import BACKUP_ROOT, BackupError, find_backups
    from .chats.line_db import SKIP_PATH, load_skip, open_backup, save_skip

    skip_path = args.skip_file or SKIP_PATH
    state_path = args.state or LINE_STATE_PATH
    skip = load_skip(skip_path)
    if args.skip or args.unskip or args.skip_none:
        bad = [c for c in (*args.skip, *args.unskip) if not _LINE_CHAT_ID.fullmatch(c)]
        if bad:
            print("sift: a LINE chat id looks like line-3fa9c01d2e (see LIST=1)", file=sys.stderr)
            return 2
        chats = set(skip or ())
        chats |= set(args.skip)
        chats -= set(args.unskip)
        save_skip(chats, skip_path)
        print(f"Skip list: {len(chats)} chats never sent ({skip_path}).", file=sys.stderr)
        sent = {_chat_id_of_key(k) for k in load_state(state_path)["chats"]}
        for chat_id in sorted(set(args.skip) & sent):
            print(
                f"{chat_id} was sent before: remove it from SIFT with"
                f" make remove-chat CHAT={chat_id}",
                file=sys.stderr,
            )
        return 0
    since = None
    if args.files_since:
        try:
            since = datetime.fromisoformat(args.files_since).astimezone()
        except ValueError:
            print("sift: --files-since must be a date like 2026-12-01", file=sys.stderr)
            return 2
    if skip is None and not (args.list or args.preview):
        print(
            "sift: choose the LINE chats that must never be sent first. List them with"
            " make collect-line LIST=1 (FIND=word to narrow it), then"
            " make collect-line SKIP=<id>; or SKIP=none to send every chat.",
            file=sys.stderr,
        )
        return 1
    try:
        backups = find_backups(args.root or BACKUP_ROOT)
        if not backups:
            raise BackupError("no iPhone backups found (Finder > iPhone > Back Up Now)")
        if not 1 <= args.backup <= len(backups):
            raise BackupError(f"--backup must be between 1 and {len(backups)}")
        chosen = backups[args.backup - 1]
        when = chosen.date.strftime("%Y-%m-%d %H:%M") if chosen.date else "unknown date"
        print(f"Backup of {when} (iOS {chosen.ios}).", file=sys.stderr)
        password = None
        if chosen.encrypted:
            import getpass

            password = getpass.getpass("iPhone backup password (not shown, not stored): ")
            print("unlocking the backup (this takes about 10-30 seconds)…", file=sys.stderr)
        with open_backup(chosen, password) as source:
            if args.list:
                return _print_line_chats(source.summaries(skip or set()), args.find)
            chats, left_out = source.read_chats(
                me=args.me, skip=skip or set(), open_chats=args.open_chats, files_since=since
            )
            small = sum(1 for c in chats for f in c.files if f.small_only)
            print(
                f"Left out: {left_out['skipped_chats']} chats on the skip list,"
                f" {left_out['open_chats']} open chats"
                + ("" if args.open_chats else " (OPEN_CHATS=1 to send them)")
                + f". {small} photos and videos only have LINE's small copy in the backup.",
                file=sys.stderr,
            )
            return _send_chats(
                args,
                chats,
                "LINE",
                state_path,
                where="in the backup" + (f" from {since:%Y-%m-%d} on" if since else ""),
            )
    except BackupError as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return 1


_META_CHAT_ID = re.compile(
    r"(instagram|messenger|threads)-[0-9a-f]{10}|(instagram|facebook|threads)-activity"
)
DOWNLOADS = Path.home() / "Downloads"


def _downloads(
    paths: list[Path], prefixes: tuple[str, ...], what: str, variable: str
) -> list[Path] | None:
    """The paths given, or the matching .zip files in ~/Downloads; None (after saying so)
    when there are none."""
    if paths:
        return paths
    found = sorted(
        p
        for p in (DOWNLOADS.iterdir() if DOWNLOADS.is_dir() else [])
        if p.suffix.lower() == ".zip" and p.name.lower().startswith(prefixes)
    )
    if not found:
        print(
            f"sift: no {what} in {DOWNLOADS}: give its .zip files or folder, e.g."
            f" {variable}=~/Downloads/{prefixes[0]}….zip",
            file=sys.stderr,
        )
        return None
    print(f"Reading {len(found)} .zip file(s) from {DOWNLOADS}.", file=sys.stderr)
    return found


def _edit_skip_list(args: argparse.Namespace, path: Path, valid: Callable[[str], bool]) -> int:
    from .chats.line_db import load_skip, save_skip

    bad = [c for c in (*args.skip, *args.unskip) if not valid(c)]
    if bad:
        print("sift: not a chat id from LIST=1", file=sys.stderr)
        return 2
    chats = set(load_skip(path) or ())
    chats |= set(args.skip)
    chats -= set(args.unskip)
    save_skip(chats, path)
    print(f"Skip list: {len(chats)} chats never sent ({path}).", file=sys.stderr)
    for chat_id in sorted(set(args.skip)):
        print(
            f"If {chat_id} was sent before, remove it from SIFT with"
            f" make remove-chat CHAT={chat_id}",
            file=sys.stderr,
        )
    return 0


def _files_since(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value).astimezone()


def _collect_meta(args: argparse.Namespace) -> int:
    from .chats.archive import Archive, ArchiveError
    from .chats.collect import META_STATE_PATH, STATE_DIR
    from .chats.line_db import load_skip
    from .chats.meta_export import ZIP_PREFIXES, MetaDownload, MetaError

    skip_path = args.skip_file or STATE_DIR / "meta-skip.json"
    if args.skip or args.unskip:
        return _edit_skip_list(args, skip_path, lambda c: bool(_META_CHAT_ID.fullmatch(c)))
    try:
        since = _files_since(args.files_since)
    except ValueError:
        print("sift: --files-since must be a date like 2026-12-01", file=sys.stderr)
        return 2
    paths = _downloads(
        args.paths, ZIP_PREFIXES, "Instagram, Facebook or Threads download", "EXPORT"
    )
    if paths is None:
        return 1
    skip = load_skip(skip_path) or set()
    try:
        with Archive.open(paths, zip_prefixes=ZIP_PREFIXES) as archive:
            download = MetaDownload(archive, platform=args.app, describe=args.check)
            if args.list:
                return _print_chats(download.summaries(skip, me=args.me), args.find, "meta")
            chats = download.read(
                me=args.me,
                skip=skip,
                files_since=since,
                chats=not args.no_chats,
                history=not args.no_history,
            )
            if args.check:
                return _print_meta_check(download, chats)
            _print_skipped_folders(archive.skipped, ZIP_PREFIXES, sys.stderr)
            report = download.report
            owners = ", ".join(
                f"{platform}: {'found' if name else 'not found (give ME=)'}"
                for platform, name in sorted(report.owners.items())
            )
            print(
                f"Left out: {len(skip)} chats on the skip list,"
                f" {report.requests_left_out} message requests and filtered threads."
                f" Your name in the messages: {owners or 'no messages'}."
                f" {report.missing_files} files a message names are not in the download.",
                file=sys.stderr,
            )
            where = "in the download" + (f" from {since:%Y-%m-%d} on" if since else "")
            return _send_chats(args, chats, "Meta", args.state or META_STATE_PATH, where=where)
    except (ArchiveError, MetaError) as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return 1


def _print_skipped_folders(skipped: int, prefixes: tuple[str, ...], stream: Any) -> None:
    if skipped:
        print(
            f"Not read: {skipped} folder(s) beside the downloads, as their names do not start"
            f" with {', '.join(prefixes)} (name one in EXPORT= to read it).",
            file=stream,
        )


def _print_meta_check(download: Any, chats: list[Any]) -> int:
    from .chats.meta_export import PLATFORM_NAMES, PLATFORMS, ZIP_PREFIXES

    report = download.report
    print(
        "Download: "
        + ", ".join(
            f"{report.parts[p]} {PLATFORM_NAMES[p]} part(s)" for p in PLATFORMS if report.parts[p]
        )
        + f", {len(download.archive.members)} files."
    )
    _print_skipped_folders(download.archive.skipped, ZIP_PREFIXES, sys.stdout)
    threads = ", ".join(f"{app} {n} threads" for app, n in sorted(report.threads.items()))
    print(
        f"Messages: {threads or 'none'}; {report.requests_left_out} message requests and"
        f" filtered threads left out; {report.missing_files} files named but not in the"
        " download."
    )
    for app, shares in sorted(report.shares.items()):
        print(
            f"Posts shared in {app} chats: {shares['shared']}; {shares['with words']} with"
            f" their caption or text, {shares['with a post link']} with a link to the post."
        )
    for platform in PLATFORMS:
        counts = [(name, n) for (p, name), n in report.categories.items() if p == platform]
        if counts:
            listed = "; ".join(f"{name} {n}" for name, n in sorted(counts))
            print(f"{PLATFORM_NAMES[platform]} activity: {listed}.")
    total = sum(len(c.messages) for c in chats)
    print(f"In all: {len(chats)} chats and histories, {total} messages.")
    if report.repeated_files:
        print(f"Read already from another download (kept once): {report.repeated_files} file(s).")
    _print_layouts("Known files with nothing read (has the format changed?)", report.empty)
    _print_layouts("Files not read", report.unread)
    print(
        "\nNothing was sent. Meta's own folder and file names are shown; other names (the"
        " downloads' folders, chat folders, any with capitals, digits or dashes) are masked,"
        " and no names or messages are shown; glance over it before sharing it."
    )
    return 0


def _print_layouts(title: str, files: list[tuple[str, Any]]) -> None:
    if not files:
        return
    print(f"\n{title} ({len(files)}):" if "," not in title else f"\n{title}:")
    for path, layout in files:
        print(f"  {path}  {json.dumps(layout, ensure_ascii=False)[:300]}")


def _print_chats(chats: list[Any], find: str | None, _source: str) -> int:
    """The chats with names, for the owner's own terminal (never logged or sent)."""
    shown = [c for c in chats if not find or find.casefold() in c.name.casefold()]
    print(f"{'id':<22} {'messages':>8} {'files':>6}  {'newest':<10}  type, name")
    for c in shown:
        newest = c.newest.astimezone().strftime("%Y-%m-%d") if c.newest else "-"
        mark = "  [skipped]" if c.skipped else ""
        print(
            f"{c.chat_id:<22} {c.messages:>8} {c.files:>6}  {newest:<10}"
            f"  {c.app} {c.kind}, {c.name}{mark}"
        )
    print(f"\n{len(shown)} of {len(chats)}. Never send one: SKIP=<id>")
    return 0


def _collect_google(args: argparse.Namespace) -> int:
    from .chats.archive import Archive, ArchiveError
    from .chats.collect import GOOGLE_STATE_PATH, STATE_DIR
    from .chats.line_db import load_skip
    from .chats.takeout import SKIP_IDS, ZIP_PREFIXES, Takeout

    skip_path = args.skip_file or STATE_DIR / "google-skip.json"
    if args.skip or args.unskip:
        return _edit_skip_list(args, skip_path, lambda c: c in SKIP_IDS)
    paths = _downloads(args.paths, ZIP_PREFIXES, "Google Takeout", "TAKEOUT")
    if paths is None:
        return 1
    skip = load_skip(skip_path) or set()
    try:
        with Archive.open(paths, zip_prefixes=ZIP_PREFIXES) as archive:
            takeout = Takeout(archive, describe=args.check)
            every = takeout.read(me=args.me or "Me")
            chats = [c for c in every if c.chat_id not in skip]
            report = takeout.report
            if args.list:
                summaries = [
                    _Listed(
                        c.chat_id,
                        "history",
                        c.app,
                        c.title,
                        len(c.messages),
                        0,
                        max((m.date for m in c.messages), default=None),
                        c.chat_id in skip,
                    )
                    for c in every
                ]
                return _print_chats(summaries, args.find, "google")
            if report.activity_html:
                print(
                    f"sift: {report.activity_html} My Activity files came as HTML, which SIFT"
                    " cannot read: in Takeout, under My Activity, choose Multiple formats >"
                    " JSON, and export again.",
                    file=sys.stderr,
                )
            if args.check:
                listed = "; ".join(f"{h} {n}" for h, n in sorted(report.histories.items()))
                print(f"Histories: {listed or 'none'}.")
                if report.gemini_conversations:
                    print(
                        f"Gemini: {report.gemini_conversations} conversations,"
                        f" {report.gemini_messages} prompts and answers."
                    )
                _print_skipped_folders(archive.skipped, ZIP_PREFIXES, sys.stdout)
                print(
                    f"Left out: {report.ads_left_out} ads Google showed, {report.duplicates}"
                    f" records repeated in two files, {len(skip)} histories on the skip list."
                )
                shown = len(report.unread)
                more = (
                    f", the first {shown} of {report.other_json}"
                    if report.other_json > shown
                    else ""
                )
                _print_layouts(f"JSON files not read{more}", report.unread)
                print(
                    "\nNothing was sent. Folder names Takeout does not use in English are"
                    " masked, and no searches or titles are shown; glance over it before"
                    " sharing it."
                )
                return 0
            _print_skipped_folders(archive.skipped, ZIP_PREFIXES, sys.stderr)
            print(
                f"Left out: {report.ads_left_out} ads, {report.duplicates} repeated records,"
                f" {len(skip)} histories on the skip list.",
                file=sys.stderr,
            )
            return _send_chats(
                args, chats, "Google", args.state or GOOGLE_STATE_PATH, where="in Takeout"
            )
    except ArchiveError as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return 1


@dataclass(slots=True)
class _Listed:
    chat_id: str
    kind: str
    app: str
    name: str
    messages: int
    files: int
    newest: datetime | None
    skipped: bool


def _chat_id_of_key(key: str) -> str:
    from .chats.line_db import chat_id_for_key

    return chat_id_for_key(key)


def _print_line_chats(chats: list[Any], find: str | None) -> int:
    """The chats with names, for the owner's own terminal (never logged or sent)."""
    shown = [c for c in chats if not find or find.casefold() in c.name.casefold()]
    print(f"{'id':<16} {'messages':>8} {'photos':>6}  {'newest':<10}  type, name")
    for c in shown:
        newest = c.newest.astimezone().strftime("%Y-%m-%d") if c.newest else "-"
        mark = "  [skipped]" if c.skipped else ""
        print(
            f"{c.chat_id:<16} {c.messages:>8} {c.photos:>6}  {newest:<10}  {c.kind}, {c.name}{mark}"
        )
    print(f"\n{len(shown)} of {len(chats)} chats. Never send one: make collect-line SKIP=<id>")
    return 0


def _parse(args: argparse.Namespace) -> int:
    from .chats.exports import ExportError, guess_me, parse_export, payload, read_export, summary

    try:
        tz = ZoneInfo(args.tz)
    except (ZoneInfoNotFoundError, ValueError):
        print(f"sift: unknown time zone {args.tz!r}", file=sys.stderr)
        return 2
    try:
        text, title_hint = read_export(args.file)
        chat = parse_export(
            text,
            tz=tz,
            title_hint=args.title or title_hint,
            app=args.app,
            date_order=args.date_order,
        )
    except (ExportError, OSError) as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return 1
    if args.title:
        chat.title = args.title
    me = guess_me(chat, args.me)
    if args.me and me is None:
        print(
            f"sift: nobody in this chat is called {args.me!r}. Senders: "
            + ", ".join(name for name, _ in chat.senders().most_common(10)),
            file=sys.stderr,
        )
        return 1
    for line in summary(chat, me):
        print(line, file=sys.stderr)
    if not args.preview:
        json.dump(payload(chat, me=me), sys.stdout, ensure_ascii=False, separators=(",", ":"))
    return 0


def _collect_whatsapp(args: argparse.Namespace) -> int:
    from .chats.collect import STATE_PATH
    from .chats.whatsapp_db import (
        CONTAINER,
        DATABASE,
        WhatsAppError,
        check,
        read_chats,
        read_contacts,
        snapshot,
    )

    container = args.container or CONTAINER
    try:
        with snapshot(container / DATABASE) as conn:
            if args.check:
                print(json.dumps(check(conn, container), indent=2))
                return 0
            chats = read_chats(conn, container, me=args.me, contacts=read_contacts(container))
    except WhatsAppError as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return 1
    return _send_chats(args, chats, "WhatsApp", args.state or STATE_PATH)


def _collect_imessage(args: argparse.Namespace) -> int:
    from .chats.collect import IMESSAGE_STATE_PATH
    from .chats.imessage_db import (
        ADDRESS_BOOK,
        DATABASE,
        MESSAGES_DIR,
        MessagesError,
        check,
        read_chats,
        read_contacts,
        snapshot,
    )

    folder = args.messages_dir or MESSAGES_DIR
    try:
        with snapshot(folder / DATABASE) as conn:
            if args.check:
                print(json.dumps(check(conn, folder), indent=2))
                return 0
            contacts = read_contacts(args.address_book or ADDRESS_BOOK)
            chats = read_chats(conn, folder, me=args.me, contacts=contacts)
    except MessagesError as exc:
        print(f"sift: {exc}", file=sys.stderr)
        return 1
    if not contacts:
        print(
            "Contacts could not be read: people show as phone numbers or addresses.",
            file=sys.stderr,
        )
    return _send_chats(args, chats, "Messages", args.state or IMESSAGE_STATE_PATH)


def _send_chats(
    args: argparse.Namespace,
    chats: list[Any],
    label: str,
    state_path: Path,
    *,
    where: str = "downloaded on this Mac",
) -> int:
    from .chats.collect import load_state, plan, run_remote

    state = load_state(state_path)
    planned = plan(chats, state, everything=args.all)
    files = [f for p in planned for f in p.files]
    print(
        f"{label}: {len(chats)} chats, {sum(len(c.messages) for c in chats)} messages,"
        f" {sum(len(c.file_refs) for c in chats)} files"
        f" ({sum(len(c.files) for c in chats)} {where}).",
        file=sys.stderr,
    )
    print(
        f"To send: {sum(p.send_chat for p in planned)} new or changed chats, {len(files)} files"
        f" ({_size_of(files) / 2**20:.0f} MB).",
        file=sys.stderr,
    )
    if args.preview or not planned:
        return 0
    if not args.host or not args.remote_command:
        print("sift: --host and --remote-command are needed to send", file=sys.stderr)
        return 2
    report = run_remote(
        args.host,
        args.remote_command,
        planned,
        state,
        me=args.me or "Me",
        media=not args.no_media,
        state_path=state_path,
    )
    server = report.server
    print(
        f"Sent {report.chats} chats ({report.messages} messages) and {report.files} files"
        f" ({report.file_bytes / 2**20:.0f} MB). Server: {server.get('new_files', 0)} new files,"
        f" {server.get('forgotten', 0)} forgotten.",
        file=sys.stderr,
    )
    if report.skipped_large or report.unreadable:
        print(
            f"Skipped {report.skipped_large} files over the size limit and"
            f" {report.unreadable} that could not be read.",
            file=sys.stderr,
        )
    if report.error:
        print(f"sift: {report.error}. Run it again to send the rest.", file=sys.stderr)
        return 1
    return 0


def _size_of(files: list[Any]) -> int:
    total = 0
    for file in files:
        if hasattr(file, "size"):  # a file inside an iPhone backup
            total += file.size
            continue
        try:
            total += file.path.stat().st_size
        except OSError:
            pass
    return total


# ----- on the server -----


def _import_bundle(settings: Any) -> int:
    import os

    from .chats.bundle import import_bundle

    # The pipe carries the protocol: anything else written to stdout (logs) goes to stderr.
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    try:
        return import_bundle(settings, sys.stdin.buffer, out)
    finally:
        out.close()


def import_chat(path: Path, source: Any, *, name: str | None = None) -> int:
    from .chats.index import ChatIndex

    raw = source.read(MAX_PAYLOAD_BYTES + 1)
    if not raw:
        print("sift: nothing to import (the chat could not be read on the Mac)", file=sys.stderr)
        return 1
    if len(raw) > MAX_PAYLOAD_BYTES:
        print("sift: the chat is too large to import", file=sys.stderr)
        return 1
    try:
        chat = parse_payload(json.loads(raw))
    except (ValueError, TypeError, KeyError) as exc:
        print(f"sift: not a parsed chat: {exc}", file=sys.stderr)
        return 1
    chat_id = name or chat_id_for(chat["app"], chat["title"])
    if not CHAT_ID.fullmatch(chat_id):
        print("sift: the name must be lowercase letters, digits and hyphens", file=sys.stderr)
        return 2
    index = ChatIndex.open(path)
    try:
        me = chat["me"]
        senders = {m.sender for m in chat["messages"]}
        if me is None:
            me = next((known for known in index.known_me(chat["app"]) if known in senders), None)
        result = index.replace_chat(
            chat_id,
            app=chat["app"],
            title=chat["title"],
            is_group=chat["is_group"],
            me=me,
            messages=chat["messages"],
            history=chat["history"],
        )
        index.optimize()
    finally:
        index.close()
    action = (
        f"replaced {result.replaced} messages from the last import" if result.replaced else "new"
    )
    print(
        f"Imported {APP_NAMES[chat['app']]} chat {chat_id}: {result.messages} messages"
        f" in {result.chunks} conversations ({action})."
    )
    if me is None:
        print(
            "Which sender is you is not known, so 'sent by me' questions will not work for"
            ' this chat. Import it again with ME="your name as the chat shows it".'
        )
    print(f"Remove it with: make remove-chat CHAT={chat_id}")
    return 0


def parse_payload(data: Any) -> dict[str, Any]:
    """Check an upload strictly: it comes over SSH from the owner's Mac, but is still input."""
    from .chats.exports import PAYLOAD_FORMAT

    if not isinstance(data, dict) or data.get("format") != PAYLOAD_FORMAT:
        raise ValueError(f"expected format {PAYLOAD_FORMAT}")
    app = data["app"]
    if app not in APPS:
        raise ValueError(f"unknown app {app!r}")
    title = data.get("title") or ""
    me = data.get("me")
    if not isinstance(title, str) or not (me is None or isinstance(me, str)):
        raise ValueError("title and me must be text")
    rows = data["messages"]
    if not isinstance(rows, list) or not rows or len(rows) > MAX_MESSAGES:
        raise ValueError("messages must be a non-empty list")
    messages = []
    for row in rows:
        ms, sender, text, kind = row
        if not isinstance(ms, int) or not isinstance(sender, str) or not isinstance(text, str):
            raise ValueError("a message must be [ms, sender, text, kind]")
        if kind not in KINDS:
            raise ValueError(f"unknown message kind {kind!r}")
        messages.append(
            ChatMessage(datetime.fromtimestamp(ms / 1000, UTC), sender[:200], text, kind)
        )
    return {
        "app": app,
        "title": title[:200],
        "is_group": bool(data.get("is_group")),
        "history": data.get("history") is True,
        "me": me[:200] if me else None,
        "messages": messages,
    }


def chat_id_for(app: str, title: str) -> str:
    """ "whatsapp-sam-rivera"; a name with no Latin letters gets a short hash instead."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:24].strip("-")
    if not slug:
        slug = hashlib.sha256(title.encode()).hexdigest()[:8]
    return f"{app}-{slug}"


def _status(path: Path) -> int:
    from .chats.index import ChatIndex

    index = ChatIndex.open_readonly(path)
    if index is None:
        print(json.dumps({"chats": []}))
        return 0
    try:
        chats = [
            {
                "id": c.id,
                "app": c.app,
                "title": c.title,
                "group": c.is_group,
                "history": c.history,
                "messages": c.messages,
                "oldest": c.oldest.date().isoformat() if c.oldest else None,
                "newest": c.newest.date().isoformat() if c.newest else None,
                "imported": c.imported_at.isoformat(timespec="minutes") if c.imported_at else None,
                "me_known": c.me is not None,
                "note": c.note or None,
            }
            for c in index.overview()
        ]
    finally:
        index.close()
    print(json.dumps({"chats": chats}, indent=2, ensure_ascii=False))
    return 0


def chat_note(path: Path, chat_id: str, source: Any) -> int:
    """Store the owner's note on a chat. Search by meaning picks it up at the next sync,
    which embeds the chat's stretches again with it."""
    from .chats.index import NOTE_MAX_CHARS, ChatIndex

    raw = source.read(4 * NOTE_MAX_CHARS + 1)
    if len(raw) > 4 * NOTE_MAX_CHARS:
        print(f"sift: a note holds up to {NOTE_MAX_CHARS} characters", file=sys.stderr)
        return 2
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        print("sift: the note is not UTF-8 text", file=sys.stderr)
        return 2
    if len(text) > NOTE_MAX_CHARS:
        print(f"sift: a note holds up to {NOTE_MAX_CHARS} characters", file=sys.stderr)
        return 2
    if not path.exists():
        print("sift: no chat has been imported yet", file=sys.stderr)
        return 1
    index = ChatIndex.open(path)
    try:
        stored = index.set_note(chat_id, text)
    finally:
        index.close()
    if stored is None:
        print(f"sift: no imported chat {chat_id!r} (see make chat-status)", file=sys.stderr)
        return 1
    if stored:
        print(
            f"Saved the note on chat {chat_id}. Search by meaning uses it once the sync job has"
            " embedded the chat again (make embed-status shows the progress)."
        )
    else:
        print(f"Removed the note on chat {chat_id}.")
    return 0


def _remove(path: Path, chat_id: str, *, assume_yes: bool, settings: Any = None) -> int:
    from .chats.index import ChatIndex

    index = ChatIndex.open(path)
    try:
        known = index.chat_names()
        if chat_id not in known:
            print(f"sift: no imported chat {chat_id!r} (see make chat-status)", file=sys.stderr)
            return 1
        if not assume_yes:
            answer = input(f"Delete chat {chat_id} and its messages from SIFT? [y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                print("Nothing deleted.")
                return 1
        removed = index.remove_chat(chat_id)
        index.optimize()
    finally:
        index.close()
    files = _remove_chat_media(settings, chat_id) if settings is not None else 0
    print(f"Removed chat {chat_id} ({removed} messages, {files} files).")
    return 0


def _dev_chats(data_dir: Path) -> int:
    from .chats.demo import load_demo
    from .media.demo import load_demo_media

    path = data_dir / "chats.db"
    counts = load_demo(path)
    files = load_demo_media(
        path,
        data_dir / "media.db",
        data_dir / "media" / "previews",
        data_dir / "media" / "large",
    )
    print(
        f"Loaded {len(counts) + 1} sample chats ({sum(counts.values())} messages, plus a choir"
        f" group with {len(files)} photos of sheet music) into {path}"
    )
    return 0


def _remove_chat_media(settings: Any, chat_id: str) -> int:
    """Forget the chat's files; those no other chat or email has are deleted (originals in
    storage too, when it is configured)."""
    from .media.index import MediaIndex
    from .media.library import MediaConfigError, MediaLibrary, open_library

    if not settings.media_index_path.exists():
        return 0
    try:
        library = open_library(settings)
    except MediaConfigError:
        library = MediaLibrary(
            MediaIndex.open(settings.media_index_path), previews=settings.media_previews_dir
        )
    try:
        forgotten = library.index.remove_refs("chat", chat_id)
        if library.objects is not None:
            library.collect_garbage()
        return forgotten
    finally:
        library.index.close()
