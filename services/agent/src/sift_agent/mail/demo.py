"""A fictional sample mailbox for local development, Simulator demos and the search evals.

Every person, company and domain here is made up (`.example` domains). `make dev-mail`
loads it into the local fake server's index; evals/mail/cases.sample.jsonl refers to these
emails by provider id ("demo-02").
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .classify import classify
from .index import MailIndex
from .model import Address, MailItem

ACCOUNT_ID = "demo"
DISPLAY_NAME = "Sample mailbox"
OWNER = Address("Alex Kim", "alex@mailbox.example")

LEASING = Address("Maple Grove Apartments", "leasing@maplegrove.example")
SAM = Address("Sam Rivera", "sam.rivera@mailbox.example")
INSURER = Address("Northwind Auto Insurance", "policy@northwind-insurance.example")
CITYRIDE = Address("CityRide", "receipts@cityride.example")
BYTE = Address("The Weekly Byte", "newsletter@weeklybyte.example")
MOM = Address("Mom", "mom@family.example")
JORDAN = Address("Jordan Lee", "jordan.lee@acmecorp.example")


@dataclass(frozen=True, slots=True)
class _Demo:
    key: str
    days_ago: float
    sender: Address
    subject: str
    body: str
    to: Address = OWNER
    thread: str | None = None
    attachments: tuple[str, ...] = ()


_RENT = (
    "Friendly reminder: rent for unit 4B ($2,150) is due on the 1st. Pay online through the"
    " resident portal: https://portal.maplegrove.example/pay?unit=4B"
)

_EMAILS: tuple[_Demo, ...] = (
    _Demo("demo-01", 400, LEASING, "Welcome to Maple Grove!",
          "Welcome home! Your lease for unit 4B starts on March 1. Rent is $2,150 per month,"
          " due on the 1st. The leasing office is open Monday to Saturday, 9 to 6.\n\nDana"),
    _Demo("demo-02", 380, LEASING, "Water heater replacement in your unit",
          "Hi Alex,\n\nOur maintenance team will replace the water heater in unit 4B on"
          " Tuesday between 9am and noon. Please make sure the closet is accessible.\n\n"
          "Dana, Leasing Office", thread="water-heater"),
    _Demo("demo-03", 379, OWNER, "Re: Water heater replacement in your unit",
          "Thanks Dana, the closet will be clear. Will the water be off all morning?\n\n"
          "On Mon, Dana wrote:\n> Our maintenance team will replace the water heater",
          to=LEASING, thread="water-heater"),
    _Demo("demo-04", 378, LEASING, "Re: Water heater replacement in your unit",
          "The water will be off for about two hours, roughly 9:30 to 11:30.",
          thread="water-heater"),
    *(
        _Demo(f"demo-rent-{n}", 330 - 30 * n, LEASING, "Rent reminder", _RENT)
        for n in range(6)
    ),
    _Demo("demo-11", 200, LEASING, "Lease renewal offer",
          "Your lease ends on February 28. We'd like to offer a 12-month renewal at $2,240"
          " per month. Please reply by January 15.", attachments=("renewal-offer.pdf",)),
    _Demo("demo-12", 150, INSURER, "Your policy is renewing soon",
          "Your auto policy NW-4471 renews on April 3. Your new 6-month premium is $612.40,"
          " up from $578.10. No action is needed to keep your coverage."),
    _Demo("demo-13", 120, SAM, "you HAVE to try this place",
          "Remember I said I'd send you that ramen spot? It's Kinoko Ramen on 5th Street. Get"
          " the black garlic tonkotsu and go early, the line gets long after 7.",
          thread="kinoko"),
    _Demo("demo-14", 119, OWNER, "Re: you HAVE to try this place",
          "Adding it to my list! Want to go next Friday?", to=SAM, thread="kinoko"),
    _Demo("demo-15", 95, Address("SkyBridge Airlines", "noreply@skybridge.example"),
          "Your trip confirmation: SFO to Tokyo (HND)",
          "Booking reference: QX7RZP\nFlight SB 211 departs San Francisco (SFO) on May 14 at"
          " 11:05 and arrives at Tokyo Haneda (HND) on May 15 at 15:20. Seat 32A.\nManage your"
          " booking: https://skybridge.example/manage?ref=QX7RZP", attachments=("e-ticket.pdf",)),
    _Demo("demo-16", 94, Address("Hotel Sakura Tokyo", "reservations@hotelsakura.example"),
          "Reservation confirmed",
          "Thank you for your reservation. Check-in May 15, check-out May 20. Confirmation"
          " number 88213. Breakfast is included."),
    _Demo("demo-17", 60, Address("ParcelPoint", "updates@parcelpoint.example"),
          "Your package is out for delivery",
          "Your order #A-55102 from Hearth & Home (12-inch cast iron skillet) is out for"
          " delivery today. Tracking number PP99382011."),
    _Demo("demo-18", 45, Address("Park Dental", "appointments@parkdental.example"),
          "Appointment reminder: cleaning with Dr. Park",
          "This is a reminder of your teeth cleaning with Dr. Lena Park on June 10 at 8:30 AM."
          " Reply C to confirm."),
    _Demo("demo-19", 30, Address("Ledger Bank", "alerts@ledgerbank.example"),
          "Your verification code",
          "Your Ledger Bank verification code is 482910. It expires in 10 minutes. Never share"
          " this code."),
    _Demo("demo-20", 28, Address("Streamly", "billing@streamly.example"),
          "Receipt for your Streamly subscription",
          "Thanks for your payment of $15.99 for Streamly Premium. Your next billing date is"
          " the 3rd of next month."),
    _Demo("demo-21", 25, CITYRIDE, "Your Tuesday evening trip",
          "Trip from Mission St to Maple Grove Apartments: $18.45. Thanks for riding."),
    _Demo("demo-22", 22, CITYRIDE, "Your Friday night trip",
          "Trip from Kinoko Ramen to Maple Grove Apartments: $23.10. Thanks for riding."),
    _Demo("demo-23", 20, Address("Priya Shah", "priya@studio.example"), "Photos from Saturday",
          "Here are the photos from Mount Tam! The one at the summit came out great.",
          attachments=("summit.jpg", "trail.jpg")),
    _Demo("demo-24", 18, JORDAN, "Q3 planning doc: feedback by Thursday",
          "Can you review the Q3 planning doc and leave comments by Thursday? Focus on the"
          " hiring plan section.", thread="q3"),
    _Demo("demo-25", 17, OWNER, "Re: Q3 planning doc: feedback by Thursday",
          "Done, I left comments on the hiring plan. My main question is the timeline for the"
          " two backend roles.", to=JORDAN, thread="q3"),
    _Demo("demo-26", 10, BYTE, "This week: SQLite tips, Swift 6, and more",
          "Five SQLite tricks you didn't know. Swift 6 concurrency in practice. Read more at"
          " https://weeklybyte.example/issue/212"),
    _Demo("demo-27", 3, BYTE, "This week: on-device search and tiny models",
          "How on-device search works. Small models that run on a phone. Read more at"
          " https://weeklybyte.example/issue/213"),
    _Demo("demo-28", 8, LEASING, "Package room hours are changing",
          "Starting next week the package room will be open from 7am to 10pm."),
    _Demo("demo-29", 5, INSURER, "Payment received",
          "We received your payment of $612.40 for policy NW-4471. Thank you!"),
    _Demo("demo-30", 2, SAM, "Kinoko this Friday?",
          "Still on for ramen Friday? I can book for 7:30.", thread="kinoko-2"),
    _Demo("demo-31", 1, Address("Hearth & Home", "orders@hearthhome.example"),
          "How's your skillet? Leave a review", "Tell us what you think and get 10% off."),
    _Demo("demo-32", 90, Address("Ironworks Fitness", "billing@ironworks.example"),
          "Membership freeze confirmed",
          "Your membership is frozen from May 13 to May 21 while you travel."),
    _Demo("demo-33", 70, MOM, "Grandma's birthday",
          "Don't forget Grandma's 90th birthday dinner on June 22 at 6pm at Lucia's. Can you"
          " bring the cake?", thread="grandma"),
    _Demo("demo-34", 69, OWNER, "Re: Grandma's birthday",
          "Yes! I'll order the lemon cake from Bluebird Bakery.", to=MOM, thread="grandma"),
    _Demo("demo-35", 64, Address("Bluebird Bakery", "orders@bluebird.example"),
          "Order confirmation #3391",
          "Lemon chiffon cake (10 inch), pickup June 22 at 3 PM. Total $48.00."),
    # Chinese and Japanese mail (search by meaning works across languages).
    _Demo("demo-40", 6, Address("王老师", "wang@school.example"), "下周家长会通知",
          "各位家长好，下周三晚上七点在学校礼堂召开家长会，请准时参加。"),
    _Demo("demo-41", 7, Address("顺达快递", "notice@shunda.example"), "您的快递已签收",
          "您的包裹（运单号 SD88231）已于今天下午三点由门卫代收。"),
    _Demo("demo-42", 8, Address("妈妈", "mama@family.example"), "周末回家吃饭吗",
          "周六中午做你爱吃的红烧肉，记得带点水果回来。"),
    _Demo("demo-43", 9, Address("华信银行", "billing@huaxin.example"), "信用卡账单提醒",
          "您本期信用卡账单金额为 ¥3,268.50，最后还款日为 12 月 25 日。"),
    _Demo("demo-44", 10, Address("京都 月見旅館", "yoyaku@tsukimi.example"), "ご予約の確認",
          "12月28日から2泊、和室一部屋のご予約を承りました。夕食は18時からです。"),
    _Demo("demo-45", 11, Address("総務部 佐藤", "sato@acmecorp.example"), "忘年会のお知らせ",
          "今年の忘年会は12月20日（金）19時から、新宿の居酒屋「はなび」で行います。"),
    _Demo("demo-46", 12, Address("マルシェ通販", "shop@marche.example"),
          "ご注文の商品を発送しました",
          "ご注文のコーヒーメーカーを本日発送しました。お届け予定は明日です。"),
    _Demo("demo-47", 13, Address("田中クリニック", "info@tanaka-clinic.example"),
          "定期検診のお知らせ", "前回の検診から半年が経ちました。ご予約はお電話でお願いします。"),
)  # fmt: skip


# The bulk-mail headers each sample sender would send: what mail/classify.py reads.
_UNSUBSCRIBE = {"list-unsubscribe": "<https://example.invalid/u>"}
_HEADERS: dict[Address, dict[str, str]] = {
    BYTE: {**_UNSUBSCRIBE, "list-unsubscribe-post": "List-Unsubscribe=One-Click"},
    CITYRIDE: _UNSUBSCRIBE,
    INSURER: _UNSUBSCRIBE,
}


def demo_items(now: datetime | None = None) -> list[MailItem]:
    now = now or datetime.now(UTC)
    items: list[MailItem] = []
    for email in _EMAILS:
        from_me = email.sender == OWNER
        items.append(
            MailItem(
                provider_id=email.key,
                date=now - timedelta(days=email.days_ago, hours=email.days_ago % 7),
                subject=email.subject,
                sender=email.sender,
                to=[email.to],
                body=email.body,
                thread_id=email.thread or email.key,
                message_id=f"{email.key}@mailbox.example",
                folder="Sent" if from_me else "Inbox",
                attachment_names=list(email.attachments),
                has_attachments=bool(email.attachments),
                is_from_me=from_me,
                category=classify(
                    _HEADERS.get(email.sender, {}), sender=email.sender, subject=email.subject
                ),
            )
        )
    return items


def load_demo_mailbox(path: Path, now: datetime | None = None) -> int:
    index = MailIndex.open(path)
    try:
        index.ensure_account(ACCOUNT_ID, "demo", DISPLAY_NAME)
        index.set_address(ACCOUNT_ID, OWNER.email)
        count = index.upsert(ACCOUNT_ID, demo_items(now))
        index.record_sync(ACCOUNT_ID, error=None)
    finally:
        index.close()
    return count
