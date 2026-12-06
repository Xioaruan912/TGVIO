"""Comment-thread & multi-link inspection mixin for UserSourceReader."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path

from tgvio.application.intake import IncomingMedia
from tgvio.domain.job import MediaKind
from tgvio.domain.telegram_links import TelegramLink, extract_telegram_links, parse_telegram_link

_MAX_INSPECT_GROUPS = 8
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
class LinkInspectionResult:
    """Aggregated multi-link / multi-thread visual inspection result."""

    items: list[InspectableMediaItem]
    channels: list[tuple[str, str]]
    has_thread_expansion: bool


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
            replies = []
        return (replies, post_caption)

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
        links = extract_telegram_links(url_text)
        if not links:
            single: TelegramLink | None = parse_telegram_link(url_text)
            if single is None:
                return LinkInspectionResult(items=[], channels=[], has_thread_expansion=False)
            links = [single]

        groups: dict[tuple[str | int, int], dict[str, object]] = {}
        for link in links:
            key = (link.chat, int(link.message_id))
            grp = groups.get(key)
            if grp is None:
                if len(groups) >= _MAX_INSPECT_GROUPS:
                    continue
                grp = {"chat": link.chat, "post_id": int(link.message_id), "comment_ids": set(), "whole_post": False}
                groups[key] = grp
            if link.comment_id is not None:
                grp["comment_ids"].add(int(link.comment_id))  # type: ignore[union-attr]
            else:
                grp["whole_post"] = True

        entity_cache: dict[str | int, object] = {}
        semaphore = asyncio.Semaphore(_INSPECT_CONCURRENCY)

        async def inspect_group(grp: dict[str, object]) -> tuple[list[InspectableMediaItem], tuple[str, str] | None]:
            chat_ref = grp["chat"]
            post_id = int(grp["post_id"])  # type: ignore[arg-type]
            comment_ids: set[int] = set(grp["comment_ids"])  # type: ignore[arg-type]
            async with semaphore:
                try:
                    entity = entity_cache.get(chat_ref)
                    if entity is None:
                        entity = await self._resolve_entity(chat_ref)
                        entity_cache[chat_ref] = entity
                except Exception as exc:  # noqa: BLE001
                    self._log.warning("source link could not be resolved: %s", type(exc).__name__)
                    return ([], None)

                origin_title = str(getattr(entity, "title", None) or chat_ref)[:40]
                origin_str = str(chat_ref)
                channel_info = (origin_title, origin_str)
                out: list[InspectableMediaItem] = []

                if comment_ids:
                    replies, post_caption = await self._fetch_comment_thread(entity, post_id)
                    matched: dict[int, object] = {}
                    for m in replies:
                        mid = int(getattr(m, "id", 0) or 0)
                        if mid in comment_ids:
                            matched[mid] = m
                    for cid in sorted(comment_ids):
                        if cid not in matched:
                            fb = await self._fallback_single_comment(entity, post_id, cid)
                            if fb is not None:
                                matched[cid] = fb

                    first_target = next(iter(matched.values()), None)
                    author_id = getattr(first_target, "sender_id", None) if first_target is not None else None
                    author_msgs = self._filter_thread_author_messages(replies, author_id=author_id) if replies else []
                    seen_ids = {int(getattr(m, "id", 0) or 0) for m in author_msgs}
                    for cid, m in sorted(matched.items()):
                        if cid not in seen_ids:
                            author_msgs.append(m)
                            seen_ids.add(cid)
                    author_msgs.sort(key=lambda m: int(getattr(m, "id", 0) or 0))
                    target_groups = {
                        getattr(m, "grouped_id", None)
                        for m in author_msgs
                        if int(getattr(m, "id", 0) or 0) in comment_ids and getattr(m, "grouped_id", None)
                    }
                    for msg in author_msgs:
                        mid = int(getattr(msg, "id", 0) or 0)
                        is_target = (mid in comment_ids) or (
                            getattr(msg, "grouped_id", None) is not None
                            and getattr(msg, "grouped_id", None) in target_groups
                        )
                        insp = self._to_inspectable(
                            msg,
                            post_id=post_id,
                            comment_id=mid,
                            origin_chat_ref=origin_str,
                            origin_title=origin_title,
                            post_caption=post_caption,
                            directly_targeted=is_target,
                            attach_origin=True,
                        )
                        if insp is not None:
                            out.append(insp)
                    return (out, channel_info)

                try:
                    post_msg = await self._client.get_messages(entity, ids=post_id)
                except Exception as exc:  # noqa: BLE001
                    self._log.warning("source link could not be resolved: %s", type(exc).__name__)
                    return ([], channel_info)
                if post_msg is None:
                    return ([], channel_info)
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
                    replies, thread_cap = await self._fetch_comment_thread(entity, post_id)
                    if thread_cap and not post_caption:
                        post_caption = thread_cap
                    author_msgs = self._filter_thread_author_messages(replies)

                if author_msgs:
                    if post_has_video:
                        for msg in post_expanded:
                            insp = self._to_inspectable(
                                msg,
                                post_id=post_id,
                                comment_id=None,
                                origin_chat_ref=origin_str,
                                origin_title=origin_title,
                                post_caption=post_caption,
                                directly_targeted=True,
                                attach_origin=False,
                            )
                            if insp is not None:
                                out.append(insp)
                    for msg in author_msgs:
                        mid = int(getattr(msg, "id", 0) or 0)
                        insp = self._to_inspectable(
                            msg,
                            post_id=post_id,
                            comment_id=mid,
                            origin_chat_ref=origin_str,
                            origin_title=origin_title,
                            post_caption=post_caption,
                            directly_targeted=True,
                            attach_origin=True,
                        )
                        if insp is not None:
                            out.append(insp)
                    return (out, channel_info)

                for msg in post_expanded:
                    insp = self._to_inspectable(
                        msg,
                        post_id=post_id,
                        comment_id=None,
                        origin_chat_ref=origin_str,
                        origin_title=origin_title,
                        post_caption=post_caption,
                        directly_targeted=True,
                        attach_origin=False,
                    )
                    if insp is not None:
                        out.append(insp)
                return (out, channel_info)

        results = await asyncio.gather(*(inspect_group(g) for g in groups.values()))
        all_items: list[InspectableMediaItem] = []
        seen_media: set[tuple[int, int]] = set()
        channels: list[tuple[str, str]] = []
        seen_ch: set[str] = set()
        for group_items, ch_info in results:
            if ch_info is not None and ch_info[1] not in seen_ch:
                seen_ch.add(ch_info[1])
                channels.append(ch_info)
            for item in group_items:
                mkey = (int(item.media.source_chat_id or 0), int(item.media.source_message_id or 0))
                if mkey in seen_media:
                    continue
                seen_media.add(mkey)
                all_items.append(item)
        has_expansion = any(not item.directly_targeted for item in all_items)
        return LinkInspectionResult(items=all_items, channels=channels, has_thread_expansion=has_expansion)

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
