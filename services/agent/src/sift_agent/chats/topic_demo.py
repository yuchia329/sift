"""Fictional chats on different topics, for the chat-ranking eval (scripts/eval_chats.py)
and tests: which chat is about rock climbing, fruit, work...

Every person, group and shop is made up. Three chats have a note from the owner; two of
them have names that say nothing about what they are for, the case a note is for. The
family chat and the one-to-one chat each mention climbing once, which should not make them
rank above the climbing group.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .index import ChatIndex
from .model import ChatMessage

TZ = ZoneInfo("Asia/Taipei")
OWNER = "Alex"


@dataclass(frozen=True, slots=True)
class TopicChat:
    id: str
    app: str
    title: str
    is_group: bool
    note: str
    talks: tuple[tuple[str, tuple[tuple[str, str], ...]], ...]  # (start "YYYY-MM-DD HH:MM", lines)


CHATS: tuple[TopicChat, ...] = (
    TopicChat(
        "line-climbing",
        "line",
        "攀岩小隊",
        True,
        "",
        (
            (
                "2024-03-02 19:00",
                (
                    ("阿凱", "今晚岩館有人要去嗎？新開了幾條 V3 的線"),
                    ("Alex", "我八點到，記得帶粉袋"),
                    ("小美", "我的攀岩鞋太緊了，腳趾好痛"),
                    ("阿凱", "新鞋都會這樣，爬幾次就鬆了"),
                ),
            ),
            (
                "2024-03-16 09:00",
                (
                    ("小美", "下週末去龍洞爬戶外嗎？"),
                    ("阿凱", "要先確認天氣，岩壁濕的話很滑"),
                    ("Alex", "我可以帶快扣和繩子"),
                    ("小美", "我還沒考確保證，誰可以幫我確保？"),
                ),
            ),
            (
                "2024-04-06 20:30",
                (
                    ("阿凱", "那條紫色的抱石路線我終於完攀了"),
                    ("Alex", "厲害！crux 那個動態跳我一直抓不到"),
                    ("小美", "下次一起練指力板"),
                ),
            ),
            (
                "2024-05-11 18:00",
                (
                    ("Alex", "岩館月票漲價了，現在一個月兩千二"),
                    ("阿凱", "要不要一起買十次券比較划算"),
                    ("小美", "好啊，順便問有沒有團體價"),
                ),
            ),
        ),
    ),
    TopicChat(
        "line-fruit",
        "line",
        "鮮果團購 Fresh Picks",
        True,
        "fruit market ads",
        (
            (
                "2024-06-03 08:00",
                (
                    ("果園小陳", "【預購】台南玉井愛文芒果，一箱十斤 850 元，週五出貨"),
                    ("果園小陳", "數量有限，要的請留言 +1"),
                    ("小林", "+1 兩箱"),
                ),
            ),
            (
                "2024-06-17 08:00",
                (
                    ("果園小陳", "玉荷包荔枝到貨！一斤 120，五斤以上免運"),
                    ("果園小陳", "冷藏可放三天，請盡快食用"),
                ),
            ),
            (
                "2024-07-01 08:00",
                (
                    ("果園小陳", "本週特價：金鑽鳳梨三顆 299、紅肉火龍果一箱 450"),
                    ("阿珠", "請問運費怎麼算？"),
                    ("果園小陳", "滿千免運，未滿酌收 150"),
                ),
            ),
            (
                "2024-09-02 08:00",
                (
                    ("果園小陳", "台東鳳梨釋迦開始預購，一箱六顆 680"),
                    ("果園小陳", "匯款後請私訊末五碼"),
                ),
            ),
        ),
    ),
    TopicChat(
        "whatsapp-kim-family",
        "whatsapp",
        "Kim Family",
        True,
        "",
        (
            (
                "2024-02-10 18:00",
                (
                    ("Mom", "Grandma turns 85 next month, let's book a dinner for her"),
                    ("Alex", "How about the Korean BBQ place she liked?"),
                    ("Dad", "She can't chew well anymore, somewhere with soft food"),
                    ("Mom", "Then the tofu house. I'll order a cake too"),
                ),
            ),
            (
                "2024-04-20 21:00",
                (
                    ("Dad", "The doctor says my knee surgery is on May 8"),
                    ("Alex", "I'll take the day off and drive you"),
                    ("Mom", "Recovery is six weeks, we need someone to walk the dog"),
                ),
            ),
            (
                "2024-10-01 19:30",
                (
                    ("Jenny", "Who's coming home for Thanksgiving?"),
                    ("Alex", "Flights are expensive, I'll check the train"),
                    ("Mom", "I'm making the turkey again, Jenny bring the pie"),
                ),
            ),
            (
                "2024-06-15 12:00",
                (
                    ("Jenny", "Alex took me bouldering at the climbing gym, my arms are dead"),
                    ("Mom", "Be careful, don't fall"),
                ),
            ),
            (
                "2024-07-04 17:00",
                (
                    ("Dad", "BBQ at our place for the Fourth, bring folding chairs"),
                    ("Alex", "I'll bring corn and drinks"),
                ),
            ),
            (
                "2024-08-22 20:00",
                (
                    ("Mom", "The dog needs her shots next week"),
                    ("Jenny", "I can take her on Saturday"),
                ),
            ),
            (
                "2024-11-30 10:00",
                (
                    ("Mom", "Christmas this year: a gift exchange, 50 dollar limit"),
                    ("Alex", "Sounds good, I'll draw names"),
                ),
            ),
        ),
    ),
    TopicChat(
        "whatsapp-atlas-team",
        "whatsapp",
        "Atlas team",
        True,
        "",
        (
            (
                "2024-05-06 10:00",
                (
                    ("Priya", "Release 2.4 is due Friday, we still have three blocker bugs"),
                    ("Alex", "I'll take the login crash, it's in the auth module"),
                    ("Marco", "QA needs the build by Wednesday noon"),
                ),
            ),
            (
                "2024-05-13 09:15",
                (
                    ("Marco", "Standup moves to 9:30 starting next week"),
                    ("Priya", "Also please update your tickets before the sprint review"),
                ),
            ),
            (
                "2024-06-20 16:00",
                (
                    ("Priya", "The team offsite is booked for July 12, budget approved"),
                    ("Alex", "Can we do a retro on the delayed launch there?"),
                    ("Marco", "Yes, and the roadmap for Q3"),
                ),
            ),
        ),
    ),
    TopicChat(
        "imessage-mia",
        "imessage",
        "Mia Chen",
        False,
        "",
        (
            (
                "2024-03-05 20:00",
                (
                    ("Mia Chen", "Mochi has been sneezing all day, I booked the vet for Thursday"),
                    ("Alex", "Poor cat, tell me what the vet says"),
                ),
            ),
            (
                "2024-03-23 22:00",
                (
                    ("Alex", "Movie night Saturday? The new Studio Ghibli one is out"),
                    ("Mia Chen", "Yes! I'll make the garlic noodles you liked"),
                    ("Alex", "By the way I tried the climbing gym last week, it was fun"),
                ),
            ),
            (
                "2024-04-14 12:00",
                (
                    ("Mia Chen", "Can you send me your banana bread recipe?"),
                    ("Alex", "Three ripe bananas, a cup of flour, bake 50 minutes"),
                ),
            ),
        ),
    ),
    TopicChat(
        "line-runners",
        "line",
        "晨跑社",
        True,
        "",
        (
            (
                "2024-01-08 06:00",
                (
                    ("教練", "今天河濱跑 10 公里，配速 5 分 30"),
                    ("Alex", "收到，六點在橋下集合"),
                    ("阿豪", "我膝蓋有點痛，今天慢跑就好"),
                ),
            ),
            (
                "2024-02-19 06:00",
                (
                    ("教練", "台北馬拉松報名開始了，全馬名額很快會滿"),
                    ("阿豪", "我報半馬就好"),
                    ("Alex", "我想挑戰全馬，需要開始拉長距離"),
                ),
            ),
            (
                "2024-03-11 06:00",
                (
                    ("教練", "這週練間歇：400 公尺八趟，中間休息 90 秒"),
                    ("Alex", "跑鞋該換了，底都磨平了"),
                ),
            ),
        ),
    ),
    TopicChat(
        "whatsapp-circle",
        "whatsapp",
        "The Circle",
        True,
        "board game nights",
        (
            (
                "2024-02-02 18:00",
                (
                    ("Ben", "Who's hosting Friday?"),
                    ("Alex", "My place, bring Catan and the new expansion"),
                    ("Sara", "Last time took four hours, let's start at 7"),
                ),
            ),
            (
                "2024-03-08 18:30",
                (
                    ("Sara", "I bought Wingspan, can we try it this week?"),
                    ("Ben", "Sure, I'll bring snacks"),
                ),
            ),
        ),
    ),
    TopicChat(
        "line-a-class",
        "line",
        "A班",
        True,
        "badminton club",
        (
            (
                "2024-04-02 19:00",
                (
                    ("小周", "三號場地訂好了，七點到九點"),
                    ("Alex", "我帶一桶球"),
                    ("小周", "今天打雙打，四個人剛好"),
                ),
            ),
            (
                "2024-04-16 19:00",
                (
                    ("小周", "球拍線斷了，誰知道哪裡可以穿線？"),
                    ("阿芳", "體育館旁邊那家，磅數可以自己選"),
                ),
            ),
        ),
    ),
)


def chat_messages(chat: TopicChat) -> list[ChatMessage]:
    out: list[ChatMessage] = []
    for start, lines in chat.talks:
        when = datetime.strptime(start, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        for i, (sender, text) in enumerate(lines):
            out.append(ChatMessage(date=when + timedelta(minutes=3 * i), sender=sender, text=text))
    return out


def load_topic_demo(path: Path, *, notes: bool = True) -> dict[str, int]:
    """Load the topic chats into the chat index at `path`, with the owner's notes unless
    notes=False; message counts by chat id."""
    index = ChatIndex.open(path)
    counts: dict[str, int] = {}
    try:
        for chat in CHATS:
            result = index.replace_chat(
                chat.id,
                app=chat.app,
                title=chat.title,
                is_group=chat.is_group,
                me=OWNER,
                messages=chat_messages(chat),
            )
            index.set_note(chat.id, chat.note if notes else "")
            counts[chat.id] = result.messages
    finally:
        index.close()
    return counts
