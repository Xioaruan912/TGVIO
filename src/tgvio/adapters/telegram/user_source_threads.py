"""Comment-thread & multi-link inspection mixin for UserSourceReader."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from tgvio.application.intake import IncomingMedia
from tgvio.domain.job import MediaKind
from tgvio.domain.telegram_links import TelegramLink, extract_telegram_links, parse_telegram_link

_MAX_INSPECT_GROUPS = 8
_MAX_BATCH_REFERENCES = 100
_INSPECT_GROUP_TIMEOUT = 30
_INSPECT_CONCURRENCY = 3
_THUMB_LIMIT_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class ResolvedLinkResult:
    """Resolved media from a Telegram link plus optional full comment-thread media."""

    media: list[IncomingMedia]
    thread_media: list[IncomingMedia] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class InspectableMediaItem:
    """One selectable video/photo item surfaced by link or post inspection."""

    media: IncomingMedia
    post_id: int
    comment_id: int | None
    duration_seconds: float | None
    width: int | None
    height: int | None
    label: str
    directly_targeted: bool
    origin_chat_ref: str
    origin_title: str


@dataclass(frozen=True, slots=True)
class LinkOutcome:
    link: TelegramLink
    status: Literal["resolved", "no_media", "error", "deferred"]


@dataclass(frozen=True, slots=True)
class LinkInspectionResult:
    """Aggregated multi-link / multi-thread visual inspection result."""

    items: list[InspectableMediaItem]
    channels: list[tuple[str, str]]
    has_thread_expansion: bool
    outcomes: list[LinkOutcome] = field(default_factory=list)
    input_limited: bool = False


class UserSourceThreadsMixin:
    """Resolves comment-section videos, multi-link bundles, and embedded thumbnails."""

    @staticmethod
    def _attach_discussion_context(
        items: list[IncomingMedia],
        origin_chat: str | int,
        origin_post: int,
        post_caption: str = "",
    ) -> list[IncomingMedia]:
        if not items:
            return []
        updated: list[IncomingMedia] = []
        for item in items:
            meta = dict(item.metadata)
            meta["discussion_origin_chat"] = str(origin_chat)
            meta["discussion_origin_post"] = int(origin_post)
            updated.append(replace(item, metadata=meta))
        clean_caption = (post_caption or "").strip()
        if clean_caption and not any(i.caption.strip() for i in updated):
            updated[0] = replace(updated[0], caption=clean_caption)
        return updated

    async def _fetch_comment_thread(self, entity, post_id: int) -> tuple[list, str]:
        replies, caption, _failed = await self._inspect_comment_thread(entity, post_id)
        return replies, caption

    async def _inspect_comment_thread(self, entity, post_id: int) -> tuple[list, str, bool]:
        post_caption = ""
        with suppress(Exception):
            post_msg = await self._client.get_messages(entity, ids=int(post_id))
            if post_msg is not None:
                post_caption = str(getattr(post_msg, "message", "") or "").strip()
        replies: list = []
        try:
            async for msg in self._client.iter_messages(
                entity,
                reply_to=int(post_id),
                reverse=True,
                limit=250,
            ):
                replies.append(msg)
        except Exception:  # noqa: BLE001 - mock clients or disabled threads degrade gracefully
            return ([], post_caption, True)
        return (replies, post_caption, False)

    async def _fallback_single_comment(self, entity, post_id: int, comment_id: int):
        if callable(self._client):
            with suppress(Exception):
                from telethon.tl.functions.messages import GetDiscussionMessageRequest

                disc = await self._client(GetDiscussionMessageRequest(peer=entity, msg_id=int(post_id)))
                msgs = getattr(disc, "messages", None)
                if msgs:
                    disc_peer = getattr(msgs[0], "peer_id", None)
                    if disc_peer is not None:
                        target = await self._client.get_messages(disc_peer, ids=int(comment_id))
                        if target is not None:
                            return target
        with suppress(Exception):
            return await self._client.get_messages(entity, ids=int(comment_id))
        return None

    def _filter_thread_author_messages(self, replies: list, *, author_id: int | None = None) -> list:
        if author_id is not None:
            if int(author_id) < 0:
                kept = [
                    m
                    for m in replies
                    if (getattr(m, "sender_id", None) is not None and int(m.sender_id) < 0)
                    or bool(getattr(m, "post", False))
                ]
            else:
                kept = [m for m in replies if getattr(m, "sender_id", None) == int(author_id)]
            if any(self._to_media(m) is not None for m in kept):
                return kept
        admin_msgs = [
            m
            for m in replies
            if (getattr(m, "sender_id", None) is not None and int(m.sender_id) < 0)
            or bool(getattr(m, "post", False))
        ]
        if any(self._to_media(m) is not None for m in admin_msgs):
            return admin_msgs
        video_msgs = [m for m in replies if self._to_media(m) is not None and self._is_video(m)]
        return video_msgs or [m for m in replies if self._to_media(m) is not None]

    def _filter_thread_author_media(
        self,
        replies: list,
        *,
        author_id: int | None = None,
    ) -> list[IncomingMedia]:
        return self._to_media_list(self._filter_thread_author_messages(replies, author_id=author_id))

    def _to_inspectable(
        self,
        message,
        *,
        post_id: int,
        comment_id: int | None,
        origin_chat_ref: str,
        origin_title: str,
        post_caption: str,
        directly_targeted: bool,
        attach_origin: bool,
    ) -> InspectableMediaItem | None:
        item = self._to_media(message)
        if item is None:
            return None
        if attach_origin:
            meta = dict(item.metadata)
            meta["discussion_origin_chat"] = str(origin_chat_ref)
            meta["discussion_origin_post"] = int(post_id)
            item = replace(item, metadata=meta)
        if not item.caption.strip() and post_caption.strip():
            item = replace(item, caption=post_caption.strip())
        duration = self._message_duration(message)
        width, height = self._message_dimensions(message)
        raw_cap = (item.caption or "").strip().splitlines()[0].strip() if item.caption else ""
        snippet = raw_cap or (item.name or "").strip() or (f"评论 #{comment_id}" if comment_id else f"帖子 #{post_id}")
        if len(snippet) > 26:
            snippet = snippet[:25].rstrip() + "…"
        prefix = f"#{post_id}·评{comment_id}" if comment_id is not None else f"#{post_id}"
        return InspectableMediaItem(
            media=item,
            post_id=int(post_id),
            comment_id=int(comment_id) if comment_id is not None else None,
            duration_seconds=duration,
            width=width,
            height=height,
            label=f"{prefix} · {snippet}",
            directly_targeted=bool(directly_targeted),
            origin_chat_ref=str(origin_chat_ref),
            origin_title=str(origin_title),
        )

    async def inspect_links(self, url_text: str) -> LinkInspectionResult:
        links = extract_telegram_links(url_text, max_links=_MAX_BATCH_REFERENCES + 1)
        if not links:
            single = parse_telegram_link(url_text)
            links = [single] if single is not None else []
        result = await self.inspect_references(links[:_MAX_BATCH_REFERENCES])
        return replace(result, input_limited=len(links) > _MAX_BATCH_REFERENCES)

    async def inspect_references(self, links: list[TelegramLink]) -> LinkInspectionResult:
        groups: dict[tuple[str | int, int], list[TelegramLink]] = {}
        for link in dict.fromkeys(links):
            groups.setdefault((link.chat, link.message_id), []).append(link)

        semaphore = asyncio.Semaphore(_INSPECT_CONCURRENCY)

        async def inspect_group(
            chat_ref: str | int, post_id: int, refs: list[TelegramLink],
        ) -> tuple[list[InspectableMediaItem], tuple[str, str] | None, list[LinkOutcome]]:
            async with semaphore:
                try:
                    return await asyncio.wait_for(
                        self._inspect_group(chat_ref, post_id, refs),
                        timeout=_INSPECT_GROUP_TIMEOUT,
                    )
                except Exception as exc:  # one bad post must not hide the rest
                    self._log.warning("source link inspection failed: %s", type(exc).__name__)
                    return [], None, [LinkOutcome(ref, "error") for ref in refs]

        batches = list(groups.items())
        result = await asyncio.gather(
            *(inspect_group(chat, post, refs) for (chat, post), refs in batches[:_MAX_INSPECT_GROUPS]),
        )
        items: dict[tuple[int, int], InspectableMediaItem] = {}
        channels: dict[str, tuple[str, str]] = {}
        outcomes: dict[TelegramLink, LinkOutcome] = {}
        for group_items, channel, statuses in result:
            if channel is not None:
                channels.setdefault(channel[1], channel)
            outcomes.update((entry.link, entry) for entry in statuses)
            for item in group_items:
                key = (int(item.media.source_chat_id or 0), int(item.media.source_message_id or 0))
                if key not in items or (item.directly_targeted and not items[key].directly_targeted):
                    items[key] = item
        return LinkInspectionResult(
            items=list(items.values()),
            channels=list(channels.values()),
            has_thread_expansion=any(not item.directly_targeted for item in items.values()),
            outcomes=[outcomes.get(link, LinkOutcome(link, "deferred")) for link in dict.fromkeys(links)],
        )

    async def _inspect_group(
        self, chat_ref: str | int, post_id: int, refs: list[TelegramLink],
    ) -> tuple[list[InspectableMediaItem], tuple[str, str], list[LinkOutcome]]:
        entity = await self._resolve_entity(chat_ref)
        origin_title = str(getattr(entity, "title", None) or chat_ref)[:40]
        origin_str = str(chat_ref)
        channel = (origin_title, origin_str)
        comment_ids = {ref.comment_id for ref in refs if ref.comment_id is not None}
        whole_post = any(ref.comment_id is None for ref in refs)
        out: list[InspectableMediaItem] = []
        statuses: list[LinkOutcome] = []
        replies: list = []
        thread_caption = ""
        thread_failed = False

        def add(msg, comment_id: int | None, caption: str, targeted: bool) -> bool:
            insp = self._to_inspectable(
                msg,
                post_id=post_id,
                comment_id=comment_id,
                origin_chat_ref=origin_str,
                origin_title=origin_title,
                post_caption=caption,
                directly_targeted=targeted,
                attach_origin=comment_id is not None,
            )
            if insp is None:
                return False
            out.append(insp)
            return True

        if comment_ids:
            replies, thread_caption, thread_failed = await self._inspect_comment_thread(entity, post_id)
            matched = {
                int(getattr(m, "id", 0) or 0): m
                for m in replies if int(getattr(m, "id", 0) or 0) in comment_ids
            }
            for cid in sorted(comment_ids):
                if cid not in matched:
                    fallback = await self._fallback_single_comment(entity, post_id, cid)
                    if fallback is not None:
                        matched[cid] = fallback
            valid_ids = {cid for cid, msg in matched.items() if self._to_media(msg) is not None}
            first_target = next(iter(matched.values()), None)
            author_id = getattr(first_target, "sender_id", None)
            author_msgs = self._filter_thread_author_messages(replies, author_id=author_id) if replies else []
            seen_ids = {int(getattr(m, "id", 0) or 0) for m in author_msgs}
            author_msgs.extend(msg for cid, msg in matched.items() if cid not in seen_ids)
            target_groups = {
                getattr(msg, "grouped_id", None)
                for cid, msg in matched.items() if cid in valid_ids and getattr(msg, "grouped_id", None)
            }
            # If none of the explicitly requested comments were readable,
            # do not silently substitute unrelated thread media.
            if valid_ids:
                for msg in sorted(author_msgs, key=lambda m: int(getattr(m, "id", 0) or 0)):
                    mid = int(getattr(msg, "id", 0) or 0)
                    add(msg, mid, thread_caption, mid in valid_ids or getattr(msg, "grouped_id", None) in target_groups)
            statuses.extend(
                LinkOutcome(ref, "resolved" if ref.comment_id in valid_ids else "error" if thread_failed else "no_media")
                for ref in refs if ref.comment_id is not None
            )

        if whole_post:
            start = len(out)
            post_failed = False
            try:
                post_msg = await self._client.get_messages(entity, ids=post_id)
                if post_msg is not None:
                    expanded = await self._expand(post_msg)
                    post_has_video = any(self._is_video(msg) for msg in expanded)
                    caption = str(getattr(post_msg, "message", "") or "").strip()
                    reply_meta = getattr(post_msg, "replies", None)
                    has_comments = bool(
                        reply_meta
                        and getattr(reply_meta, "comments", False)
                        and int(getattr(reply_meta, "replies", 0) or 0) > 0
                    )
                    author_msgs = []
                    if has_comments or (not self._to_media_list(expanded) and bool(getattr(post_msg, "post", False))):
                        if not comment_ids:
                            replies, thread_caption, thread_failed = await self._inspect_comment_thread(entity, post_id)
                        author_msgs = self._filter_thread_author_messages(replies)
                    if not author_msgs or post_has_video:
                        for msg in expanded:
                            add(msg, None, caption or thread_caption, True)
                    for msg in author_msgs:
                        add(msg, int(getattr(msg, "id", 0) or 0), caption or thread_caption, True)
            except Exception as exc:
                self._log.warning("source post inspection failed: %s", type(exc).__name__)
                post_failed = True
            status = "error" if post_failed or thread_failed else "resolved" if len(out) > start else "no_media"
            statuses.extend(LinkOutcome(ref, status) for ref in refs if ref.comment_id is None)

        return out, channel, statuses

    async def inspect_post_items(self, chat_id: int, post_id: int) -> LinkInspectionResult:
        try:
            entity = await self._resolve_entity(int(chat_id))
        except Exception:  # noqa: BLE001
            return LinkInspectionResult(items=[], channels=[], has_thread_expansion=False)
        origin_title = self.title_for(int(chat_id))
        origin_ref = self.label_for(int(chat_id)) or str(int(chat_id))
        try:
            post_msg = await self._client.get_messages(entity, ids=int(post_id))
        except Exception:  # noqa: BLE001
            return LinkInspectionResult(items=[], channels=[(origin_title, origin_ref)], has_thread_expansion=False)
        if post_msg is None:
            return LinkInspectionResult(items=[], channels=[(origin_title, origin_ref)], has_thread_expansion=False)
        post_expanded = await self._expand(post_msg)
        post_has_video = any(self._is_video(m) for m in post_expanded)
        post_caption = str(getattr(post_msg, "message", "") or "").strip()
        replies_meta = getattr(post_msg, "replies", None)
        has_comments = bool(
            replies_meta
            and getattr(replies_meta, "comments", False)
            and int(getattr(replies_meta, "replies", 0) or 0) > 0
        )
        author_msgs: list = []
        if has_comments or (not self._to_media_list(post_expanded) and bool(getattr(post_msg, "post", False))):
            replies, thread_cap = await self._fetch_comment_thread(entity, int(post_id))
            if thread_cap and not post_caption:
                post_caption = thread_cap
            author_msgs = self._filter_thread_author_messages(replies)

        items: list[InspectableMediaItem] = []
        if author_msgs:
            if post_has_video:
                for msg in post_expanded:
                    insp = self._to_inspectable(
                        msg,
                        post_id=int(post_id),
                        comment_id=None,
                        origin_chat_ref=origin_ref,
                        origin_title=origin_title,
                        post_caption=post_caption,
                        directly_targeted=True,
                        attach_origin=False,
                    )
                    if insp is not None:
                        items.append(insp)
            for msg in author_msgs:
                mid = int(getattr(msg, "id", 0) or 0)
                insp = self._to_inspectable(
                    msg,
                    post_id=int(post_id),
                    comment_id=mid,
                    origin_chat_ref=origin_ref,
                    origin_title=origin_title,
                    post_caption=post_caption,
                    directly_targeted=True,
                    attach_origin=True,
                )
                if insp is not None:
                    items.append(insp)
        else:
            for msg in post_expanded:
                insp = self._to_inspectable(
                    msg,
                    post_id=int(post_id),
                    comment_id=None,
                    origin_chat_ref=origin_ref,
                    origin_title=origin_title,
                    post_caption=post_caption,
                    directly_targeted=True,
                    attach_origin=False,
                )
                if insp is not None:
                    items.append(insp)
        return LinkInspectionResult(items=items, channels=[(origin_title, origin_ref)], has_thread_expansion=False)

    async def fetch_inspectable_thumb(self, item: InspectableMediaItem, target_dir: Path, idx: int) -> Path | None:
        media = item.media
        if media.source_chat_id is None or media.source_message_id is None:
            return None
        message = None
        with suppress(Exception):
            message = await self._client.get_messages(int(media.source_chat_id), ids=int(media.source_message_id))
        if message is None:
            origin_raw = (media.metadata or {}).get("discussion_origin_chat")
            origin_post = (media.metadata or {}).get("discussion_origin_post")
            if origin_raw and origin_post is not None and callable(getattr(self._client, "iter_messages", None)):
                origin_chat: str | int = int(str(origin_raw)) if str(origin_raw).lstrip("-").isdigit() else str(origin_raw)
                target_id = int(media.source_message_id)
                with suppress(Exception):
                    async for reply in self._client.iter_messages(
                        origin_chat,
                        reply_to=int(origin_post),
                        min_id=max(0, target_id - 1),
                        max_id=target_id + 1,
                        limit=5,
                    ):
                        if int(getattr(reply, "id", 0) or 0) == target_id:
                            message = reply
                            break
        if message is None or not self._message_has_thumbnail(message):
            return None
        path = Path(target_dir) / f"lkthumb-{idx}.jpg"
        try:
            downloaded = await self._client.download_media(message, file=str(path), thumb=-1)
        except Exception:  # noqa: BLE001
            return None
        result = Path(downloaded) if downloaded else path
        if not self._usable(result, _THUMB_LIMIT_BYTES):
            return None
        return result

    async def resolve_link_bundle(self, url: str) -> ResolvedLinkResult:
        res = await self.inspect_links(url)
        if not res.items:
            return ResolvedLinkResult(media=[], thread_media=[])
        targeted = [it.media for it in res.items if it.directly_targeted]
        all_media = [it.media for it in res.items]
        primary = targeted or all_media
        if res.has_thread_expansion and len(all_media) > len(primary):
            return ResolvedLinkResult(media=primary, thread_media=all_media)
        return ResolvedLinkResult(media=primary, thread_media=[])

    async def resolve_link(self, url: str) -> list[IncomingMedia]:
        return (await self.resolve_link_bundle(url)).media
