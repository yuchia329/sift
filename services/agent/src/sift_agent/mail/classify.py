"""Which kind of email this is: personal, updates, promotions, social or forums.

The same five tabs Gmail uses. Gmail's own category wins when the connector can ask for it
(the Gmail API's CATEGORY_* labels, or an X-GM-RAW search over IMAP). Every other email is
classified here from its headers, sender and subject: rules, never an LLM.

- personal: no sign of bulk mail (no list headers, not from a no-reply address).
- social: bulk mail from a social network.
- updates: bulk mail about something the user did or owns (receipts, orders, shipping,
  statements, bookings, security notices), and any other bulk mail with no sign of marketing.
- forums: mailing-list traffic (a List-Id without marketing signs).
- promotions: bulk mail with marketing signs: one-click unsubscribe, a marketing platform's
  headers, or sales words in the subject.

A miss costs little: promotions rank lower in search and keep a shorter body, and their
attachments are not stored, but they are still indexed and the agent can still ask for them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal

from .model import Address

Category = Literal["personal", "updates", "promotions", "social", "forums"]
CATEGORIES: tuple[Category, ...] = ("personal", "updates", "promotions", "social", "forums")

# Gmail API label ids and Gmail search names, to our names.
GMAIL_LABELS: dict[str, Category] = {
    "CATEGORY_PERSONAL": "personal",
    "CATEGORY_SOCIAL": "social",
    "CATEGORY_PROMOTIONS": "promotions",
    "CATEGORY_UPDATES": "updates",
    "CATEGORY_FORUMS": "forums",
}
GMAIL_SEARCHES: dict[str, Category] = {
    "primary": "personal",
    "social": "social",
    "promotions": "promotions",
    "updates": "updates",
    "forums": "forums",
}

# Headers that marketing platforms add (lowercase name prefixes). Transactional senders
# rarely carry them.
_MARKETING_HEADERS = (
    "x-mailchimp",
    "x-mc-user",
    "x-campaign",
    "x-campaignid",
    "x-marketo",
    "x-sfmc",
    "x-csa-complaints",
    "x-klaviyo",
    "x-braze",
    "x-iterable",
    "x-hubspot",
    "x-emarsys",
    "x-listmonk",
    "x-newsletter",
)
_BULK_HEADERS = ("list-unsubscribe", "list-id", "list-post", "feedback-id", "x-feedback-id")
_NO_REPLY = re.compile(
    r"^(?:no[._-]?reply|do[._-]?not[._-]?reply|noreply|notifications?|"
    r"alerts?|mailer|bounce|news|newsletter|marketing|offers?|deals?|"
    r"promo(?:tions?)?|info|hello|team|updates?)\b",
    re.IGNORECASE,
)
_SOCIAL_DOMAINS = (
    "facebookmail.com",
    "linkedin.com",
    "instagram.com",
    "x.com",
    "twitter.com",
    "pinterest.com",
    "reddit.com",
    "redditmail.com",
    "tiktok.com",
    "threads.net",
    "quora.com",
    "nextdoor.com",
    "meetup.com",
    "discord.com",
    "youtube.com",
)
# Subject words that mean "about something you did or own". English, Chinese and Japanese.
_TRANSACTIONAL = re.compile(
    r"\b(?:receipt|invoice|order|orders|ordered|shipped|shipping|shipment|delivered|delivery|"
    r"tracking|statement|payment|paid|refund|bill|billing|subscription|renewal|reservation|"
    r"booking|booked|confirmation|confirmed|itinerary|ticket|e-ticket|appointment|password|"
    r"security|verification|verify|sign-in|signin|login|account|transaction|deposit|"
    r"withdrawal|transfer|tax|1099|w-2|policy|claim|application|enrollment|registration)\b"
    r"|收據|發票|发票|訂單|订单|出貨|发货|配送|帳單|账单|付款|繳費|退款|預訂|预订|訂位|"
    r"確認|确认|行程|電子機票|驗證|验证|密碼|密码|領収書|注文|発送|請求|予約|確認",
    re.IGNORECASE,
)
# Sales words strong enough to beat a transactional word ("30% off your next order").
_STRONG_SALES = re.compile(
    r"\d+\s?%\s?off|\b(?:coupon|promo code|black friday|cyber monday|clearance|bogo)\b|"
    r"優惠券|折價券|优惠券|クーポン",
    re.IGNORECASE,
)
_SALES = re.compile(
    r"\b(?:sale|deal|deals|discount|coupon|promo|promotion|offer|offers|"
    r"save|savings|clearance|bogo|free shipping|limited time|last chance|ends tonight|"
    r"flash|exclusive|new arrivals|black friday|cyber monday|gift guide|shop now|"
    r"newsletter|digest|webinar)\b|優惠|折扣|特價|特卖|促銷|促销|限時|限时|免運|包邮|"
    r"折|セール|割引|クーポン|限定",
    re.IGNORECASE,
)


def classify(headers: Mapping[str, str], *, sender: Address | None, subject: str) -> Category:
    """Headers are lowercase names to (first) values. Never raises."""
    lowered = {k.lower(): v for k, v in headers.items()}
    names = lowered.keys()
    precedence = (lowered.get("precedence") or "").strip().lower()
    auto = (lowered.get("auto-submitted") or "no").strip().lower()
    local, _, domain = (sender.email if sender else "").partition("@")
    marketing = any(name.startswith(_MARKETING_HEADERS) for name in names)
    one_click = "list-unsubscribe-post" in names
    bulk = (
        marketing
        or one_click
        or any(name in names for name in _BULK_HEADERS)
        or precedence in ("bulk", "list", "junk")
        or auto != "no"
        or bool(_NO_REPLY.match(local))
    )
    if not bulk:
        return "personal"
    if domain and any(domain == d or domain.endswith("." + d) for d in _SOCIAL_DOMAINS):
        return "social"
    subject = subject or ""
    if marketing or _STRONG_SALES.search(subject):
        return "promotions"
    if _TRANSACTIONAL.search(subject):
        return "updates"
    if _SALES.search(subject):
        return "promotions"
    if "list-id" in names and not one_click:
        return "forums" if "list-post" in names or precedence == "list" else "updates"
    if one_click:
        return "promotions"
    return "updates"


def from_gmail_labels(labels: list[str]) -> Category | None:
    """The category of a Gmail API message, from its CATEGORY_* label (None: no label)."""
    for label in labels:
        found = GMAIL_LABELS.get(label)
        if found:
            return found
    return None
