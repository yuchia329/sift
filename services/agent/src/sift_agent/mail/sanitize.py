"""Make email text safe and compact before it is stored or shown to the model.

- Links become `[link: domain]`. No reset, magic-login, unsubscribe or tracking URL reaches
  the model or the app, but the reader still sees which site a link pointed to.
- One-time codes next to words such as "verification code" become `[code removed]`, so
  the agent can never read a login code out of the mailbox (an idea borrowed from Meta's
  Muse). Booking references and order numbers are kept.
- Quoted reply history and signatures are cut: each email of a thread is indexed on its own.
  A forward keeps the message it forwards.
- Invisible characters are removed, full-width letters and digits become ASCII, whitespace
  is collapsed, and the text is capped.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

CODE_REMOVED = "[code removed]"
TRUNCATED = "\n[…truncated]"

# Zero-width and other invisible format characters, and the Unicode tag characters
# (U+E0000-U+E007F): text a model reads but a person cannot see ("ASCII smuggling").
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b-\u200f\u2028\u2029"
    "\u202a-\u202e\u2060-\u206f\u3164\ufeff\uffa0\U000e0000-\U000e007f]"
)
_ANGLE_URL = re.compile(r"<\s*((?:https?://|www\.)[^\s<>]+)\s*>", re.IGNORECASE)
_URL = re.compile(r"(?:https?://|www\.)[^\s<>\"'\[\]{}|\\^`]+", re.IGNORECASE)
_MAILTO = re.compile(r"mailto:([^\s<>\"'?]+)(?:\?[^\s<>\"']*)?", re.IGNORECASE)
_TRAILING_PUNCT = ".,;:!?)'\""

# Words that mark a line as being about a one-time code or a login link.
_SECURITY_CONTEXT = re.compile(
    r"\b(?:verification|verify|one[- ]?time|otp|passcode|pass code|security code|"
    r"log[- ]?in code|sign[- ]?in code|authentication|auth code|2fa|two[- ](?:factor|step)|"
    r"access code|magic link|reset (?:your )?password|password reset|temporary password|"
    r"confirm (?:your )?(?:e-?mail|account|identity|phone)|pin(?: code)?|"
    r"(?:your|the|this|enter(?: the)?|use(?: this| the)?) (?:[\w-]+ ){0,2}code)\b"
    # Chinese (traditional and simplified), Japanese, Korean: no \b, words are not spaced.
    r"|驗證碼|验证码|認證碼|认证码|驗證代碼|验证代码|動態密碼|动态密码|一次性密碼|一次性密码"
    r"|安全碼|安全码|登入碼|登录码|校驗碼|校验码|確認碼|确认码|授權碼|授权码|簡訊密碼|短信密码"
    r"|重設密碼|重设密码|重置密碼|重置密码|臨時密碼|临时密码"
    r"|認証コード|確認コード|認証番号|ワンタイムパスワード|パスコード|セキュリティコード"
    r"|ログインコード|仮パスワード|パスワード(?:の)?再設定"
    r"|인증\s?번호|인증\s?코드|확인\s?코드|보안\s?코드|일회용\s?비밀번호|비밀번호\s?재설정",
    re.IGNORECASE,
)
# Strong signals override the keep-list below.
_STRONG_SECURITY = re.compile(
    r"\b(?:verification|verify|one[- ]?time|otp|passcode|security code|log[- ]?in|sign[- ]?in|"
    r"2fa|two[- ](?:factor|step)|authentication|password)\b"
    r"|驗證碼|验证码|認證碼|认证码|動態密碼|动态密码|一次性密碼|一次性密码|密碼|密码"
    r"|認証コード|ワンタイムパスワード|パスワード|인증|비밀번호",
    re.IGNORECASE,
)
# Lines about bookings, orders or parcels keep their numbers: they are what people look for.
_KEEP_CONTEXT = re.compile(
    r"\b(?:booking|reservation|record locator|confirmation (?:number|no\.?|#)|order|tracking|"
    r"invoice|receipt|flight|ticket|account number|case number|reference)\b"
    r"|訂單|订单|訂位|订位|預訂|预订|預約|预约|訂購|订购|航班|機票|机票|發票|发票|收據|收据"
    r"|追蹤|追踪|物流|包裹|貨運|货运|快遞|快递|注文|予約|配送|伝票番号|주문|예약|배송|송장",
    re.IGNORECASE,
)
# A code ends where letters and digits end, also against Chinese, Japanese or Korean text
# ("驗證碼482913", "482913입니다"), where \b sees no boundary.
_CODE_TOKEN = re.compile(
    r"(?<![A-Z0-9])(?:[A-Z]-)?(?=[A-Z0-9]*\d)[A-Z0-9]{4,10}(?![A-Z0-9])"
    r"|(?<![A-Z0-9])\d{3}[ -]\d{3}(?![A-Z0-9])",
    re.IGNORECASE,
)
# Codes are masked outside the [link: domain] markers: "1password.com" stays readable.
_MASKABLE = re.compile(rf"(\[link: [^\]]*\])|{_CODE_TOKEN.pattern}", re.IGNORECASE)
_CODE_ONLY_LINE = re.compile(r"^\W*(?:[A-Z]-)?(?=[A-Z0-9 -]*\d)[A-Z0-9][A-Z0-9 -]{2,12}\W*$", re.I)
_CODE_WINDOW = 3  # non-empty lines after a security line whose codes are masked too

# Where the quoted history of a reply starts.
_ON_WROTE = re.compile(
    r"^On .{4,300}(?:wrote|schrieb|a écrit|escribió)\s*:\s*$"
    # Gmail and Apple Mail in Chinese: "… <jane@x.com> 於 … 寫道：". The address tells it
    # from a sentence that introduces a quote ("老師在評語中寫道：").
    r"|^.{0,300}@.{0,300}(?:寫道|写道)\s*[:：]\s*$"
    r"|^\d{4} ?年 ?\d{1,2} ?月 ?\d{1,2} ?日.{1,200}@.{1,200}[:：]\s*$",  # Gmail in Japanese
    re.IGNORECASE,
)
_ORIGINAL_MESSAGE = re.compile(
    r"^-{2,}\s*(?:Original Message|原始郵件|原始邮件|原始訊息|元のメッセージ)\s*-{2,}\s*$",
    re.IGNORECASE,
)
_UNDERSCORES = re.compile(r"^_{10,}\s*$")  # Outlook's rule above a From/Sent block
# Outlook-style header block (English, Chinese, Japanese); only counts with a Sent/Date line
_FROM_LINE = re.compile(r"^(?:From: |(?:寄件者|發件人|发件人|差出人) ?[:：]).+$")
_SENT_LINE = re.compile(
    r"^(?:Sent|Date): |^(?:寄件日期|傳送時間|發送時間|发送时间|日期|时间|送信日時|日付) ?[:：]",
    re.IGNORECASE,
)
# Where a forwarded message starts: Gmail, Apple Mail, Thunderbird, Yahoo, mutt, Notes and
# some translations. Outlook writes the same From/Sent block above a forward as above the
# history of a reply: only the subject ("FW: …") tells them apart, see `is_forward_subject`.
_FORWARD_BANNER = re.compile(
    r"^(?:-{2,} ?(?:forwarded (?:message|by|e-?mail)|weitergeleitete nachricht|"
    r"message transf[ée]r[ée]|mensaje reenviado|messaggio inoltrato|mensagem encaminhada|"
    r"doorgestuurd bericht|[^-]*(?:转发|轉寄|轉發|転送)).*-{2,}"
    r"|(?:begin forwarded message|anfang der weitergeleiteten nachricht|"
    r"d[ée]but du message r[ée]exp[ée]di[ée]|inicio del mensaje reenviado|"
    r"inizio messaggio inoltrato|begin doorgestuurd bericht|"
    r"in[íi]cio da mensagem (?:re)?encaminhada) ?[:：])$",
    re.IGNORECASE,
)
# "Fwd:", "FW:" and localized prefixes (WG: German, TR: French, RV: Spanish, ENC: Portuguese,
# VS:/VB: Nordic, 转发/轉寄: Chinese), after any "[External]"-style tags.
_FORWARD_SUBJECT = re.compile(
    r"^\s*(?:\[[^\]]{0,60}\]\s*)*(?:fwd?|wg|tr|rv|enc|vs|vb|转发|轉寄|轉發|転送)\s*[:：]",
    re.IGNORECASE,
)
_SIGNATURE = "-- "  # RFC 3676: dash, dash, space, alone on its line
_SPACES = re.compile(r"[ \t\f\v\u00a0\u2000-\u200a\u3000]+")
# Scripts written without spaces between words: kana, Han (Chinese characters, kanji), the
# iteration and zero marks (々 in 佐々木, 〇) and halfwidth katakana. Hangul is left out:
# Korean puts spaces between words.
CJK_CHARS = (
    "\u3005-\u3007\u303b\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff"
    "\uf900-\ufaff\uff66-\uff9f\U00020000-\U0002fa1f"
)
# Full-width digits and Latin letters ("１２３４５６", "ＡＢＣ"), common in Chinese and Japanese
_FULL_WIDTH = str.maketrans(
    {
        chr(code): chr(code - 0xFEE0)
        for start, end in ((0xFF10, 0xFF19), (0xFF21, 0xFF3A), (0xFF41, 0xFF5A))
        for code in range(start, end + 1)
    }
)
_CJK_THEN_WORD = re.compile(f"(?<=[{CJK_CHARS}])(?=[^\\W{CJK_CHARS}])")
_WORD_THEN_CJK = re.compile(f"(?<=[^\\W{CJK_CHARS}])(?=[{CJK_CHARS}])")
_BLANK_LINES = re.compile(r"\n{3,}")
# CJK characters and punctuation (、。「」 and the full-width ，！？：（）)
_TRAILING_CJK = re.compile(f"[{CJK_CHARS}\u3000-\u303f\uff01-\uff0f\uff1a-\uff20\uff5b-\uff65]")


def sanitize_text(
    text: str,
    max_chars: int | None = None,
    *,
    forwarded: bool = False,
    history: bool = True,
    codes: bool = True,
) -> str:
    """Clean a whole email body. See the module docstring.

    `forwarded` is for an email whose subject marks it as a forward (`is_forward_subject`):
    its first reply marker then starts the forwarded message, which is kept. With `history`
    off nothing is cut: for text that is not an email, such as a proposal's notes. With `codes`
    off, codes are kept: for the owner's own photos, whose ID numbers they want to find.
    """
    if not text:
        return ""
    text = _INVISIBLE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    # Links go before anything can split them: a URL cut in two would leave its tail behind.
    raw_lines = [space_cjk(_strip_links(normalize_width(line))) for line in text.split("\n")]
    if history:
        lines = _cut_history(raw_lines, forwarded=forwarded)
    else:
        lines = [_SPACES.sub(" ", line).strip() for line in raw_lines]
    if codes:
        lines = _mask_codes(lines)
    cleaned = _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()
    if max_chars is not None and len(cleaned) > max_chars:
        cut = cleaned[:max_chars]
        boundary = max(cut.rfind("\n"), cut.rfind(" "))
        if boundary > max_chars * 0.8:
            cut = cut[:boundary]
        cleaned = cut.rstrip() + TRUNCATED
    return cleaned


def sanitize_line(text: str, max_chars: int = 500) -> str:
    """Clean a one-line field such as a subject: codes and links removed, whitespace collapsed."""
    if not text:
        return ""
    line = _INVISIBLE.sub("", text).replace("\n", " ").replace("\r", " ")
    line = _SPACES.sub(" ", space_cjk(_strip_links(normalize_width(line)))).strip()
    return _mask_codes([line])[0][:max_chars]


def space_cjk(text: str) -> str:
    """A space between Chinese or Japanese text and a word in another script.

    "我的iPhone手機" -> "我的 iPhone 手機": "iPhone" can then be found as a word.
    """
    return _WORD_THEN_CJK.sub(" ", _CJK_THEN_WORD.sub(" ", text))


def normalize_width(text: str) -> str:
    """Full-width digits and Latin letters as ASCII: "認証コード：１２３４５６" has a code."""
    return text.translate(_FULL_WIDTH)


def is_forward_subject(subject: str) -> bool:
    """True when a subject starts with a forward prefix such as "Fwd:", "FW:" or "WG:".

    "Re: Fwd: …" is a reply. The answer is meant for `sanitize_text(forwarded=...)`.
    """
    return bool(subject) and _FORWARD_SUBJECT.match(_INVISIBLE.sub("", subject)) is not None


def link_domain(url: str) -> str:
    candidate = url if "://" in url else "http://" + url
    try:
        host = urlsplit(candidate).hostname or ""
    except ValueError:
        host = ""
    host = host.lower().removeprefix("www.")
    return host or "unknown site"


def _strip_links(line: str) -> str:
    if "http" not in line.lower() and "www." not in line.lower() and "mailto:" not in line.lower():
        return line
    line = _MAILTO.sub(lambda m: m.group(1), line)
    line = _ANGLE_URL.sub(lambda m: m.group(1), line)

    def replace(match: re.Match[str]) -> str:
        url = match.group(0)
        trailing = ""
        # Punctuation, and Chinese or Japanese text written right after the link
        # ("…/a連結"), are not part of it. Text inside it stays in: "…/ログイン1234?t=…".
        while url and (url[-1] in _TRAILING_PUNCT or _TRAILING_CJK.match(url[-1])):
            trailing = url[-1] + trailing
            url = url[:-1]
        return f"[link: {link_domain(url)}]{trailing}"

    line = _URL.sub(replace, line)
    # "Click here [link: x.com] [link: x.com]" -> one marker
    return re.sub(r"(\[link: [^\]]+\])(?:\s*\1)+", r"\1", line)


def _mask_codes(lines: list[str]) -> list[str]:
    """Mask the codes of a security line, of the next few lines and of the line just above."""
    out = list(lines)
    window = 0
    previous: int | None = None  # the last non-empty line
    for index, line in enumerate(lines):
        if _SECURITY_CONTEXT.search(line) and not _keeps_numbers(line):
            out[index] = _mask_tokens(line)
            if previous is not None:  # "482913" above "Use this code to sign in"
                out[previous] = _mask_nearby(out[previous])
            window = _CODE_WINDOW
        elif window > 0 and line:
            out[index] = _mask_nearby(line)
            window -= 1
        if line:
            previous = index
    return out


def _keeps_numbers(line: str) -> bool:
    """A line about a booking, an order or a parcel, and not about a login."""
    return bool(_KEEP_CONTEXT.search(line)) and not _STRONG_SECURITY.search(line)


def _mask_nearby(line: str) -> str:
    """A line next to a security line: a code alone on it goes, codes in a sentence too."""
    if _CODE_ONLY_LINE.match(line):
        return CODE_REMOVED
    return line if _keeps_numbers(line) else _mask_tokens(line)


def _mask_tokens(line: str) -> str:
    return _MASKABLE.sub(lambda match: match.group(1) or CODE_REMOVED, line)


def _cut_history(raw_lines: list[str], *, forwarded: bool) -> list[str]:
    """Drop quoted lines, and everything after a reply marker or a signature separator.

    A forwarded message is kept whole, from where it starts (`_forward_start`) to the end: its
    header block, its text and its own quoted history. Only the note above it is cut.
    """
    lines = [_SPACES.sub(" ", line).strip() for line in raw_lines]
    forward = _forward_start(lines, forwarded=forwarded)
    kept: list[str] = []
    seen_content = False
    for index in range(len(lines) if forward is None else forward):
        line = lines[index]
        if line.startswith(">"):
            continue
        if seen_content and (raw_lines[index] == _SIGNATURE or _is_reply_marker(lines, index)):
            break
        if line:
            seen_content = True
        kept.append(line)
    if forward is not None:
        kept.extend(lines[forward:])
    return kept


def _forward_start(lines: list[str], *, forwarded: bool) -> int | None:
    """The line where a forwarded message starts, or None when the email is not a forward.

    That is a forward banner; or a reply marker above any text of the sender's own (a reply
    has some: this is a forward without a note); or, when the subject says the email is a
    forward, its first reply marker. A reply marker below the sender's text makes the email a
    reply: a banner further down belongs to the quoted history.
    """
    seen_content = False
    for index, line in enumerate(lines):
        if not line or line.startswith(">"):
            continue
        if _FORWARD_BANNER.match(line):
            return index
        if _is_reply_marker(lines, index):
            # "On … wrote:" on top starts a bottom-posted reply, not a forward
            if forwarded or not (seen_content or line.startswith("On ")):
                return index
            return None
        seen_content = True
    return None


def _is_reply_marker(lines: list[str], index: int) -> bool:
    line = lines[index]
    if _ON_WROTE.match(line) or _ORIGINAL_MESSAGE.match(line):
        return True
    if _UNDERSCORES.match(line):  # Outlook's rule, not a receipt's: a From/Sent block follows
        return any(_is_header_block(lines, after) for after in range(index + 1, index + 4))
    # "On Mon, 3 Mar 2025 at 09:00, Jane Doe <" + "jane@x.com> wrote:" split over two lines
    if line.startswith("On ") and index + 1 < len(lines):
        joined = f"{line} {lines[index + 1]}"
        if _ON_WROTE.match(joined):
            return True
    return _is_header_block(lines, index)


def _is_header_block(lines: list[str], index: int) -> bool:
    """An Outlook-style "From:" line with a "Sent:" or "Date:" line below it."""
    if index >= len(lines) or not _FROM_LINE.match(lines[index]):
        return False
    return any(_SENT_LINE.match(candidate) for candidate in lines[index + 1 : index + 4])
