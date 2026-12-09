"""Serialization for owner/chat-scoped visual link drafts (no raw pasted URLs or sessions)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json

from tgvio.adapters.telegram.user_source_threads import InspectableMediaItem, LinkOutcome
from tgvio.application.intake import IncomingMedia
from tgvio.domain.job import MediaKind
from tgvio.domain.telegram_links import TelegramLink


@dataclass
class LinkInspectSession:
    token: str
    chat_id: int
    sender_id: int
    expires_at: int
    items: list[InspectableMediaItem]
    selected: set[int] = field(default_factory=set)
    handled: set[int] = field(default_factory=set)
    page: int = 0
    channels: list[tuple[str, str]] = field(default_factory=list)
    back_source_index: int | None = None
    back_page: int = 0
    preview_msg_ids: list[int] = field(default_factory=list)
    outcomes: list[LinkOutcome] = field(default_factory=list)
    input_limited: bool = False
    retry_offset: int = 0
    revision: int = 0
    receipt: str = ""
    media_limited: bool = False

    def dump(self) -> str:
        items = []
        for item in self.items:
            media = item.media
            metadata = {
                key: media.metadata[key]
                for key in ("source_type", "user_source", "discussion_origin_chat", "discussion_origin_post")
                if key in media.metadata
            }
            items.append({
                "media": {
                    "kind": media.kind.value,
                    "caption": media.caption,
                    "size_bytes": media.size_bytes,
                    "name": media.name,
                    "spoiler": media.spoiler,
                    "grouped_id": media.grouped_id,
                    "source_chat_id": media.source_chat_id,
                    "source_message_id": media.source_message_id,
                    "metadata": metadata,
                },
                "post_id": item.post_id,
                "comment_id": item.comment_id,
                "duration_seconds": item.duration_seconds,
                "width": item.width,
                "height": item.height,
                "label": item.label,
                "directly_targeted": item.directly_targeted,
                "origin_chat_ref": item.origin_chat_ref,
                "origin_title": item.origin_title,
            })
        return json.dumps({
            "expires_at": self.expires_at,
            "items": items,
            "selected": sorted(self.selected),
            "handled": sorted(self.handled),
            "page": self.page,
            "channels": self.channels,
            "back_source_index": self.back_source_index,
            "back_page": self.back_page,
            "preview_msg_ids": self.preview_msg_ids,
            "outcomes": [asdict(entry) for entry in self.outcomes],
            "input_limited": self.input_limited,
            "retry_offset": self.retry_offset,
            "revision": self.revision,
            "receipt": self.receipt,
            "media_limited": self.media_limited,
        }, ensure_ascii=False)

    @classmethod
    def load(cls, token: str, chat_id: int, sender_id: int, payload: str) -> LinkInspectSession:
        state = json.loads(payload)
        items = []
        for row in state["items"]:
            data = row.pop("media")
            chat = int(data["source_chat_id"])
            message = int(data["source_message_id"])
            media = IncomingMedia(
                **{**data, "kind": MediaKind(data["kind"]), "source": f"telegram:{chat}:{message}"},
            )
            items.append(InspectableMediaItem(media=media, **row))
        valid = set(range(len(items)))
        handled = set(state["handled"]) & valid
        return cls(
            token=token, chat_id=chat_id, sender_id=sender_id, expires_at=int(state["expires_at"]),
            items=items, selected=set(state["selected"]) & (valid - handled), handled=handled, page=int(state["page"]),
            channels=[tuple(channel) for channel in state["channels"]],
            back_source_index=state["back_source_index"], back_page=int(state["back_page"]),
            preview_msg_ids=[int(mid) for mid in state["preview_msg_ids"]],
            outcomes=[LinkOutcome(TelegramLink(**row["link"]), row["status"]) for row in state["outcomes"]],
            input_limited=bool(state["input_limited"]),
            retry_offset=int(state.get("retry_offset", 0)),
            revision=int(state.get("revision", 0)), receipt=str(state.get("receipt", "")),
            media_limited=bool(state.get("media_limited", False)),
        )
