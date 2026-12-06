"""Pure parsing of Telegram message links (including private/restricted channels).

Supports standard channel/group links, private ``/c/<id>/<msg>`` links, forum
topic links ``/c/<id>/<topic>/<msg>``, comment query links ``?comment=<id>``,
native ``tg://privatepost`` / ``tg://resolve`` deep links, multi-link messages,
and compact ranges like ``https://t.me/c/123456/100-105``.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import parse_qs, urlsplit

_TME_HOSTS = {
    "t.me",
    "www.t.me",
    "telegram.me",
    "www.telegram.me",
    "telegram.dog",
    "www.telegram.dog",
}
_MAX_RANGE_SPAN = 30
_TOKEN_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/[^\s<>\"']+|tg://[^\s<>\"']+",
    re.IGNORECASE,
)
_RESERVED_CHANNEL_HEADS = {
    "c",
    "s",
    "joinchat",
    "addstickers",
    "addemoji",
    "proxy",
    "socks",
    "share",
    "iv",
    "login",
    "boost",
}


_RANGE_RE = re.compile(r"^(\d+)-(\d+)$")


@dataclass(frozen=True, slots=True)
class TelegramLink:
    """A resolved Telegram message reference: ``@username`` or ``-100...`` id."""

    chat: str | int
    message_id: int
    comment_id: int | None = None


def _chat_ref(value: str) -> str | int:
    raw = value.strip().lstrip("@")
    if raw.isdigit():
        return int(raw)
    return f"@{raw}"


def _parse_single_or_range(value: str, *, max_range: int = _MAX_RANGE_SPAN) -> list[TelegramLink]:
    text = (value or "").strip().rstrip(".,;:!?)]}>")
    if not text:
        return []

    if text.lower().startswith("tg://"):
        parts = urlsplit(text)
        query = parse_qs(parts.query)
        host = (parts.hostname or "").lower()
        if host == "privatepost":
            channel = (query.get("channel") or [""])[0].strip()
            post = (query.get("post") or [""])[0].strip()
            if channel.isdigit() and post.isdigit():
                return [TelegramLink(chat=int(f"-100{channel}"), message_id=int(post))]
            return []
        domain = (query.get("domain") or [""])[0].strip()
        post = (query.get("post") or [""])[0].strip()
        if domain and post.isdigit():
            return [TelegramLink(chat=_chat_ref(domain), message_id=int(post))]
        return []

    parts = urlsplit(text if "://" in text else f"https://{text}")
    if (parts.hostname or "").lower() not in _TME_HOSTS:
        return []

    query = parse_qs(parts.query)
    comment_raw = (query.get("comment") or [""])[0].strip()

    segments = [segment for segment in parts.path.split("/") if segment]
    if len(segments) >= 3 and segments[0].lower() == "s":
        segments = segments[1:]
    if len(segments) < 2:
        return []
    head = segments[0]
    if head.lower() == "c":
        # /c/<internal_channel_id>/<message_id> or /c/<internal_channel_id>/<topic_id>/<message_id>
        if len(segments) < 3 or not segments[1].isdigit():
            return []
        chat: str | int = int(f"-100{segments[1]}")
        msg_token = segments[-1]
        if len(segments) >= 4 and not segments[2].isdigit():
            return []
    elif head.startswith("+") or head.lower() == "joinchat":
        return []
    else:
        # /<username>/<message_id> or /<username>/<topic_id>/<message_id>
        chat = _chat_ref(head)
        msg_token = segments[-1]
        if len(segments) >= 3 and not segments[1].isdigit():
            return []

    if comment_raw and msg_token.isdigit():
        post_id = int(msg_token)
        if comment_raw.isdigit():
            return [TelegramLink(chat=chat, message_id=post_id, comment_id=int(comment_raw))]
        comment_range = _RANGE_RE.match(comment_raw)
        if comment_range:
            start = int(comment_range.group(1))
            end = int(comment_range.group(2))
            if start > end:
                start, end = end, start
            if end - start + 1 > max(1, int(max_range)):
                end = start + max(1, int(max_range)) - 1
            return [TelegramLink(chat=chat, message_id=post_id, comment_id=cid) for cid in range(start, end + 1)]

    if msg_token.isdigit():
        return [TelegramLink(chat=chat, message_id=int(msg_token))]

    range_match = _RANGE_RE.match(msg_token)
    if range_match:
        start = int(range_match.group(1))
        end = int(range_match.group(2))
        if start > end:
            start, end = end, start
        if end - start + 1 > max(1, int(max_range)):
            end = start + max(1, int(max_range)) - 1
        return [TelegramLink(chat=chat, message_id=mid) for mid in range(start, end + 1)]

    return []


def parse_telegram_link(value: str | None) -> TelegramLink | None:
    links = _parse_single_or_range(value or "", max_range=1)
    return links[0] if len(links) == 1 else None


def extract_telegram_links(value: str | None, *, max_links: int = _MAX_RANGE_SPAN) -> list[TelegramLink]:
    """Extract one or more Telegram message links (and ranges) from arbitrary text."""

    text = (value or "").strip()
    if not text:
        return []
    if not any(ch.isspace() for ch in text):
        direct = _parse_single_or_range(text, max_range=max_links)
        if direct:
            return direct[:max_links]
    found: list[TelegramLink] = []
    seen: set[tuple[str | int, int]] = set()
    for match in _TOKEN_RE.finditer(text):
        for link in _parse_single_or_range(match.group(0), max_range=max_links):
            key = (link.chat, link.message_id, link.comment_id)
            if key in seen:
                continue
            seen.add(key)
            found.append(link)
            if len(found) >= max_links:
                return found
    return found


def is_telegram_link(value: str | None) -> bool:
    return bool(extract_telegram_links(value, max_links=1))


def extract_telegram_channel(value: str | None) -> str | None:
    """Extract a bare channel ``@username`` from ``https://t.me/<user>`` (no post id)."""

    text = (value or "").strip()
    if not text or extract_telegram_links(text, max_links=1):
        return None
    for match in _TOKEN_RE.finditer(text):
        token = match.group(0).strip().rstrip(".,;:!?)]}>")
        parts = urlsplit(token if "://" in token else f"https://{token}")
        if (parts.hostname or "").lower() not in _TME_HOSTS:
            continue
        segments = [seg for seg in parts.path.split("/") if seg]
        if len(segments) >= 2 and segments[0].lower() == "s":
            segments = segments[1:]
        if len(segments) != 1:
            continue
        head = segments[0].lstrip("@")
        if (
            not head
            or head.startswith("+")
            or head.lower() in _RESERVED_CHANNEL_HEADS
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,63}", head)
        ):
            continue
        return f"@{head}"
    return None


def normalize_chat_input(value: str | None) -> str:
    """Normalize a channel URL, post URL, or ``@username`` into a chat ref string."""

    raw = (value or "").strip()
    if not raw:
        return ""
    links = extract_telegram_links(raw, max_links=1)
    if links:
        return str(links[0].chat)
    channel = extract_telegram_channel(raw)
    if channel:
        return channel
    return raw
