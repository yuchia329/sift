"""collect-meta: Instagram, Facebook and Threads from Meta's data download, on fictional
downloads: an Instagram .zip and a Facebook folder in Meta's 2024-2025 layout, and the three
unpacked side by side in one folder, Threads' in the layouts guides describe."""

from __future__ import annotations

import json
import os
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sift_agent.__main__ import main
from sift_agent.chats.archive import Archive, ArchiveError
from sift_agent.chats.collect import load_state, plan, send
from sift_agent.chats.index import ChatIndex
from sift_agent.chats.meta_export import ZIP_PREFIXES, MetaDownload, MetaError, fix_text
from sift_agent.chats.tools import ChatTools
from sift_agent.media.index import MediaIndex, MediaQuery
from sift_agent.scope import list_places

from .test_chats import run_tool
from .test_whatsapp_collect import Server, jpeg, settings_for

T = int(datetime(2026, 11, 2, 12, 0, tzinfo=UTC).timestamp())
IG = "your_instagram_activity"
FB = "your_facebook_activity"
AMY_THREAD = f"{IG}/messages/inbox/amyw_123456789"
AMY_PHOTO = f"{AMY_THREAD}/photos/111_1.jpg"
POST_PHOTO = "media/posts/202511/p1.jpg"


def meta(text: str) -> str:
    """Text as Meta writes it: each UTF-8 byte as a Latin-1 character."""
    return text.encode("utf-8").decode("latin-1")


def _instagram_files() -> dict[str, Any]:
    return {
        f"{AMY_THREAD}/message_1.json": {
            "participants": [{"name": "Amy W"}, {"name": "Alex Chen"}],
            "messages": [
                {
                    "sender_name": "Alex Chen",
                    "timestamp_ms": (T + 300) * 1000,
                    "content": "You sent an attachment.",
                    "photos": [{"uri": AMY_PHOTO, "creation_timestamp": T + 300}],
                },
                {
                    "sender_name": "Amy W",
                    "timestamp_ms": (T + 200) * 1000,
                    "content": "Amy W sent an attachment.",
                    "share": {
                        "link": "https://www.instagram.com/p/ABC123/",
                        "share_text": meta("Sunset ukulele cover 🌅"),
                        "original_content_owner": "ukulele.daily",
                    },
                },
                {
                    "sender_name": "Amy W",
                    "timestamp_ms": (T + 100) * 1000,
                    "content": meta("今晚吃拉麵嗎？ café"),
                },
                {
                    "sender_name": "Alex Chen",
                    "timestamp_ms": (T + 50) * 1000,
                    "content": "oops",
                    "is_unsent": True,
                },
            ],
            "title": "Amy W",
            "is_still_participant": True,
            "thread_path": "inbox/amyw_123456789",
        },
        f"{IG}/messages/inbox/hikers_987654321/message_1.json": {
            "participants": [{"name": "Alex Chen"}, {"name": "Amy W"}, {"name": "Ben"}],
            "messages": [
                {"sender_name": "Ben", "timestamp_ms": (T + 900) * 1000, "content": "Trail at 7?"},
                {"sender_name": "Alex Chen", "timestamp_ms": (T + 960) * 1000, "content": "in"},
            ],
            "title": meta("Weekend hikers 🥾"),
        },
        f"{IG}/messages/message_requests/spammer_1/message_1.json": {
            "participants": [{"name": "Crypto Guy"}, {"name": "Alex Chen"}],
            "messages": [
                {"sender_name": "Crypto Guy", "timestamp_ms": T * 1000, "content": "Invest now"}
            ],
        },
        f"{IG}/likes/liked_posts.json": {
            "likes_media_likes": [
                {
                    "title": "ukulele.daily",
                    "string_list_data": [
                        {
                            "href": "https://www.instagram.com/reel/DAbc_12-xY/?igsh=MTd4bXN5",
                            "value": meta("👍"),
                            "timestamp": T - 86400,
                        }
                    ],
                },
                {
                    "title": "ramen.tokyo",
                    "string_list_data": [
                        {"href": "https://www.instagram.com/p/X2/", "timestamp": T - 3600}
                    ],
                },
            ]
        },
        f"{IG}/saved/saved_posts.json": {
            "saved_saved_media": [
                {
                    "title": "guitar.lessons",
                    "string_map_data": {
                        "Saved on": {
                            "href": "https://www.instagram.com/p/Y/",
                            "timestamp": T - 7200,
                        }
                    },
                }
            ]
        },
        "connections/followers_and_following/following.json": {
            "relationships_following": [
                {
                    "title": "justinguitar",
                    "string_list_data": [
                        {"href": "https://www.instagram.com/justinguitar", "timestamp": T - 999}
                    ],
                }
            ]
        },
        "connections/followers_and_following/followers_1.json": [
            {"title": "", "string_list_data": [{"value": "a.follower", "timestamp": T}]}
        ],
        "connections/followers_and_following/recent_follow_requests.json": [
            {"timestamp": T, "label_values": [{"label": "Username", "value": "a.stranger"}]}
        ],
        f"{IG}/comments/post_comments_1.json": [
            {
                "string_map_data": {
                    "Comment": {"value": "so good"},
                    "Media Owner": {"value": "ramen.tokyo"},
                    "Time": {"timestamp": T - 500},
                }
            }
        ],
        f"{IG}/content/posts_1.json": [
            {
                "media": [
                    {"uri": POST_PHOTO, "creation_timestamp": T - 400, "title": "Open mic night"}
                ],
                "title": "",
                "creation_timestamp": T - 400,
            }
        ],
        "logged_information/recent_searches/word_or_phrase_searches.json": {
            "searches_keyword": [
                {
                    "string_map_data": {
                        "Search": {"value": "fingerstyle"},
                        "Time": {"timestamp": T - 300},
                    }
                }
            ]
        },
        "ads_information/ads_and_topics/videos_watched.json": {
            "impressions_history_videos_watched": [
                {
                    "string_map_data": {
                        "Author": {"value": "ukulele.daily"},
                        "Time": {"timestamp": T - 200},
                    }
                }
            ]
        },
        "preferences/your_topics/your_topics.json": {
            "topics_your_topics": [{"string_map_data": {"Name": {"value": "Acoustic guitars"}}}]
        },
        "personal_information/personal_information/personal_information.json": {
            "profile_user": [
                {
                    "string_map_data": {
                        "Name": {"value": "Alex Chen"},
                        "Email": {"value": "alex@example.com"},
                    }
                }
            ]
        },
        f"{IG}/mystery/new_feature.json": {"brand_new": [{"secret_value": "hidden words"}]},
    }


def _facebook_files() -> dict[str, Any]:
    return {
        f"{FB}/messages/inbox/bobsmith_555/message_1.json": {
            "participants": [{"name": "Bob Smith"}, {"name": "Alex Chen"}],
            "messages": [
                {
                    "sender_name": "Bob Smith",
                    "timestamp_ms": (T + 50) * 1000,
                    "content": "Band practice Thursday?",
                },
                {"sender_name": "Alex Chen", "timestamp_ms": (T + 80) * 1000, "content": "Yes!"},
            ],
            "title": "Bob Smith",
            "thread_type": "Regular",
        },
        f"{FB}/comments_and_reactions/likes_and_reactions_1.json": [
            {
                "timestamp": T - 50,
                "data": [{"reaction": {"reaction": "LIKE", "actor": "Alex Chen"}}],
                "title": "Alex Chen liked Bob Smith's post.",
            }
        ],
        f"{FB}/comments_and_reactions/comments.json": {
            "comments_v2": [
                {
                    "timestamp": T - 40,
                    "data": [
                        {
                            "comment": {
                                "timestamp": T - 40,
                                "comment": "See you there!",
                                "author": "Alex Chen",
                            }
                        }
                    ],
                    "title": "Alex Chen commented on Bob Smith's post.",
                }
            ]
        },
        "logged_information/search/your_search_history.json": {
            "searches_v2": [
                {
                    "timestamp": T - 30,
                    "data": [{"text": "jazz bar taipei"}],
                    "title": "Alex Chen searched Facebook",
                }
            ]
        },
        f"{FB}/saved_items_and_collections/your_saved_items.json": {
            "saves_v2": [
                {
                    "timestamp": T - 20,
                    "title": "Alex Chen saved a link.",
                    "attachments": [
                        {
                            "data": [
                                {
                                    "external_context": {
                                        "name": "Learn barre chords",
                                        "url": "https://l.facebook.com/l.php?u=https%3A%2F%2F"
                                        "www.justinguitar.com%2Fbarre&h=AT0",
                                    }
                                }
                            ]
                        }
                    ],
                }
            ]
        },
        f"{FB}/pages/pages_you've_liked.json": {
            "page_likes_v2": [{"name": "Taipei Jazz Festival", "timestamp": T - 10}]
        },
    }


THREADS_PHOTO = "media/posts/202511/t1.jpg"


def _threads_files() -> dict[str, Any]:
    """Threads' own download, in the layouts guides describe: a threads/ folder with
    text_post_app_* lists, and your_activity_across_threads/ with data lists."""
    return {
        "threads/threads_and_replies.json": {
            "text_post_app_text_posts": [
                {
                    "media": [
                        {
                            "uri": THREADS_PHOTO,
                            "creation_timestamp": T - 600,
                            "title": meta("New song draft 🎸"),
                        }
                    ],
                    "title": "",
                },
                {"media": [], "title": "Writing a birthday song", "creation_timestamp": T - 500},
            ]
        },
        "threads/liked_threads.json": {
            "text_post_app_media_likes": [
                {
                    "title": "",
                    "string_list_data": [
                        {
                            "href": "https://www.threads.com/@guitar.daily/post/Cabc",
                            "timestamp": T - 700,
                        }
                    ],
                }
            ]
        },
        "threads/saved_threads.json": {
            "text_post_app_saved_posts": [
                {
                    "title": "songwriting.tips",
                    "string_map_data": {
                        "Saved on": {
                            "href": "https://www.threads.net/@songwriting.tips/post/Cdef",
                            "timestamp": T - 800,
                        }
                    },
                }
            ]
        },
        "threads/following.json": {
            "text_post_app_text_post_app_following": [
                {
                    "title": "",
                    "string_list_data": [
                        {
                            "href": "https://www.threads.com/@justinguitar",
                            "value": "justinguitar",
                            "timestamp": T - 900,
                        }
                    ],
                }
            ]
        },
        "threads/followers.json": {
            "text_post_app_text_post_app_followers": [
                {
                    "title": "",
                    "string_list_data": [
                        {
                            "href": "https://www.threads.com/@a.fan",
                            "value": "a.fan",
                            "timestamp": T,
                        }
                    ],
                }
            ]
        },
        "your_activity_across_threads/reposts.json": {
            "data": [
                {
                    "timestamp": T - 1000,
                    "string_map_data": {"Author": {"value": "lofi.beats"}},
                }
            ]
        },
    }


def make_threads_folder(folder: Path) -> Path:
    root = folder / "threads-alexchen-2026-12-09-QwE"
    for name, data in _threads_files().items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data))
    (root / THREADS_PHOTO).parent.mkdir(parents=True, exist_ok=True)
    (root / THREADS_PHOTO).write_bytes(jpeg("red"))
    return root


def make_instagram_folder(folder: Path) -> Path:
    """Instagram's download unpacked, with Threads' posts in its own threads folder too."""
    root = folder / "instagram-alexchen-2026-12-09-AbCd"
    files = _instagram_files()
    files[f"{IG}/threads/threads_and_replies.json"] = _threads_files()[
        "threads/threads_and_replies.json"
    ]
    for name, data in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data))
    for name, color in ((AMY_PHOTO, "blue"), (POST_PHOTO, "green")):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(jpeg(color))
    return root


@pytest.fixture
def unpacked(tmp_path: Path) -> Path:
    """Three downloads unpacked side by side in one folder, as Finder unzips them, with an
    unrelated folder beside them."""
    folder = tmp_path / "data"
    folder.mkdir()
    make_instagram_folder(folder)
    make_facebook_folder(folder)
    make_threads_folder(folder)
    (folder / "notes").mkdir()
    (folder / "notes" / "liked_posts.json").write_text('[{"title": "not a download"}]')
    (folder / ".DS_Store").write_bytes(b"\0")
    return folder


def make_instagram_zip(folder: Path) -> Path:
    path = folder / "instagram-alexchen-2026-12-09-AbCd.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in _instagram_files().items():
            archive.writestr(name, json.dumps(data))  # ASCII escapes, as Meta writes
        archive.writestr(AMY_PHOTO, jpeg("blue"))
        archive.writestr(POST_PHOTO, jpeg("green"))
    return path


def make_facebook_folder(folder: Path) -> Path:
    root = folder / "facebook-alexchen-2026-12-09-XyZ"
    for name, data in _facebook_files().items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data))
    return root


@pytest.fixture
def downloads(tmp_path: Path) -> list[Path]:
    folder = tmp_path / "downloads"
    folder.mkdir()
    return [make_instagram_zip(folder), make_facebook_folder(folder)]


def by_id(chats: list[Any]) -> dict[str, Any]:
    return {c.chat_id: c for c in chats}


def texts(chat: Any) -> list[str]:
    return [m.text for m in chat.messages]


def test_fix_text_undoes_metas_encoding() -> None:
    assert fix_text(meta("拉麵 café 🥾")) == "拉麵 café 🥾"
    assert fix_text("拉麵 already fine") == "拉麵 already fine"
    assert fix_text("café") == "café"  # real Latin-1 text is left alone
    assert fix_text({meta("ключ"): [meta("ü")]}) == {"ключ": ["ü"]}


def test_messages_become_chats_with_their_files(downloads: list[Path]) -> None:
    with Archive.open(downloads) as archive:
        download = MetaDownload(archive)
        chats = download.read()
        report = download.report
        amy = next(c for c in chats if c.title == "Amy W")
        assert amy.files[0].read()[:2] == b"\xff\xd8"  # read only now, from the zip

    threads = [c for c in chats if not c.history]
    assert sorted((c.app, c.title, c.is_group) for c in threads) == [
        ("instagram", "Amy W", False),
        ("instagram", "Weekend hikers 🥾", True),
        ("messenger", "Bob Smith", False),
    ]
    assert report.owners == {"instagram": "Alex Chen", "facebook": "Alex Chen"}
    assert report.requests_left_out == 1
    amy = next(c for c in threads if c.title == "Amy W")
    assert amy.me == "Alex Chen"
    assert texts(amy) == [
        "今晚吃拉麵嗎？ café",
        "[shared a post by ukulele.daily] Sunset ukulele cover 🌅 (instagram.com/p/ABC123)",
        "[photo]",
    ]  # the unsent message and "sent an attachment" are gone
    assert [m.kind for m in amy.messages] == ["text", "text", "media"]
    assert len(amy.files) == 1 and amy.file_refs == {"111_1.jpg"}
    photo = amy.files[0]
    assert photo.mime == "image/jpeg" and photo.name == "photo.jpg"
    assert photo.date == amy.messages[-1].date  # read_chat matches files to messages by time
    assert all("Invest" not in t for c in chats for t in texts(c))


def test_activity_becomes_one_history_per_app(downloads: list[Path]) -> None:
    with Archive.open(downloads) as archive:
        download = MetaDownload(archive)
        chats = by_id(download.read())
        report = download.report

    instagram = chats["instagram-activity"]
    assert instagram.history and instagram.title == "Instagram activity"
    lines = {(m.sender, m.text) for m in instagram.messages}
    # Post links stay, without scheme or query (igsh= says who shared it)
    assert ("ukulele.daily", "[you liked a post] 👍 (instagram.com/reel/DAbc_12-xY)") in lines
    assert ("ramen.tokyo", "[you liked a post] (instagram.com/p/X2)") in lines
    assert ("guitar.lessons", "[you saved a post] (instagram.com/p/Y)") in lines
    assert ("justinguitar", "[you follow]") in lines
    assert ("Alex Chen", "[your comment] Comment: so good · Media Owner: ramen.tokyo") in lines
    assert ("Alex Chen", "[your post] Open mic night") in lines
    assert ("Alex Chen", "[photo]") in lines  # the post's photo, sent with it
    assert ("Alex Chen", "[you searched] fingerstyle") in lines
    assert ("ukulele.daily", "[you watched a video]") in lines
    assert ("Alex Chen", "[a topic Instagram links to you] Acoustic guitars") in lines
    assert len(instagram.files) == 1 and instagram.files[0].date == datetime.fromtimestamp(
        T - 400, UTC
    )
    assert ("a.follower", "[follows you]") in lines
    assert all("alex@example.com" not in m.text for c in chats.values() for m in c.messages)

    facebook = chats["facebook-activity"]
    lines = {(m.sender, m.text) for m in facebook.messages}
    assert (
        "Alex Chen",
        "[you saved] Alex Chen saved a link. · name: Learn barre chords (justinguitar.com)",
    ) in lines
    assert ("Taipei Jazz Festival", "[you like or follow this page]") in lines
    assert any("jazz bar taipei" in text for _, text in lines)
    assert any("See you there!" in text for _, text in lines)
    assert any(text.startswith("[you reacted]") for _, text in lines)
    assert report.categories[("instagram", "liked posts")] == 2
    assert [path for path, _ in report.unread if "mystery" in path or "aaaaaaa" in path]


def test_skip_list_files_since_and_only_some_parts(downloads: list[Path]) -> None:
    with Archive.open(downloads) as archive:
        download = MetaDownload(archive)
        every = by_id(download.read())
        amy_id = next(i for i, c in every.items() if c.title == "Amy W")
        chats = by_id(
            download.read(
                skip={amy_id, "facebook-activity"},
                files_since=datetime.fromtimestamp(T, UTC),
            )
        )
        assert amy_id not in chats and "facebook-activity" not in chats
        assert chats["instagram-activity"].files == []  # the post is from before T
        assert chats["instagram-activity"].file_refs == {"p1.jpg"}
        assert all(not c.history for c in download.read(history=False))
        assert all(c.history for c in download.read(chats=False))


def test_a_download_that_does_not_say_whose_it_is(tmp_path: Path) -> None:
    root = tmp_path / "export"
    (root / "messages" / "inbox" / "amy_1").mkdir(parents=True)
    (root / "messages" / "inbox" / "amy_1" / "message_1.json").write_text(
        json.dumps({"participants": [{"name": "A"}], "messages": []})
    )
    with Archive.open([root]) as archive, pytest.raises(MetaError, match="APP=instagram"):
        MetaDownload(archive)
    with Archive.open([root]) as archive:
        assert (
            MetaDownload(archive, platform="facebook").platform(
                next(iter(archive.members.values()))
            )
            == "facebook"
        )
    with pytest.raises(ArchiveError):
        with Archive.open([tmp_path / "missing.zip"]):
            pass


def test_a_folder_of_downloads_is_read_as_its_zips_only(downloads: list[Path]) -> None:
    folder = downloads[0].parent
    (folder / "search.json").write_text('[{"timestamp": 1, "title": "not from Meta"}]')
    with Archive.open([folder], zip_prefixes=("instagram-",)) as archive:
        assert all(m.source == 0 for m in archive.members.values())
        assert not any("search.json" == m.path for m in archive.members.values())
        assert any(m.path.startswith(IG) for m in archive.members.values())


def test_activity_only_still_knows_the_owner(downloads: list[Path]) -> None:
    with Archive.open(downloads) as archive:
        chats = by_id(MetaDownload(archive).read(chats=False))
    assert chats["instagram-activity"].me == "Alex Chen"
    assert chats["facebook-activity"].me == "Alex Chen"


def test_downloads_unpacked_side_by_side_are_read_apart(unpacked: Path) -> None:
    with Archive.open([unpacked], zip_prefixes=ZIP_PREFIXES) as archive:
        assert archive.skipped == 1  # notes/: not a download
        assert not any(m.path.startswith("notes/") for m in archive.members.values())
        download = MetaDownload(archive)
        chats = by_id(download.read())
        report = download.report
        amy = next(c for c in chats.values() if c.title == "Amy W")
        assert amy.files[0].read()[:2] == b"\xff\xd8"
        threads = chats["threads-activity"]
        assert [f.read()[:2] for f in threads.files] == [b"\xff\xd8"]

    assert report.parts == {"instagram": 1, "facebook": 1, "threads": 1}
    assert sorted((c.app, c.title) for c in chats.values() if not c.history) == [
        ("instagram", "Amy W"),
        ("instagram", "Weekend hikers 🥾"),
        ("messenger", "Bob Smith"),  # Facebook's, though Instagram's is in the same folder
    ]
    facebook = {m.text for m in chats["facebook-activity"].messages}
    assert "[you like or follow this page]" in facebook
    instagram = {m.text for m in chats["instagram-activity"].messages}
    assert "[you like or follow this page]" not in instagram
    assert all("song" not in text for text in instagram)  # Threads' posts are Threads'

    assert threads.app == "threads" and threads.title == "Threads activity" and threads.history
    assert threads.me == "Alex Chen"  # from Instagram's profile
    lines = [(m.sender, m.text) for m in threads.messages]
    assert lines.count(("Alex Chen", "[your post] New song draft 🎸")) == 1  # in two downloads
    assert ("Alex Chen", "[your post] Writing a birthday song") in lines
    assert ("Alex Chen", "[photo]") in lines
    liked = ("guitar.daily", "[you liked a post] (threads.com/@guitar.daily/post/Cabc)")
    assert liked in lines  # the account, from the link
    saved = "[you saved a post] (threads.com/@songwriting.tips/post/Cdef)"
    assert ("songwriting.tips", saved) in lines
    assert ("justinguitar", "[you follow]") in lines
    assert ("lofi.beats", "[you reposted]") in lines
    assert lines.count(("a.fan", "[follows you]")) == 1
    assert report.categories[("threads", "posts")] == 2


def _new_format_files() -> dict[str, Any]:
    """Meta's newer layouts: label_values records, names in vec lists, plain string lists,
    and files known only by their JSON's top-level key."""
    a = "logged_information/other_logged_information"
    return {
        f"{FB}/connections/friends/your_friends.json": {
            "friends_v2": [{"name": "Bob Smith", "timestamp": T - 100}]
        },
        "apps_and_websites_off_of_facebook/connected_apps.json": {
            "installed_apps_v2": [
                {"name": "Spotify", "added_timestamp": T - 90, "category": "active"}
            ]
        },
        f"{FB}/pages/pages_and_profiles_you_follow.json": {
            "pages_followed_v2": [
                {"timestamp": T - 80, "data": [{"name": "Blue Note"}], "title": "Blue Note"}
            ]
        },
        f"{FB}/stories/archived_stories.json": {
            "archived_stories_v2": [
                {
                    "timestamp": T - 70,
                    "attachments": [{"data": [{"media": {"uri": "media/stories/s1.jpg"}}]}],
                    "title": "",
                }
            ]
        },
        f"{FB}/posts/your_uncategorized_photos.json": {
            "other_photos_v2": [{"uri": "media/other/o1.jpg", "creation_timestamp": T - 60}]
        },
        f"{a}/ads_interests.json": {"topics_v2": ["Jazz", "Guitars"]},
        "ads_information/other_categories_used_to_reach_you.json": {
            "media": [],
            "label_values": [{"label": "Name", "vec": [{"value": "Musicians"}]}],
        },
        f"{FB}/search/your_search_history.json": [
            {
                "timestamp": T - 50,
                "media": [],
                "label_values": [{"label": "Search", "value": "drum lessons"}],
            }
        ],
        "logged_information/recent_searches/places_searches.json": {
            "timestamp": T - 40,
            "media": [],
            "label_values": [{"label": "Search", "value": "vinyl store", "timestamp_value": 1}],
        },
        f"{FB}/posts/posts_you're_not_interested_in.json": [
            {"timestamp": T, "label_values": [{"label": "Post", "value": "not mine"}]}
        ],
        "preferences/preferences/reels_preferences.json": {
            "media": [],
            "label_values": [{"label": "Autoplay", "value": "On"}],
        },
    }


def test_newer_layouts_and_files_known_by_their_keys(tmp_path: Path) -> None:
    root = tmp_path / "facebook-alexchen-2026-12-09-Ab1"
    for name, data in _new_format_files().items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(json.dumps(data))
    for photo in ("media/stories/s1.jpg", "media/other/o1.jpg"):
        (root / photo).parent.mkdir(parents=True, exist_ok=True)
        (root / photo).write_bytes(jpeg("blue"))
    with Archive.open([root], zip_prefixes=ZIP_PREFIXES) as archive:
        download = MetaDownload(archive, describe=True)
        chats = by_id(download.read())
        history = chats["facebook-activity"]
        assert len(history.files) == 2  # the story's photo and the uncategorized one
    report = download.report
    lines = {(m.sender, m.text) for m in history.messages}
    assert ("Bob Smith", "[you are friends]") in lines
    assert ("Spotify", "[an app or site you use with Facebook]") in lines
    assert ("Blue Note", "[you like or follow this page]") in lines
    texts = {text for _, text in lines}
    assert {"[your story]", "[your post]"} <= texts  # photos with no words: kept for the file
    assert "[a topic Facebook links to you] Jazz" in texts
    assert "[a topic Facebook links to you] Guitars" in texts
    assert "[a topic Facebook links to you] Musicians" in texts
    assert "[you searched] drum lessons" in texts
    assert "[you searched] vinyl store" in texts
    assert all("not mine" not in text and "Autoplay" not in text for text in texts)
    unread = [path for path, _ in report.unread]
    assert "your_facebook_activity/posts/posts_you're_not_interested_in.json" in unread
    assert "preferences/preferences/reels_preferences.json" in unread
    assert report.empty == [] and report.repeated_files == 0


def _lv(label: str, value: str) -> dict[str, str]:
    return {"label": meta(label), "value": meta(value)}


def _group(title: str, *fields: dict[str, Any]) -> dict[str, Any]:
    """A titled group of fields, as Meta nests them: {"title": …, "dict": [{"dict": […]}]}."""
    return {"title": meta(title), "dict": [{"title": "", "dict": list(fields)}]}


def _people_and_places_files() -> tuple[dict[str, Any], dict[str, Any]]:
    """Instagram's and Facebook's (in Chinese, as the owner's account writes it) files about
    people, stories, places, events and Marketplace, in Meta's 2025 layouts."""
    owner = _group(
        "Owner",
        _lv("URL", "https://www.instagram.com/hiking.club"),
        _lv("Name", "Hiking Club"),
        _lv("Username", "hiking.club"),
    )
    hashtags = _group("Hashtags", _lv("Name", "#trail"))
    instagram = {
        f"{IG}/story_interactions/stories_viewed.json": [
            {
                "timestamp": T - 10,
                "media": [],
                "label_values": [
                    _lv("Caption", "Sunrise at the ridge"),
                    hashtags,
                    owner,
                ],
            }
        ],
        f"{IG}/story_interactions/polls.json": [
            {
                "timestamp": T - 9,
                "media": [],
                "label_values": [
                    _lv("Question", "Which trail next?"),
                    _lv("Option 1", "North ridge"),
                    _lv("Option 1 font size", "18"),
                    _lv("Color", "#ffffff"),
                    _lv("Anonymous poll", "false"),
                    owner,
                ],
            }
        ],
        f"{IG}/story_interactions/quizzes.json": [
            {
                "timestamp": T - 8,
                "media": [],
                "label_values": [
                    _lv("Question", "Highest peak in Taiwan?"),
                    {"title": "Media", "dict": [{"title": "", "dict": [hashtags, owner]}]},
                ],
            }
        ],
        "connections/followers_and_following/close_friends.json": {
            "timestamp": T - 7,
            "media": [],
            "label_values": [
                _lv("URL", "https://www.instagram.com/amyw"),
                _lv("Name", "Amy W"),
                _lv("Username", "amyw"),
            ],
        },
        "logged_information/past_instagram_insights/reels.json": {
            "organic_insights_reels": [
                {
                    "title": "",
                    "string_map_data": {
                        "Caption": {"value": "my reel", "timestamp": T - 6},
                        "Instagram Plays": {"value": "120", "timestamp": T - 6},
                    },
                }
            ]
        },
    }
    seller = _group("賣家", _lv("名稱", "Chen Bikes"))
    facebook = {
        "connections/friends/sent_friend_requests.json": {
            "sent_requests_v2": [{"name": meta("Bob Smith"), "timestamp": T - 20}]
        },
        "connections/friends/received_friend_requests.json": {
            "received_requests_v2": [{"name": meta("林小美"), "timestamp": T - 19}]
        },
        "logged_information/interactions/profile_visits.json": [
            {"timestamp": T - 18, "media": [], "label_values": [_lv("名稱", "Bob Smith")]}
        ],
        "logged_information/interactions/groups_and_events_you've_visited.json": [
            {"timestamp": T - 17, "media": [], "label_values": [_lv("名稱", "台北爵士樂社")]}
        ],
        f"{FB}/events/your_event_invitation_links.json": [
            {
                "media": [],
                "label_values": [
                    _lv("仍然有效的連結", "是"),
                    {
                        "title": meta("事件"),
                        "dict": [
                            {
                                "title": "",
                                "dict": [
                                    _lv("名稱", "Jazz night"),
                                    {"label": meta("開始時間"), "timestamp_value": T - 16},
                                    _lv("網址", "https://www.facebook.com/events/1/"),
                                ],
                            }
                        ],
                    },
                ],
            }
        ],
        f"{FB}/posts/places_you_have_been_tagged_in.json": [
            {
                "media": [],
                "label_values": [
                    {"label": meta("造訪時間"), "timestamp_value": T - 15},
                    _group("地標", _lv("名稱", "象山")),
                ],
            }
        ],
        f"{FB}/your_places/cities_you_have_checked_into.json": {
            "media": [],
            "label_values": [{"label": meta("城市"), "vec": [{"value": meta("台北")}]}],
        },
        "logged_information/interactions/items_viewed.json": [
            {
                "timestamp": T - 14,
                "media": [],
                "label_values": [_lv("標題", "Road bike"), _lv("價格", "NT$8,000"), seller],
            }
        ],
        f"{FB}/facebook_marketplace/conversations_you_had_as_a_buyer.json": [
            {
                "timestamp": T - 13,
                "media": [],
                "label_values": [
                    _lv("商品標題", "Road bike"),
                    _lv("買家已允許通話", "否"),
                    _group("買家", _lv("名稱", "Alex Chen")),
                    seller,
                ],
            }
        ],
        f"{FB}/saved_items_and_collections/collections.json": [
            {
                "timestamp": T - 12,
                "media": [],
                "label_values": [
                    _lv("標題", "Trips"),
                    {
                        "title": meta("儲存次數"),
                        "dict": [
                            {
                                "title": "",
                                "dict": [_lv("已看過", "否"), _lv("標題", "Alishan sunrise")],
                            }
                        ],
                    },
                ],
            }
        ],
        f"{FB}/posts/your_posts__check_ins__photos_and_videos_1.json": [
            {"timestamp": T - 11, "data": [{"post": meta("Back from the mountains")}]}
        ],
        "personal_information/profile_information/profile_information.json": {
            "profile_v2": {"name": {"full_name": meta("Alex Chen")}}
        },
    }
    return instagram, facebook


def test_people_stories_places_and_marketplace(tmp_path: Path) -> None:
    instagram_files, facebook_files = _people_and_places_files()
    parts = []
    for folder, files in (
        ("instagram-alexchen-2026-12-09-Ab1", instagram_files),
        ("facebook-alexchen-2026-12-09-Cd2", facebook_files),
    ):
        root = tmp_path / folder
        for name, data in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(json.dumps(data))
        parts.append(root)
    with Archive.open(parts, zip_prefixes=ZIP_PREFIXES) as archive:
        download = MetaDownload(archive)
        chats = by_id(download.read())
    report = download.report

    instagram = {(m.sender, m.text) for m in chats["instagram-activity"].messages}
    # The story's owner, not the hashtag before it; poll colors and font sizes left out
    viewed = "[you viewed a story] Caption: Sunrise at the ridge · Name: #trail · Name: Hiking Club"
    assert ("hiking.club", viewed) in instagram
    assert (
        "hiking.club",
        "[you answered a story] Question: Which trail next? · Option 1: North ridge · "
        "Name: Hiking Club",
    ) in instagram
    quiz = next(t for s, t in instagram if "Highest peak" in t)
    assert ("hiking.club", quiz) in instagram  # the owner inside the quiz's Media group
    assert ("amyw", "[on your close friends list] Amy W") in instagram
    assert all("my reel" not in t for _, t in instagram)  # reach numbers, not a post
    assert report.categories[("instagram", "posts")] == 0

    facebook = {(m.sender, m.text) for m in chats["facebook-activity"].messages}
    assert ("Bob Smith", "[you sent a friend request]") in facebook
    assert ("林小美", "[sent you a friend request]") in facebook
    assert ("Bob Smith", "[you visited a profile]") in facebook
    assert ("台北爵士樂社", "[you visited a group or event]") in facebook
    assert ("Alex Chen", "[an event] Jazz night") in facebook  # "link still valid" left out
    assert ("Alex Chen", "[you were tagged at a place] 象山") in facebook
    assert ("Alex Chen", "[a city you checked into] 台北") in facebook
    assert (
        "Alex Chen",
        "[you looked at an item for sale] 標題: Road bike · 價格: NT$8,000 · 名稱: Chen Bikes",
    ) in facebook
    assert ("Chen Bikes", "[you messaged a seller] Road bike") in facebook
    assert ("Alex Chen", "[your saved collection] 標題: Trips · 標題: Alishan sunrise") in facebook
    event = next(m for m in chats["facebook-activity"].messages if "Jazz night" in m.text)
    assert event.date == datetime.fromtimestamp(T - 16, UTC)  # the event's start
    assert sorted(path for path, _ in report.unread) == [
        "logged_information/past_instagram_insights/reels.json",  # reach numbers
        "personal_information/profile_information/profile_information.json",  # names only
    ]
    assert report.empty == []


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        ("https://www.instagram.com/p/C8xYz12AbCd/?igsh=MTd4", "instagram.com/p/C8xYz12AbCd"),
        ("https://instagram.com/reels/DAbc_12-xY", "instagram.com/reel/DAbc_12-xY"),
        ("https://m.instagram.com/tv/B1x2/", "instagram.com/tv/B1x2"),
        ("https://www.threads.net/@a.b/post/Cxyz?xmt=1", "threads.com/@a.b/post/Cxyz"),
        ("https://www.instagram.com/ukulele.daily/", ""),  # a profile: the sender says it
        ("https://www.instagram.com/stories/amy/3311/", ""),  # gone after a day
        ("https://instagram.com.evil.example/p/C8xYz12AbCd/", ""),
        ("https://www.instagram.com/accounts/password/reset/confirm/?token=x", ""),
        ("instagram.com/p/C8xYz12AbCd", ""),  # not a link Meta writes
    ],
)
def test_post_links_keep_only_the_post(url: str, kept: str) -> None:
    from sift_agent.chats.meta_export import _post_link
    from sift_agent.mail.sanitize import sanitize_text

    assert _post_link(url) == kept
    if kept:  # the server's cleaning leaves it alone: no scheme, no www.
        assert sanitize_text(f"[you saved a post] ({kept})", history=False).endswith(f"({kept})")


def test_threads_reach_the_server(unpacked: Path, tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    state = load_state(tmp_path / "state.json")
    with Archive.open([unpacked], zip_prefixes=ZIP_PREFIXES) as archive:
        chats = MetaDownload(archive).read(skip={"instagram-activity", "facebook-activity"})
        server = Server(settings)
        report = send(plan(chats, state), state, me="Me", stdin=server.stdin, stdout=server.stdout)
        server.join()
        assert server.code == 0 and report.error is None

    index = ChatIndex.open_readonly(settings.chat_index_path)
    assert index is not None
    overview = {c.id: c for c in index.overview()}
    assert overview["threads-activity"].app == "threads" and overview["threads-activity"].history
    tools = ChatTools(index)
    assert "threads-activity: Threads activity (Threads, history" in run_tool(
        tools, "list_chats", {}
    )
    assert "Threads (1 history)" in tools.prompt_section()
    places = {p.id: p for p in list_places(None, tools)}
    assert places["chat:threads"].detail == "1 history"
    index.close()


def test_cli_check_of_downloads_side_by_side(
    unpacked: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(_cli([unpacked], tmp_path, "--check")) == 0
    out = capsys.readouterr().out
    assert "1 Instagram part(s), 1 Facebook part(s), 1 Threads part(s)" in out
    assert "Not read: 1 folder(s) beside the downloads" in out
    assert "Threads activity: " in out and "reposts 1" in out
    assert "Threads activity: " in out and "followers 1" in out
    assert "Read already from another download (kept once): 1 file(s)." in out
    assert "Known files with nothing read" not in out
    for private in ("Amy", "alexchen", "song", "guitar.daily", "a.fan", "notes"):
        assert private not in out


def test_links_inside_a_folder_are_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "secret.json"
    outside.write_text("{}")
    root = tmp_path / "instagram-x"
    root.mkdir()
    (root / "liked_posts.json").symlink_to(outside)
    with Archive.open([root]) as archive:
        assert archive.members == {}
        assert archive.find("../secret.json") is None


def test_chats_and_histories_reach_the_server(downloads: list[Path], tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    state = load_state(tmp_path / "state.json")
    with Archive.open(downloads) as archive:
        chats = MetaDownload(archive).read()
        server = Server(settings)
        report = send(plan(chats, state), state, me="Me", stdin=server.stdin, stdout=server.stdout)
        server.join()
        assert server.code == 0 and report.error is None
        assert report.chats == 5 and report.files == 2
        assert plan(chats, state) == []

    index = ChatIndex.open_readonly(settings.chat_index_path)
    assert index is not None
    overview = {c.id: c for c in index.overview()}
    assert overview["instagram-activity"].history and overview["facebook-activity"].history
    assert overview["instagram-activity"].me == "Alex Chen"
    tools = ChatTools(index)
    listed = run_tool(tools, "list_chats", {})
    assert "instagram-activity: Instagram activity (Instagram, history of the user's own" in listed
    assert "Weekend hikers 🥾 (Instagram, group, 2 people)" in listed  # 2 wrote in it
    ranked = run_tool(
        tools,
        "count_chat_messages",
        {"chat": "instagram-activity", "group_by": "sender"},
    )
    assert "ukulele.daily: 2" in ranked
    prompt = tools.prompt_section()
    assert "Instagram (2 chats, 1 history)" in prompt and "histories of the user's own" in prompt
    places = {p.id: p for p in list_places(None, tools)}
    assert places["chat:instagram"].detail == "2 chats, 1 history"
    assert places["chat:facebook"].detail == "1 history"
    index.close()

    media = MediaIndex.open_readonly(settings.media_index_path)
    assert media is not None
    owners = {h.owner for h in media.search(MediaQuery(source="chat"), limit=10).hits}
    media.close()
    assert "instagram-activity" in owners and len(owners) == 2
    raw = b"".join(p.read_bytes() for p in (tmp_path / "server").rglob("*") if p.is_file())
    assert b"Invest now" not in raw and b"alex@example.com" not in raw


def _cli(paths: list[Path], tmp_path: Path, *extra: str) -> list[str]:
    return [
        "collect-meta",
        *map(str, paths),
        "--skip-file",
        str(tmp_path / "skip.json"),
        "--state",
        str(tmp_path / "state.json"),
        "--host",
        "server",
        "--remote-command",
        "import-bundle",
        *extra,
    ]


def test_cli_check_shows_no_content(
    downloads: list[Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(_cli(downloads, tmp_path, "--check")) == 0
    out = capsys.readouterr().out
    assert "1 Instagram part(s), 1 Facebook part(s)" in out
    assert "instagram 2 threads" in out and "messenger 1 threads" in out
    assert "liked posts 2" in out and "Nothing was sent" in out
    assert "your_instagram_activity/mystery/new_feature.json" in out  # Meta's own words
    shares = "Posts shared in instagram chats: 1; 1 with their caption or text, 1 with a link"
    assert shares in out
    assert "connections/followers_and_following/recent_follow_requests.json" in out
    assert '"brand_new"' in out and "str" in out
    private_words = ("Amy", "amyw", "拉麵", "fingerstyle", "ukulele", "hidden words", "alexchen")
    for private in (*private_words, "a.stranger", "a.follower"):
        assert private not in out


def test_cli_list_skip_and_preview(
    downloads: list[Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(_cli(downloads, tmp_path, "--list", "--find", "amy")) == 0
    out = capsys.readouterr().out
    assert "Amy W" in out and "Bob Smith" not in out
    amy_id = next(word for word in out.split() if word.startswith("instagram-"))

    assert main(_cli(downloads, tmp_path, "--skip", "Amy W")) == 2
    assert main(_cli(downloads, tmp_path, "--skip", amy_id)) == 0
    assert os.stat(tmp_path / "skip.json").st_mode & 0o077 == 0
    capsys.readouterr()

    assert main(_cli(downloads, tmp_path, "--preview")) == 0
    err = capsys.readouterr().err
    assert "Meta: 4 chats" in err and "1 chats on the skip list" in err
    assert "Amy" not in err
