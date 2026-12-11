"""Fictional sample chats for local development and tests, written as the apps export them.

Every person and place is made up. `make dev-chats` loads them into the local fake server's
chat index, through the same parsers a real import uses.
"""

from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo

from .exports import guess_me, parse_export
from .index import ChatIndex

TZ = ZoneInfo("America/Los_Angeles")
OWNER = "Alex Kim"

# WhatsApp on an iPhone, US English: "[M/D/YY, h:mm:ss PM] Name: text"
WHATSAPP_SAM = """\
\u200e[3/2/24, 7:15:02\u202fPM] Sam Rivera: \u200eMessages and calls are end-to-end encrypted.
[3/2/24, 7:15:02\u202fPM] Sam Rivera: Hey! Still looking for a dinner spot for your mom's visit?
[3/2/24, 7:16:40\u202fPM] Alex Kim: Yes, somewhere quiet, she doesn't like loud places
[3/2/24, 7:18:11\u202fPM] Sam Rivera: Try Little Lantern on Juniper St. Taiwanese home cooking, \
really calm inside
[3/2/24, 7:18:30\u202fPM] Sam Rivera: Get the three-cup chicken
and the braised pork rice
\u200e[3/2/24, 7:19:02\u202fPM] Sam Rivera: \u200eimage omitted
[3/2/24, 7:20:45\u202fPM] Alex Kim: Perfect, thanks!!
[4/14/24, 10:02:13\u202fAM] Alex Kim: Are we still on for the hike Saturday?
[4/14/24, 10:30:00\u202fAM] Sam Rivera: Yes! Meet at the Ridge Trail parking lot at 8
[4/14/24, 10:31:20\u202fAM] Alex Kim: 👍
[6/30/24, 9:05:00\u202fPM] Sam Rivera: Can you send me the address for the housewarming?
[6/30/24, 9:12:00\u202fPM] Alex Kim: 1450 Alder Lane, apartment 3B
"""

# WhatsApp on Android, a group, day first: "D/M/YYYY, HH:MM - Name: text"
WHATSAPP_BOOK_CLUB = """\
12/01/2024, 18:00 - Messages and calls are end-to-end encrypted.
12/01/2024, 18:00 - Jordan Lee created group "Book Club"
12/01/2024, 18:01 - Jordan Lee: Welcome! First pick: The Glass Orchard
13/01/2024, 09:12 - Priya Shah: I'm halfway through, the ending of part one 😮
13/01/2024, 09:15 - Alex Kim: No spoilers please
02/02/2024, 20:30 - Jordan Lee: Next meeting at my place, Feb 10 at 7pm
02/02/2024, 20:31 - Priya Shah: <Media omitted>
02/02/2024, 20:33 - Alex Kim: I'll bring dumplings
"""

# LINE in Traditional Chinese: a date line, then "上午/下午hh:mm<TAB>Name<TAB>text"
LINE_MOM = """\
[LINE] 與媽媽的聊天記錄
儲存日期：2024/05/20 22:10

2024/05/11（六）
下午07:30\t媽媽\t母親節那天你要回來吃飯嗎？
下午07:45\tAlex Kim\t會啊，我訂了餐廳
下午07:46\t媽媽\t哪一家？
下午07:50\tAlex Kim\t小燈籠，Sam 推薦的台菜
下午07:51\t媽媽\t[貼圖]

2024/05/12（日）
上午09:05\t媽媽\t"記得帶外套
晚上會冷"
上午09:20\tAlex Kim\t好
"""

SAMPLES = (
    ("whatsapp-sam-rivera", WHATSAPP_SAM, "Sam Rivera"),
    ("whatsapp-book-club", WHATSAPP_BOOK_CLUB, "Book Club"),
    ("line-mom", LINE_MOM, None),
)


def load_demo(path: Path) -> dict[str, int]:
    """Load the sample chats into the chat index at `path`; message counts by chat id."""
    index = ChatIndex.open(path)
    counts: dict[str, int] = {}
    try:
        for chat_id, text, title in SAMPLES:
            chat = parse_export(text, tz=TZ, title_hint=title)
            result = index.replace_chat(
                chat_id,
                app=chat.app,
                title=chat.title or "",
                is_group=bool(chat.is_group),
                me=guess_me(chat, OWNER),
                messages=chat.messages,
            )
            counts[chat_id] = result.messages
    finally:
        index.close()
    return counts
