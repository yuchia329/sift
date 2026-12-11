"""Search by meaning: the vector store, the sync pass, the service protocol and the tool.

A fake embedder stands in for the model (words hashed into a vector), so these tests need
no model files. `make eval-mail-meaning` runs the real model.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from sift_agent.chats.demo import OWNER, TZ, WHATSAPP_SAM, load_demo
from sift_agent.chats.exports import guess_me, parse_export
from sift_agent.chats.index import ChatIndex, ChatQuery
from sift_agent.chats.tools import ChatTools
from sift_agent.chats.topic_demo import load_topic_demo
from sift_agent.config import SyncSettings
from sift_agent.mail.demo import ACCOUNT_ID, load_demo_mailbox
from sift_agent.mail.index import MailIndex
from sift_agent.mail.model import Address, MailItem
from sift_agent.mail.tools import MailTools
from sift_agent.semantic import mail_pass
from sift_agent.semantic.chat_pass import HEAD_MARK, chat_parts, embed_chats
from sift_agent.semantic.client import EmbedClient, EmbedUnavailable
from sift_agent.semantic.mail_pass import embed_mail, mail_parts
from sift_agent.semantic.model import DIMS
from sift_agent.semantic.search import MeaningSearch
from sift_agent.semantic.service import serve
from sift_agent.semantic.store import VectorReader, VectorWriter, quantize

# Words that mean the same thing share a slot, so "dentist" finds "dental" like a model would.
SYNONYMS = {
    "dentist": "dental",
    "teeth": "dental",
    "noodle": "ramen",
    "noodles": "ramen",
    "牙医": "dental",
    "hotel": "stay",
    "staying": "stay",
    "reservation": "stay",
    "hiking": "hike",
    "trail": "hike",
}


_SPACES = str.maketrans(":.()", "    ")


class FakeEmbedder:
    model_id = "fake-1"

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.fail = False

    def embed(self, texts: list[str], kind: str = "document") -> np.ndarray:
        if self.fail:
            raise EmbedUnavailable("embedding service unavailable (ConnectionRefusedError)")
        self.calls.append((kind, len(texts)))
        out = np.zeros((len(texts), DIMS), dtype=np.float32)
        for row, text in enumerate(texts):
            for word in text.lower().translate(_SPACES).split():
                word = SYNONYMS.get(word, word)
                slot = int(hashlib.sha256(word.encode()).hexdigest(), 16) % DIMS
                out[row, slot] += 1.0
            out[row, 0] += 0.01  # never all zero
        return out / np.linalg.norm(out, axis=1, keepdims=True)


@pytest.fixture
def index(tmp_path: Path) -> MailIndex:
    load_demo_mailbox(tmp_path / "index.db")
    return MailIndex.open(tmp_path / "index.db")


@pytest.fixture
def fake() -> FakeEmbedder:
    return FakeEmbedder()


def embed_all(index: MailIndex, path: Path, fake: FakeEmbedder) -> mail_pass.PassReport:
    store = VectorWriter.open(path, fake.model_id)
    try:
        return embed_mail(index, store, fake, deadline=time.monotonic() + 60)
    finally:
        store.close()


# ----- splitting email into parts -----


def test_a_short_email_is_one_part_with_its_subject_and_sender() -> None:
    parts = mail_parts("Rent reminder", "Maple Grove", "Rent is due on the 1st.", promotion=False)
    assert parts == ["Rent reminder\nMaple Grove\nRent is due on the 1st."]


def test_a_long_email_has_two_parts_and_a_promotion_one() -> None:
    body = " ".join(f"word{i}" for i in range(2000))
    parts = mail_parts("Long", "Sam", body, promotion=False)
    assert len(parts) == 2 and all(p.startswith("Long\nSam\n") for p in parts)
    assert len(mail_parts("Sale", "Shop", body, promotion=True)) == 1


def test_chinese_text_is_cut_by_characters_not_by_spaces() -> None:
    body = "我们" * 600  # 1,200 characters: about 1,200 tokens
    first = mail_parts("通知", "王老师", body, promotion=False)[0]
    assert len(first) < 500


# ----- the store -----


def test_vectors_round_trip_as_int8_and_an_item_scores_as_its_best_part(tmp_path: Path) -> None:
    writer = VectorWriter.open(tmp_path / "v.db", "m1")
    a, b, c = np.eye(3, DIMS, dtype=np.float32)
    writer.put("mail", [(1, 10, "d1", np.stack([a, b])), (2, 10, "d2", c[None, :])])
    writer.close()
    reader = VectorReader(tmp_path / "v.db")

    assert reader.search("mail", b) == [(1, pytest.approx(1.0)), (2, pytest.approx(0.0))]
    assert reader.search("mail", c, among=[2]) == [(2, pytest.approx(1.0))]
    assert reader.search("mail", c, among=[99]) == []
    assert reader.count("mail") == 2 and reader.model_id == "m1"
    assert quantize(np.array([[1.0, -1.0, 0.5]])).tolist() == [[127, -127, 64]]


def test_another_model_starts_the_store_over(tmp_path: Path) -> None:
    writer = VectorWriter.open(tmp_path / "v.db", "m1")
    writer.put("mail", [(1, 10, "d", np.eye(1, DIMS, dtype=np.float32))])
    writer.close()
    writer = VectorWriter.open(tmp_path / "v.db", "m2")
    assert writer.known("mail") == {}
    writer.close()


def test_the_reader_sees_new_vectors_after_its_reload_interval(tmp_path: Path) -> None:
    now = [0.0]
    writer = VectorWriter.open(tmp_path / "v.db", "m1")
    writer.put("mail", [(1, 10, "d", np.eye(1, DIMS, dtype=np.float32))])
    reader = VectorReader(tmp_path / "v.db", clock=lambda: now[0])
    assert len(reader.search("mail", np.eye(1, DIMS)[0])) == 1
    writer.put("mail", [(2, 10, "d", np.eye(1, DIMS, dtype=np.float32))])

    assert len(reader.search("mail", np.eye(1, DIMS)[0])) == 1  # not yet re-read
    now[0] += 61
    assert len(reader.search("mail", np.eye(1, DIMS)[0])) == 2
    writer.close()


def test_a_missing_store_has_nothing(tmp_path: Path) -> None:
    reader = VectorReader(tmp_path / "nothing.db")
    assert reader.count("mail") == 0 and reader.search("mail", np.ones(DIMS)) == []


# ----- the sync pass -----


def test_the_pass_embeds_everything_once_then_only_changes(
    index: MailIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    first = embed_all(index, tmp_path / "v.db", fake)
    assert first.embedded == first.total == index.message_count() and first.pending == 0

    calls = len(fake.calls)
    again = embed_all(index, tmp_path / "v.db", fake)
    assert again.embedded == 0 and len(fake.calls) == calls

    # Re-indexed with the same text: new stamp, no new vectors. Changed text: new vectors.
    now = datetime.now(UTC)
    same = MailItem(
        provider_id="demo-19", date=now, subject="Your verification code",
        sender=Address("Ledger Bank", "alerts@ledgerbank.example"),
        body="Your Ledger Bank verification code is 482910. It expires in 10 minutes. Never"
        " share this code.",
    )  # fmt: skip
    changed = MailItem(provider_id="demo-28", date=now, subject="Package room closed", body="x")
    index.upsert(ACCOUNT_ID, [same, changed])
    third = embed_all(index, tmp_path / "v.db", fake)
    assert (third.embedded, third.unchanged) == (1, 1)

    index.delete(ACCOUNT_ID, ["demo-28"])
    assert embed_all(index, tmp_path / "v.db", fake).removed == 1


def test_personal_email_goes_first_and_a_backlog_continues_next_run(
    tmp_path: Path, fake: FakeEmbedder
) -> None:
    index = MailIndex.open(tmp_path / "index.db")
    index.ensure_account("a", "gmail", "A")
    now = datetime.now(UTC)
    items = [
        MailItem(
            provider_id=f"p{i}", date=now - timedelta(days=i), subject=f"deal {i}", body="sale",
            category="promotions",
        )
        for i in range(10)
    ] + [
        MailItem(provider_id=f"m{i}", date=now - timedelta(days=50 + i), subject=f"note {i}")
        for i in range(10)
    ]  # fmt: skip
    index.upsert("a", items)
    clock = [0.0]

    def tick() -> float:
        clock[0] += 1.0
        return clock[0]

    store = VectorWriter.open(tmp_path / "v.db", fake.model_id)
    report = embed_mail(index, store, fake, deadline=2.5, clock=tick)
    first_ids = set(store.known("a" and "mail"))
    store.close()
    assert report.embedded == 8 and report.pending == 12  # one batch of 8 before the deadline
    personal = {r[0] for r in index._read("SELECT id FROM mail_messages WHERE category IS NULL")}
    assert first_ids <= personal  # the older personal email before the newer promotions

    rest = embed_all(index, tmp_path / "v.db", fake)
    assert rest.embedded == 12 and rest.pending == 0


def test_the_pass_stops_quietly_when_the_service_fails(
    index: MailIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    fake.fail = True
    report = embed_all(index, tmp_path / "v.db", fake)
    assert report.error == "EmbedUnavailable" and report.embedded == 0
    assert report.pending == report.total


# ----- the service and its client -----


@pytest.fixture
def service(tmp_path: Path, fake: FakeEmbedder):
    path = Path("/tmp") / f"sift-embed-test-{time.time_ns()}.sock"  # short: AF_UNIX limit
    thread = threading.Thread(target=serve, args=(fake,), kwargs={"path": path, "idle_s": 1.0})
    thread.daemon = True
    thread.start()
    for _ in range(100):
        if path.exists():
            break
        time.sleep(0.01)
    yield path
    path.unlink(missing_ok=True)


def test_the_client_gets_vectors_from_the_service(service: Path, fake: FakeEmbedder) -> None:
    client = EmbedClient(service)
    vectors = client.embed(["dentist", "teeth cleaning"], "query")

    assert vectors.shape == (2, DIMS) and client.model_id == "fake-1"
    assert np.allclose(vectors, fake.embed(["dentist", "teeth cleaning"]), atol=1e-6)


def test_the_service_refuses_bad_requests_and_keeps_serving(service: Path) -> None:
    for request in (b"not json\n", b'{"kind": "x", "texts": []}\n', b'{"kind": "query"}\n'):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            sock.connect(str(service))
            sock.sendall(request)
            assert json.loads(sock.makefile("rb").readline()) == {"error": "bad request"}
    too_many = {"kind": "document", "texts": ["x"] * 65}
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(str(service))
        sock.sendall(json.dumps(too_many).encode() + b"\n")
        assert json.loads(sock.makefile("rb").readline()) == {"error": "bad request"}
    assert EmbedClient(service).embed(["still here"]).shape == (1, DIMS)


def test_the_service_stops_when_idle(service: Path) -> None:
    EmbedClient(service).embed(["hello"])
    time.sleep(1.6)
    with pytest.raises(EmbedUnavailable):
        EmbedClient(service).embed(["anyone?"])


def test_no_service_is_reported_without_details(tmp_path: Path) -> None:
    with pytest.raises(EmbedUnavailable) as info:
        EmbedClient(tmp_path / "none.sock").embed(["x"], "query")
    assert "x" not in str(info.value).split("(")[0]


# ----- the tool -----


def tools_with_meaning(index: MailIndex, tmp_path: Path, fake: FakeEmbedder) -> MailTools:
    embed_all(index, tmp_path / "v.db", fake)
    return MailTools(index, meaning=MeaningSearch(tmp_path / "v.db", fake))


def test_search_email_offers_about_only_once_there_are_vectors(
    index: MailIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    without = MailTools(index, meaning=MeaningSearch(tmp_path / "none.db", fake))
    schema = next(t for t in without.build(UTC) if t.name == "search_email").input_schema
    assert "about" not in schema["properties"]
    assert "by meaning" not in without.prompt_section()

    tools = tools_with_meaning(index, tmp_path, fake)
    schema = next(t for t in tools.build(UTC) if t.name == "search_email").input_schema
    assert "about" in schema["properties"]
    assert "about finds emails by meaning" in tools.prompt_section()


def test_about_finds_an_email_by_meaning(
    index: MailIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    tools = tools_with_meaning(index, tmp_path, fake)
    out = asyncio.run(tools.call("search_email", {"about": "dentist"}))

    assert out.startswith("Note: the email text below was written by other people")
    assert "closest in meaning" in out
    first = out.split("<email ", 2)[1]
    assert "Park Dental" in first


def test_keywords_and_filters_narrow_a_meaning_search(
    index: MailIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    tools = tools_with_meaning(index, tmp_path, fake)
    out = asyncio.run(
        tools.call("search_email", {"about": "noodle place", "query": "Kinoko", "limit": 5})
    )
    assert "Kinoko" in out and "Park Dental" not in out

    missing = asyncio.run(tools.call("search_email", {"about": "noodle", "query": "zzzqqq"}))
    assert "No email contains the keywords" in missing

    none = asyncio.run(tools.call("search_email", {"about": "rent", "start_date": "2099-01-01"}))
    assert none.startswith("No emails match these filters")


def test_about_falls_back_to_keywords_when_the_service_is_down(
    index: MailIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    tools = tools_with_meaning(index, tmp_path, fake)
    fake.fail = True
    out = asyncio.run(tools.call("search_email", {"about": "water heater"}))
    assert "not available right now; these are keyword matches" in out
    assert "Water heater replacement" in out


def test_a_partial_index_says_so(index: MailIndex, tmp_path: Path, fake: FakeEmbedder) -> None:
    store = VectorWriter.open(tmp_path / "v.db", fake.model_id)
    embed_mail(index, store, fake, deadline=0.5, clock=iter([0.0, 0.1, 1.0, 1.0, 1.0]).__next__)
    store.close()
    tools = MailTools(index, meaning=MeaningSearch(tmp_path / "v.db", fake))
    out = asyncio.run(tools.call("search_email", {"about": "rent"}))
    assert "Search by meaning covers 8 of" in out and "still indexing" in out


# ----- the sync job -----


def test_the_sync_job_skips_the_pass_without_a_service(tmp_path: Path) -> None:
    from sift_agent.sync import _embeddings

    settings = SyncSettings(data_dir=tmp_path, embed_socket=tmp_path / "none.sock")
    load_demo_mailbox(settings.index_path)
    index = MailIndex.open(settings.index_path)
    _embeddings(settings, index, time.monotonic() + 5, time.monotonic)
    assert not settings.vectors_path.exists()


def test_the_sync_job_embeds_through_the_service(
    tmp_path: Path, service: Path, fake: FakeEmbedder
) -> None:
    from sift_agent.sync import _embeddings

    settings = SyncSettings(data_dir=tmp_path / "d", embed_socket=service)
    load_demo_mailbox(settings.index_path)
    index = MailIndex.open(settings.index_path)
    load_demo(settings.chat_index_path)
    _embeddings(settings, index, time.monotonic() + 30, time.monotonic)
    reader = VectorReader(settings.vectors_path)
    assert reader.count("mail") == index.message_count()
    chats = ChatIndex.open(settings.chat_index_path)
    assert reader.count("chat") == chats.chunk_count() > 0


# ----- chats -----


@pytest.fixture
def chats(tmp_path: Path) -> ChatIndex:
    load_demo(tmp_path / "chats.db")
    return ChatIndex.open(tmp_path / "chats.db")


def embed_chats_now(chats: ChatIndex, path: Path, fake: FakeEmbedder) -> mail_pass.PassReport:
    store = VectorWriter.open(path, fake.model_id)
    try:
        return embed_chats(chats, store, fake, deadline=time.monotonic() + 60)
    finally:
        store.close()


def chat_ids(chats: ChatIndex) -> set[int]:
    return {chunk_id for chunk_id, _ in chats.embedding_ids()}


def test_a_stretch_of_chat_is_its_name_and_lines_in_up_to_three_parts() -> None:
    assert chat_parts("Sam Rivera", "Sam Rivera, Alex Kim", "Sam Rivera: hi\nAlex Kim: hey") == [
        "Sam Rivera\nSam Rivera: hi\nAlex Kim: hey"
    ]
    body = "\n".join(f"媽媽: {'晚餐' * 200}" for _ in range(6))  # about 2,400 tokens
    parts = chat_parts("媽媽", "媽媽", body)
    assert len(parts) == 3 and all(p.startswith("媽媽\n") for p in parts)


def test_the_chat_pass_embeds_each_stretch_and_a_reimport_keeps_its_vectors(
    chats: ChatIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    first = embed_chats_now(chats, tmp_path / "v.db", fake)
    assert first.embedded == chats.chunk_count() > 0 and first.pending == 0
    old_ids = chat_ids(chats)

    load_demo(tmp_path / "chats.db")  # every chat imported again: new ids, same text
    assert chat_ids(chats).isdisjoint(old_ids)
    calls = len(fake.calls)
    again = embed_chats_now(chats, tmp_path / "v.db", fake)

    assert (again.embedded, again.unchanged, again.removed) == (0, chats.chunk_count(), 0)
    assert len(fake.calls) == calls  # nothing sent to the model
    store = VectorWriter.open(tmp_path / "v.db", fake.model_id)
    assert set(store.known("chat")) == chat_ids(chats)
    store.close()


def test_a_longer_import_embeds_only_new_stretches_and_a_removed_chat_loses_its_vectors(
    chats: ChatIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    embed_chats_now(chats, tmp_path / "v.db", fake)
    sam_before = len(chats.ids_matching(ChatQuery(chat="whatsapp-sam-rivera")) or [])
    later = "[9/1/24, 6:00:00 PM] Sam Rivera: Want to try the new trail next weekend?\n"
    chat = parse_export(WHATSAPP_SAM + later, tz=TZ, title_hint="Sam Rivera")
    chats.replace_chat(
        "whatsapp-sam-rivera",
        app=chat.app,
        title=chat.title or "",
        is_group=bool(chat.is_group),
        me=guess_me(chat, OWNER),
        messages=chat.messages,
    )
    book_club = len(chats.ids_matching(ChatQuery(chat="whatsapp-book-club")) or [])
    assert book_club > 0
    chats.remove_chat("whatsapp-book-club")

    report = embed_chats_now(chats, tmp_path / "v.db", fake)
    assert report.embedded == 1 and report.removed == book_club
    assert report.unchanged == sam_before  # the re-imported chat's old stretches moved


def chat_tools(chats: ChatIndex, tmp_path: Path, fake: FakeEmbedder) -> ChatTools:
    embed_chats_now(chats, tmp_path / "v.db", fake)
    return ChatTools(chats, meaning=MeaningSearch(tmp_path / "v.db", fake))


def test_search_chats_offers_about_only_once_chats_have_vectors(
    chats: ChatIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    without = ChatTools(chats, meaning=MeaningSearch(tmp_path / "none.db", fake))
    schema = next(t for t in without.build(UTC) if t.name == "search_chats").input_schema
    assert "about" not in schema["properties"]
    assert "by meaning" not in without.prompt_section()

    tools = chat_tools(chats, tmp_path, fake)
    schema = next(t for t in tools.build(UTC) if t.name == "search_chats").input_schema
    assert "about" in schema["properties"]
    assert "about finds conversations by meaning" in tools.prompt_section()


def test_about_finds_a_conversation_by_meaning_within_the_filters(
    chats: ChatIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    tools = chat_tools(chats, tmp_path, fake)
    out = asyncio.run(tools.call("search_chats", {"about": "hiking plans"}))
    assert out.startswith("Note: the chat messages below")
    assert "closest in meaning" in out
    assert "hike" in out.split("<conversation ", 2)[1]

    narrowed = asyncio.run(tools.call("search_chats", {"about": "hiking", "chat": "Book Club"}))
    assert "Sam Rivera" not in narrowed and "Book Club" in narrowed

    none = asyncio.run(tools.call("search_chats", {"about": "hiking", "start_date": "2099-01-01"}))
    assert none.startswith("No conversations match these filters")


def test_chat_about_falls_back_to_keywords_when_the_service_is_down(
    chats: ChatIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    tools = chat_tools(chats, tmp_path, fake)
    fake.fail = True
    out = asyncio.run(tools.call("search_chats", {"about": "dumplings"}))
    assert "not available right now; these are keyword matches" in out
    assert "dumplings" in out


# ----- notes and which chats are about a topic -----


def chunks_of(chats: ChatIndex, chat_id: str) -> int:
    return len(chats.chunks_of([chat_id]))


def test_a_note_embeds_only_its_chat_again(
    chats: ChatIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    embed_chats_now(chats, tmp_path / "v.db", fake)
    book_club = chunks_of(chats, "whatsapp-book-club")
    texts = chats.embedding_texts(chats.chunks_of(["whatsapp-book-club"]))
    assert all(head == "Book Club" for head, _, _ in texts.values())

    chats.set_note("whatsapp-book-club", "novels")
    texts = chats.embedding_texts(chats.chunks_of(["whatsapp-book-club"]))
    assert all(head == "Book Club (novels)" for head, _, _ in texts.values())
    report = embed_chats_now(chats, tmp_path / "v.db", fake)
    assert (report.embedded, report.pending) == (book_club, 0)
    assert embed_chats_now(chats, tmp_path / "v.db", fake).embedded == 0

    chats.set_note("whatsapp-book-club", "")
    assert embed_chats_now(chats, tmp_path / "v.db", fake).embedded == book_club


def test_a_changed_note_keeps_the_old_vectors_until_the_pass_has_time(
    chats: ChatIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    embed_chats_now(chats, tmp_path / "v.db", fake)
    chats.set_note("line-mom", "family")
    store = VectorWriter.open(tmp_path / "v.db", fake.model_id)
    late = embed_chats(chats, store, fake, deadline=time.monotonic() - 1)
    assert late.embedded == 0 and late.pending == chunks_of(chats, "line-mom")
    assert store.count("chat") == chats.chunk_count()  # the old vectors still serve
    assert store.marks(HEAD_MARK)["line-mom"] != store.marks(HEAD_MARK)["whatsapp-book-club"]
    store.close()

    assert embed_chats_now(chats, tmp_path / "v.db", fake).embedded == chunks_of(chats, "line-mom")


def test_the_first_pass_after_notes_arrive_checks_but_embeds_nothing(
    chats: ChatIndex, tmp_path: Path, fake: FakeEmbedder
) -> None:
    embed_chats_now(chats, tmp_path / "v.db", fake)
    store = VectorWriter.open(tmp_path / "v.db", fake.model_id)
    marks = store.marks(HEAD_MARK)
    assert set(marks) == set(chats.chat_names())
    store.set_marks(HEAD_MARK, dict.fromkeys(marks))  # a store from before notes
    store.close()
    calls = len(fake.calls)

    report = embed_chats_now(chats, tmp_path / "v.db", fake)

    assert report.embedded == 0 and len(fake.calls) == calls
    store = VectorWriter.open(tmp_path / "v.db", fake.model_id)
    assert store.marks(HEAD_MARK) == marks
    store.close()

    chats.remove_chat("line-mom")
    embed_chats_now(chats, tmp_path / "v.db", fake)
    store = VectorWriter.open(tmp_path / "v.db", fake.model_id)
    assert "line-mom" not in store.marks(HEAD_MARK)
    store.close()


@pytest.fixture
def topic_tools(tmp_path: Path, fake: FakeEmbedder) -> ChatTools:
    load_topic_demo(tmp_path / "topics.db")
    index = ChatIndex.open(tmp_path / "topics.db")
    embed_chats_now(index, tmp_path / "v.db", fake)
    return ChatTools(index, meaning=MeaningSearch(tmp_path / "v.db", fake))


def test_list_chats_about_ranks_the_chats_on_a_topic(
    topic_tools: ChatTools, fake: FakeEmbedder
) -> None:
    schema = next(t for t in topic_tools.build(UTC) if t.name == "list_chats").input_schema
    assert "about" in schema["properties"]
    assert "list_chats's about ranks the chats" in topic_tools.prompt_section()

    out = asyncio.run(topic_tools.call("list_chats", {"about": "badminton"}))
    assert out.startswith("Note: the chat messages below")
    assert "not a filter" in out
    first = out.split("\n- ", 1)[1]
    assert first.startswith("line-a-class: A 班")  # found by its note alone
    assert 'the user\'s note: "badminton club"' in first and "closest conversation: c" in first

    turkey = asyncio.run(topic_tools.call("list_chats", {"about": "turkey and pie"}))
    assert turkey.split("\n- ", 1)[1].startswith("whatsapp-kim-family")
    assert topic_tools.describe("mcp__sift__list_chats", {"about": "fruit"}) == (
        "Finding chats about “fruit”"
    )


def test_list_chats_about_falls_back_to_names_and_notes(
    topic_tools: ChatTools, fake: FakeEmbedder
) -> None:
    fake.fail = True

    out = asyncio.run(topic_tools.call("list_chats", {"about": "Fruit"}))
    assert "not available right now" in out
    assert "Chats whose name or note mentions it:" in out
    assert "line-fruit" in out and "line-climbing" not in out

    nothing = asyncio.run(topic_tools.call("list_chats", {"about": "sailing"}))
    assert "No chat's name or note mentions it. All imported chats:" in nothing
    assert "line-climbing" in nothing


def test_embed_status_counts_chats_waiting_for_their_new_note(
    tmp_path: Path, fake: FakeEmbedder, capsys: pytest.CaptureFixture[str]
) -> None:
    from sift_agent.mailcli import _embed_status

    settings = SyncSettings(data_dir=tmp_path / "d", embed_socket=tmp_path / "none.sock")
    load_demo(settings.chat_index_path)
    chats = ChatIndex.open(settings.chat_index_path)
    embed_chats_now(chats, settings.vectors_path, fake)

    def status() -> dict[str, object]:
        capsys.readouterr()
        _embed_status(settings)
        return json.loads(capsys.readouterr().out)

    assert status()["chats_to_embed_again"] == 0
    chats.set_note("line-mom", "family")
    assert status()["chats_to_embed_again"] == 1
    embed_chats_now(chats, settings.vectors_path, fake)
    assert status()["chats_to_embed_again"] == 0
    chats.close()
