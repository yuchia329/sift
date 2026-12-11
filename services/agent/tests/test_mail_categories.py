"""Email categories: the header rules, and how the index and the tools use them."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import pytest

from sift_agent.mail.classify import classify, from_gmail_labels
from sift_agent.mail.index import (
    _MIGRATIONS,
    PROMOTION_BODY_MAX_CHARS,
    MailIndex,
    MailQuery,
    add_functions,
)
from sift_agent.mail.model import Address, MailItem
from sift_agent.mail.parse import parse_rfc822
from sift_agent.mail.tools import MailTools

T0 = datetime(2025, 3, 10, 18, 30, tzinfo=UTC)
FRIEND = Address("Sam Rivera", "sam@mailbox.example")
SHOP = Address("Glow Shop", "hello@glowshop.example")
UNSUBSCRIBE = {"list-unsubscribe": "<https://glowshop.example/u>"}
ONE_CLICK = {**UNSUBSCRIBE, "list-unsubscribe-post": "List-Unsubscribe=One-Click"}


# ----- the rules -----


@pytest.mark.parametrize(
    ("headers", "sender", "subject", "expected"),
    [
        ({}, FRIEND, "Dinner Saturday?", "personal"),
        ({}, FRIEND, "50% off at the place we talked about", "personal"),  # a person, not bulk
        (ONE_CLICK, SHOP, "New arrivals for spring", "promotions"),
        (ONE_CLICK, SHOP, "Your order #4471 has shipped", "updates"),
        (ONE_CLICK, SHOP, "30% off your next order", "promotions"),  # strong sales words win
        (UNSUBSCRIBE, SHOP, "Your receipt from Glow Shop", "updates"),
        ({}, Address("", "noreply@bank.example"), "Your statement is ready", "updates"),
        ({}, Address("", "noreply@shop.example"), "Flash sale ends tonight", "promotions"),
        ({"x-mailchimp-campaign": "1"}, SHOP, "March letter", "promotions"),
        (UNSUBSCRIBE, Address("", "notify@facebookmail.com"), "You have 3 new likes", "social"),
        (
            {"list-id": "<runners.groups.example>", "list-post": "<mailto:runners@x>"},
            Address("Pat", "pat@x.example"),
            "Sunday route",
            "forums",
        ),
        ({"precedence": "bulk"}, SHOP, "Policy change notice", "updates"),
        (ONE_CLICK, SHOP, "限時優惠 全館折扣", "promotions"),
        (UNSUBSCRIBE, SHOP, "您的訂單已出貨", "updates"),
        ({"auto-submitted": "auto-replied"}, FRIEND, "Out of office", "updates"),
    ],
)
def test_classify(headers: dict[str, str], sender: Address, subject: str, expected: str) -> None:
    assert classify(headers, sender=sender, subject=subject) == expected


def test_classify_survives_missing_parts() -> None:
    assert classify({}, sender=None, subject="") == "personal"
    assert classify({"List-Unsubscribe": "x"}, sender=None, subject="") == "updates"


def test_gmail_api_labels_name_the_category() -> None:
    assert from_gmail_labels(["INBOX", "CATEGORY_PROMOTIONS"]) == "promotions"
    assert from_gmail_labels(["INBOX", "IMPORTANT"]) is None


def test_parse_rfc822_classifies_from_the_headers() -> None:
    message = EmailMessage()
    message["From"] = "Glow Shop <hello@glowshop.example>"
    message["To"] = "me@example.com"
    message["Subject"] = "Spring sale starts now"
    message["List-Unsubscribe"] = "<https://glowshop.example/u>"
    message["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    message.set_content("Everything is on sale.")

    assert parse_rfc822(message.as_bytes(), provider_id="1").category == "promotions"


# ----- the index -----


def item(
    pid: str, subject: str, category: str | None, *, body: str = "", days: int = 0
) -> MailItem:
    return MailItem(
        provider_id=pid,
        date=T0 - timedelta(days=days),
        subject=subject,
        sender=SHOP if category == "promotions" else FRIEND,
        body=body or f"About the lantern festival: {subject}.",
        message_id=f"<{pid}@example>",
        category=category,
    )


@pytest.fixture
def index(tmp_path: Path) -> MailIndex:
    index = MailIndex.open(tmp_path / "index.db")
    index.ensure_account("gmail", "gmail", "Gmail")
    return index


def test_promotions_rank_below_other_mail_but_still_match(index: MailIndex) -> None:
    index.upsert(
        "gmail",
        [
            item("p", "Lantern festival lantern sale lantern", "promotions"),
            item("f", "Lantern festival plans", "personal"),
        ],
    )

    result = index.search(MailQuery(text="lantern festival"))

    assert [hit.provider_id for hit in result.hits] == ["f", "p"]
    assert [hit.category for hit in result.hits] == ["personal", "promotions"]


def test_category_filters(index: MailIndex) -> None:
    index.upsert(
        "gmail",
        [
            item("p", "Lantern sale", "promotions"),
            item("u", "Lantern order shipped", "updates"),
            item("n", "Lantern notes", None),
        ],
    )

    def found(**query: object) -> set[str]:
        return {h.provider_id for h in index.search(MailQuery(**query)).hits}  # type: ignore[arg-type]

    assert found(category="updates") == {"u"}
    assert found(exclude_promotions=True) == {"u", "n"}  # unknown is not a promotion
    assert found(text="lantern", exclude_promotions=True) == {"u", "n"}


def test_counts_group_by_category(index: MailIndex) -> None:
    index.upsert(
        "gmail",
        [
            item("1", "a", "promotions"),
            item("2", "b", "promotions"),
            item("3", "c", "updates"),
            item("4", "d", None),
        ],
    )

    result = index.count(MailQuery(), group_by="category")

    assert dict(result.groups) == {"promotions": 2, "updates": 1, "uncategorized": 1}


def test_a_promotion_keeps_only_the_start_of_its_body(index: MailIndex) -> None:
    long = " ".join(["word"] * 3_000)
    index.upsert("gmail", [item("p", "Sale", "promotions", body=long)])
    index.upsert("gmail", [item("f", "Notes", "personal", body=long)])

    bodies = {h.provider_id: index.get(h.id) for h in index.search(MailQuery()).hits}

    assert len(bodies["p"].body) <= PROMOTION_BODY_MAX_CHARS + 20  # type: ignore[union-attr]
    assert len(bodies["f"].body) > PROMOTION_BODY_MAX_CHARS  # type: ignore[union-attr]


def test_set_categories_and_an_upsert_without_one_keeps_it(index: MailIndex) -> None:
    index.upsert("gmail", [item("1", "a", None), item("2", "b", None)])

    assert index.set_categories("gmail", {"1": "promotions", "2": "nonsense", "9": "updates"}) == 1
    index.upsert("gmail", [item("1", "a again", None)])  # re-read without a category

    hits = {h.provider_id: h.category for h in index.search(MailQuery()).hits}
    assert hits == {"1": "promotions", "2": None}


def test_an_index_from_before_categories_is_upgraded(tmp_path: Path) -> None:
    path = tmp_path / "index.db"
    conn = sqlite3.connect(path)
    add_functions(conn)
    conn.executescript(f"{_MIGRATIONS[0]}\n{_MIGRATIONS[1]}\nPRAGMA user_version = 2;")
    conn.execute(
        "INSERT INTO mail_accounts (id, provider, display_name, created_at)"
        " VALUES ('gmail', 'gmail', 'Gmail', 0)"
    )
    conn.execute(
        "INSERT INTO mail_messages (account_id, provider_id, date, subject, body, indexed_at)"
        " VALUES ('gmail', '1', 0, 'Old mail', 'Kept as it was.', 0)"
    )
    conn.commit()
    conn.close()

    assert MailIndex.open_readonly(path) is None  # the sync job upgrades it first
    index = MailIndex.open(path)

    hits = index.search(MailQuery(text="kept")).hits
    assert [(h.subject, h.category) for h in hits] == [("Old mail", None)]


# ----- the tools -----


def test_tools_filter_by_category_and_show_it(index: MailIndex) -> None:
    index.upsert(
        "gmail",
        [item("p", "Lantern sale", "promotions"), item("f", "Lantern plans", "personal")],
    )
    tools = MailTools(index)

    def call(name: str, args: dict[str, object]) -> str:
        return asyncio.run(tools.call(name, args, "America/Los_Angeles"))

    everything = call("search_email", {"query": "lantern"})
    assert 'category="promotions"' in everything
    assert 'category="personal"' not in everything  # the default is not spelled out
    assert "Lantern sale" not in call(
        "search_email", {"query": "lantern", "exclude_promotions": True}
    )
    assert "Lantern plans" not in call(
        "search_email", {"query": "lantern", "category": "promotions"}
    )
    counted = call("count_emails", {"group_by": "category"})
    assert "promotions" in counted and "personal" in counted
    assert "exclude_promotions" in tools.prompt_section()
