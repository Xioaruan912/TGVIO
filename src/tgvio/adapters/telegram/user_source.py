"""Owner-driven source reader backed by the personal-account session.

The owner picks content from the TGVIO chat (``/pick``) or sends a
Telegram message link; this reader reads that message — including the whole
media group when it is an album — and turns it into durable ``IncomingMedia``.
It never listens to source chats on its own.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime
import logging
from pathlib import Path
from typing import Sequence

from telethon import utils

from tgvio.domain.ad_filter import (
    AD_THRESHOLD,
    AdSignals,
    ad_verdict,
    content_fingerprint,
    normalize_caption,
)
from tgvio.domain.job import MediaKind
from tgvio.domain.telegram_links import TelegramLink, extract_telegram_links, parse_telegram_link
from tgvio.application.intake import IncomingMedia
from tgvio.adapters.telegram.media_classify import (
    classify_message_media,
    extract_dimensions,
    extract_duration,
    extract_filename,
    is_video_message,
)
from tgvio.adapters.telegram.media_downloader import TelethonMediaDownloader

_ALBUM_SPAN = 15
_LIST_WINDOW = 600
_VIDEO_SCAN_WINDOW = 1200
_ADJACENT_CAPTION_MAX_SECONDS = 15.0
_ADJACENT_CAPTION_MAX_CHARS = 240
_THUMBNAIL_MAX_BYTES = 1024 * 1024
_PHOTO_FALLBACK_MAX_BYTES = 2 * 1024 * 1024
_VIDEO_PARTIAL_MAX_BYTES = 4 * 1024 * 1024
_VIDEO_PARTIAL_TIMEOUT = 6.0


@dataclass(frozen=True, slots=True)
class ThumbnailCandidate:
    """A local preview source: an image, or a video fragment needing a frame."""

    path: Path
    needs_frame: bool = False


@dataclass(frozen=True, slots=True)
class ResolvedLinkResult:
    """Resolved media from a Telegram link plus optional full comment-thread media."""

    media: list[IncomingMedia]
    thread_media: list[IncomingMedia] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class SourceMediaSummary:
    """One selectable item: a single media message or a full media group."""

    message_id: int
    kinds: tuple[MediaKind, ...]
    item_count: int
    size_bytes: int
    duration_seconds: float | None
    date: datetime | None
    grouped_id: int | None
    video_count: int = 0
    photo_count: int = 0
    caption: str = ""
    fingerprint: str = ""
    width: int | None = None
    height: int | None = None
    ad_score: int = 0
    ad_reasons: tuple[str, ...] = ()
    already_submitted: bool = False

    @property
    def is_ad(self) -> bool:
        return bool(self.ad_reasons) and self.ad_reasons != ("released",) and self.ad_score >= AD_THRESHOLD

    @property
    def has_video(self) -> bool:
        if self.video_count:
            return True
        return any(kind in {MediaKind.VIDEO, MediaKind.AUDIO} for kind in self.kinds)

    @property
    def is_photo_only(self) -> bool:
        if self.item_count and self.photo_count == self.item_count:
            return True
        return all(kind == MediaKind.PHOTO for kind in self.kinds)


class UserSourceDownloader:
    """Routes ``user_source`` items through whichever personal client is ready.

    The session may be authorized after startup (in-Bot login), so the delegate
    downloader is resolved lazily instead of being bound once at wiring time.
    """

    def __init__(
        self,
        coordinator,
        *,
        download_workers: int = 4,
        part_size_kb: int = 512,
        shard_retries: int = 3,
    ) -> None:
        self._coordinator = coordinator
        self._download_workers = max(1, int(download_workers))
        self._part_size_kb = int(part_size_kb)
        self._shard_retries = max(0, int(shard_retries))

    def _delegate(self) -> TelethonMediaDownloader:
        client = getattr(self._coordinator, "client", None)
        if client is None:
            raise RuntimeError("source session is not ready")
        return TelethonMediaDownloader(
            client,
            download_workers=self._download_workers,
            part_size_kb=self._part_size_kb,
            shard_retries=self._shard_retries,
        )

    async def download(self, item, target_dir, progress_callback=None):
        return await self._delegate().download(item, target_dir, progress_callback)

    async def download_bounded(self, item, target_dir, *, max_bytes):
        return await self._delegate().download_bounded(item, target_dir, max_bytes=max_bytes)


class UserSourceReader:
    def __init__(
        self,
        client,
        *,
        allowed_chats: Sequence[str] | None = None,
    ) -> None:
        self._client = client
        self._allowed_raw = tuple(entry for entry in (allowed_chats or ()) if str(entry).strip())
        self._allowed_ids: set[int] = set()
        self._chat_labels: dict[int, str] = {}
        self._chat_titles: dict[int, str] = {}
        self._chat_restricted: dict[int, bool] = {}
        self._dialogs_warmed: bool = False
        self._log = logging.getLogger("tgvio.telegram.source")

    def label_for(self, chat_id: int) -> str:
        return self._chat_labels.get(int(chat_id), str(chat_id))

    def title_for(self, chat_id: int) -> str:
        return self._chat_titles.get(int(chat_id)) or self.label_for(chat_id)

    def is_restricted(self, chat_id: int) -> bool:
        return bool(self._chat_restricted.get(int(chat_id), False))

    async def _warm_dialogs_once(self) -> None:
        if self._dialogs_warmed:
            return
        self._dialogs_warmed = True
        get_dialogs = getattr(self._client, "get_dialogs", None)
        if callable(get_dialogs):
            with suppress(Exception):
                await get_dialogs(limit=500)
                return
        iter_dialogs = getattr(self._client, "iter_dialogs", None)
        if callable(iter_dialogs):
            with suppress(Exception):
                async for _dialog in iter_dialogs(limit=500):
                    pass

    async def _resolve_entity(self, ref: str | int):
        try:
            return await self._client.get_entity(ref)
        except Exception:
            await self._warm_dialogs_once()
            return await self._client.get_entity(ref)

    def ordered_chats(self) -> list[int]:
        """Whitelist chats in configuration order (best-effort)."""

        ordered: list[int] = []
        for entry in self._allowed_raw:
            for chat_id, label in self._chat_labels.items():
                if label == entry and chat_id not in ordered:
                    ordered.append(chat_id)
        for chat_id in sorted(self._allowed_ids):
            if chat_id not in ordered:
                ordered.append(chat_id)
        return ordered

    @property
    def allowed_ids(self) -> frozenset[int]:
        return frozenset(self._allowed_ids)

    async def prepare(self) -> int:
        """Resolve the whitelist to durable chat ids; unresolvable entries are skipped."""

        resolved: set[int] = set()
        labels: dict[int, str] = {}
        titles: dict[int, str] = {}
        restricted: dict[int, bool] = {}
        for entry in self._allowed_raw:
            try:
                lookup: str | int = int(entry) if entry.lstrip("-").isdigit() else entry
                entity = await self._resolve_entity(lookup)
                peer_id = int(utils.get_peer_id(entity))
                resolved.add(peer_id)
                labels[peer_id] = str(entry)
                raw_title = getattr(entity, "title", None) or getattr(entity, "first_name", None)
                titles[peer_id] = str(raw_title or entry)[:80]
                restricted[peer_id] = bool(getattr(entity, "noforwards", False))
            except Exception as exc:  # noqa: BLE001 - a bad entry must not abort startup
                self._log.warning(
                    "source whitelist entry could not be resolved: %s", type(exc).__name__
                )
        self._allowed_ids = resolved
        self._chat_labels = labels
        self._chat_titles = titles
        self._chat_restricted = restricted
        return len(resolved)

    # ------------------------------------------------------------------ list
    async def list_recent_media(
        self,
        chat_id: int,
        *,
        limit: int = 10,
        offset: int = 0,
        since: datetime | None = None,
        learned: frozenset[str] | None = None,
        released: frozenset[str] | None = None,
        submitted: frozenset[int] | None = None,
        done: frozenset[str] | None = None,
        videos_only: bool = False,
    ) -> tuple[list[SourceMediaSummary], bool]:
        """Newest-first media groups within ``since``; albums collapse into one entry.

        Scans deeply when ``videos_only=True`` so restricted channels with heavy
        text/sticker/ad traffic still surface videos cleanly, and recovers titles
        posted as adjacent pure-text messages (``id ± 1`` within 15s).
        """

        page_size = max(1, int(limit))
        start = max(0, int(offset))
        scan_limit = _VIDEO_SCAN_WINDOW if videos_only else _LIST_WINDOW
        summaries: list[SourceMediaSummary] = []
        position_by_group: dict[int, int] = {}
        file_ids: list[int | None] = []
        fingerprints: list[str] = []
        file_repeat: Counter[int] = Counter()
        fingerprint_repeat: Counter[str] = Counter()
        caption_files: dict[str, set[int]] = {}
        text_notes: dict[int, tuple[datetime | None, str]] = {}
        try:
            async for message in self._client.iter_messages(
                int(chat_id),
                limit=scan_limit,
            ):
                sent_at = getattr(message, "date", None)
                if since is not None and sent_at is not None and sent_at < since:
                    break
                item = self._to_media(message)
                if item is None:
                    raw_text = str(getattr(message, "message", "") or "").strip()
                    msg_id = getattr(message, "id", None)
                    if raw_text and msg_id is not None and len(raw_text) <= _ADJACENT_CAPTION_MAX_CHARS:
                        text_notes[int(msg_id)] = (sent_at, raw_text.splitlines()[0].strip())
                    continue
                grouped = item.grouped_id
                if grouped is not None and grouped in position_by_group:
                    position = position_by_group[grouped]
                    summaries[position] = self._merge(summaries[position], message, item)
                    continue
                if grouped is not None:
                    position_by_group[grouped] = len(summaries)
                summaries.append(self._summarize(message, item))
                fingerprint = summaries[-1].fingerprint
                fingerprints.append(fingerprint)
                fingerprint_repeat[fingerprint] += 1
                file_id = self._file_id(message)
                file_ids.append(file_id)
                if file_id is not None:
                    file_repeat[file_id] += 1
                caption = normalize_caption(summaries[-1].caption)
                if caption:
                    bucket = caption_files.setdefault(caption, set())
                    if file_id is not None:
                        bucket.add(file_id)
                    elif fingerprint:
                        bucket.add(hash(fingerprint))
        except Exception as exc:  # noqa: BLE001 - user-facing miss
            self._log.warning("source.list.failed type=%s", type(exc).__name__)
            return ([], False)

        # Recover captions posted in immediately adjacent text-only messages (±1 ID, <=15s)
        if text_notes:
            for idx, summary in enumerate(summaries):
                if summary.caption or not summary.has_video:
                    continue
                recovered = self._adjacent_caption(summary.message_id, summary.date, text_notes)
                if recovered:
                    summaries[idx] = replace(summary, caption=recovered)

        scored = [
            self._score_summary(
                summary,
                file_repeats=file_repeat.get(file_ids[index] or -1, 1),
                fingerprint_repeats=fingerprint_repeat.get(fingerprints[index], 1),
                caption_files=len(caption_files.get(normalize_caption(summary.caption), ())) or 1,
                learned=bool(learned) and summary.fingerprint in learned,
                released=bool(released) and summary.fingerprint in released,
                submitted=(
                    (bool(submitted) and int(summary.message_id) in submitted)
                    or (bool(done) and bool(summary.fingerprint) and summary.fingerprint in done)
                ),
            )
            for index, summary in enumerate(summaries)
        ]
        if videos_only:
            scored = [entry for entry in scored if entry.has_video]
        page = scored[start : start + page_size]
        has_more = len(scored) > start + page_size
        return (page, has_more)

    @staticmethod
    def _adjacent_caption(
        message_id: int,
        sent_at: datetime | None,
        text_notes: dict[int, tuple[datetime | None, str]],
    ) -> str:
        for neighbor_id in (message_id - 1, message_id + 1):
            note = text_notes.get(neighbor_id)
            if note is None:
                continue
            note_date, note_text = note
            if sent_at is not None and note_date is not None:
                try:
                    if abs((sent_at - note_date).total_seconds()) > _ADJACENT_CAPTION_MAX_SECONDS:
                        continue
                except TypeError:
                    pass
            return note_text
        return ""

    @staticmethod
    def _file_id(message) -> int | None:
        for attribute in ("photo", "document"):
            media = getattr(message, attribute, None)
            value = getattr(media, "id", None)
            if value:
                return int(value)
        return None

    @staticmethod
    def _score_summary(
        summary: SourceMediaSummary,
        *,
        file_repeats: int,
        fingerprint_repeats: int,
        caption_files: int,
        learned: bool,
        released: bool,
        submitted: bool = False,
    ) -> SourceMediaSummary:
        verdict = ad_verdict(
            AdSignals(
                item_count=summary.item_count,
                kinds=summary.kinds,
                fingerprint=summary.fingerprint,
                fingerprint_repeats=fingerprint_repeats,
                file_repeats=file_repeats,
                caption_files=caption_files,
                learned=learned,
                released=released,
            )
        )
        if (
            verdict.score == summary.ad_score
            and verdict.reasons == summary.ad_reasons
            and bool(submitted) == summary.already_submitted
        ):
            return summary
        return replace(
            summary,
            ad_score=verdict.score,
            ad_reasons=verdict.reasons,
            already_submitted=bool(submitted),
        )

    # --------------------------------------------------------------- capture
    async def group_message_ids(self, chat_id: int, message_id: int) -> list[int]:
        """All message ids of one source album (or just the one message)."""

        try:
            message = await self._client.get_messages(int(chat_id), ids=int(message_id))
        except Exception as exc:  # noqa: BLE001 - a missing group is not fatal
            self._log.warning("source.group.failed type=%s", type(exc).__name__)
            return []
        if message is None:
            return []
        expanded = await self._expand(message)
        return [int(item.id) for item in expanded][:10]

    async def capture_at(self, chat_id: int, message_id: int | None) -> list[IncomingMedia]:
        if message_id is None:
            return []
        try:
            message = await self._client.get_messages(int(chat_id), ids=int(message_id))
        except Exception as exc:  # noqa: BLE001 - user-facing miss
            self._log.warning("source.capture.failed type=%s", type(exc).__name__)
            return []
        if message is None:
            return []
        return self._to_media_list(await self._expand(message))

    async def capture_many(
        self,
        chat_id: int,
        message_ids: Sequence[int],
    ) -> list[IncomingMedia]:
        """Capture several picked groups in order, de-duplicating their items.

        Used when the owner merges rows into one album: each row still expands to
        its whole source album, and the union keeps the owner's order.
        """

        merged: list[IncomingMedia] = []
        seen: set[tuple[int, int]] = set()
        for message_id in message_ids:
            for item in await self.capture_at(chat_id, int(message_id)):
                key = (int(item.source_chat_id or 0), int(item.source_message_id or 0))
                if key in seen:
                    continue
                seen.add(key)
                merged.append(item)
        return merged

    async def fetch_thumbnail(
        self,
        chat_id: int,
        message_id: int,
        target_dir: Path,
    ) -> ThumbnailCandidate | None:
        """Resolve a cheap visual preview for one message.

        Order: the embedded server thumbnail (10-50 KB) first; for photos without
        one, the original image (bounded); for videos without one, the first few
        megabytes plus a frame extraction request. Never returns unbounded work.
        """

        try:
            message = await self._client.get_messages(int(chat_id), ids=int(message_id))
        except Exception as exc:  # noqa: BLE001 - a missing preview is not fatal
            self._log.warning("source.thumb.fetch_failed type=%s", type(exc).__name__)
            return None
        if message is None:
            return None
        target = Path(target_dir)
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        if self._message_has_thumbnail(message):
            candidate = await self._download_thumb(message, target, int(message_id))
            if candidate is not None:
                return candidate
        return await self._download_fallback(message, target, int(message_id))

    async def _download_thumb(
        self,
        message,
        target: Path,
        message_id: int,
    ) -> ThumbnailCandidate | None:
        path = target / f"thumb-{message_id}.jpg"
        try:
            downloaded = await self._client.download_media(
                message,
                file=str(path),
                thumb=-1,
            )
        except Exception as exc:  # noqa: BLE001 - previews degrade to no image
            self._log.info("source.thumb.download_failed type=%s", type(exc).__name__)
            return None
        result = Path(downloaded) if downloaded else path
        if not self._usable(result, _THUMBNAIL_MAX_BYTES):
            return None
        return ThumbnailCandidate(path=result)

    async def _download_fallback(
        self,
        message,
        target: Path,
        message_id: int,
    ) -> ThumbnailCandidate | None:
        if getattr(message, "photo", None) is not None:
            remote_size = int(getattr(getattr(message, "file", None), "size", 0) or 0)
            if remote_size > _PHOTO_FALLBACK_MAX_BYTES:
                return None
            path = target / f"photo-{message_id}.jpg"
            if await self._stream_limited(message, path, _PHOTO_FALLBACK_MAX_BYTES, 20.0):
                if remote_size and path.stat().st_size != remote_size:
                    # A truncated image cannot be decoded; do not pretend it is one.
                    path.unlink(missing_ok=True)
                    return None
                self._log.info("source.thumb.fallback kind=photo message_id=%s", message_id)
                return ThumbnailCandidate(path=path)
            return None
        if self._is_video(message):
            path = target / f"clip-{message_id}.mp4"
            if await self._stream_limited(
                message, path, _VIDEO_PARTIAL_MAX_BYTES, _VIDEO_PARTIAL_TIMEOUT
            ):
                self._log.info("source.thumb.fallback kind=video message_id=%s", message_id)
                return ThumbnailCandidate(path=path, needs_frame=True)
        return None

    async def _stream_limited(
        self,
        message,
        path: Path,
        limit: int,
        timeout: float,
    ) -> bool:
        """Write at most ``limit`` bytes of the media within ``timeout`` seconds."""

        media = getattr(message, "media", None)
        if media is None:
            return False

        async def _run() -> bool:
            written = 0
            iterator = self._client.iter_download(media, request_size=256 * 1024)
            try:
                with path.open("xb") as handle:
                    async for chunk in iterator:
                        payload = bytes(chunk)
                        if not payload:
                            continue
                        remaining = limit - written
                        if remaining <= 0:
                            break
                        handle.write(payload[:remaining])
                        written += min(len(payload), remaining)
                        if written >= limit:
                            break
            finally:
                close = getattr(iterator, "close", None) or getattr(iterator, "aclose", None)
                if close is not None:
                    with suppress(Exception):
                        await close()
            return written > 0

        try:
            ok = await asyncio.wait_for(_run(), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            ok = path.is_file() and path.stat().st_size > 0
        except Exception as exc:  # noqa: BLE001 - previews are best effort
            self._log.info("source.thumb.stream_failed type=%s", type(exc).__name__)
            ok = False
        if not ok:
            path.unlink(missing_ok=True)
            return False
        return True

    @staticmethod
    def _is_video(message) -> bool:
        return is_video_message(message)

    @staticmethod
    def _usable(path: Path, limit: int) -> bool:
        try:
            if (
                not path.is_file()
                or path.is_symlink()
                or path.stat().st_size <= 0
                or path.stat().st_size > limit
            ):
                path.unlink(missing_ok=True)
                return False
        except OSError:
            return False
        return True

    @staticmethod
    def _message_has_thumbnail(message) -> bool:
        photo = getattr(message, "photo", None)
        if photo is not None:
            return bool(getattr(photo, "sizes", None))
        document = getattr(message, "document", None)
        if document is not None:
            return bool(getattr(document, "thumbs", None))
        return False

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

    def _filter_thread_author_media(
        self,
        replies: list,
        *,
        author_id: int | None = None,
    ) -> list[IncomingMedia]:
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
            items = self._to_media_list(kept)
            if items:
                return items
        admin_msgs = [
            m
            for m in replies
            if (getattr(m, "sender_id", None) is not None and int(m.sender_id) < 0)
            or bool(getattr(m, "post", False))
        ]
        admin_items = self._to_media_list(admin_msgs)
        if admin_items:
            return admin_items
        all_items = self._to_media_list(replies)
        return [i for i in all_items if i.kind == MediaKind.VIDEO] or all_items

    async def resolve_link_bundle(self, url: str) -> ResolvedLinkResult:
        links = extract_telegram_links(url)
        if not links:
            single: TelegramLink | None = parse_telegram_link(url)
            if single is None:
                return ResolvedLinkResult(media=[])
            links = [single]
        collected: list[IncomingMedia] = []
        seen: set[tuple[int, int]] = set()
        thread_candidates: list[IncomingMedia] = []
        entity_cache: dict[str | int, object] = {}
        thread_cache: dict[tuple[str | int, int], tuple[list, str]] = {}
        single_thread_post = len({(link.chat, int(link.message_id)) for link in links}) == 1
        for link in links:
            try:
                entity = entity_cache.get(link.chat)
                if entity is None:
                    entity = await self._resolve_entity(link.chat)
                    entity_cache[link.chat] = entity
            except Exception as exc:  # noqa: BLE001 - unreadable link is a user-facing miss
                self._log.warning("source link could not be resolved: %s", type(exc).__name__)
                continue

            if link.comment_id is not None:
                tkey = (link.chat, int(link.message_id))
                if tkey not in thread_cache:
                    thread_cache[tkey] = await self._fetch_comment_thread(entity, link.message_id)
                replies, post_caption = thread_cache[tkey]
                target_msg = next(
                    (m for m in replies if int(getattr(m, "id", 0) or 0) == int(link.comment_id)),
                    None,
                )
                if target_msg is not None:
                    grouped = getattr(target_msg, "grouped_id", None)
                    if grouped:
                        expanded = [m for m in replies if getattr(m, "grouped_id", None) == grouped]
                        expanded.sort(key=lambda item: int(item.id))
                    else:
                        expanded = [target_msg]
                else:
                    target_msg = await self._fallback_single_comment(entity, link.message_id, link.comment_id)
                    if target_msg is None:
                        continue
                    expanded = await self._expand(target_msg)
                items = self._attach_discussion_context(
                    self._to_media_list(expanded),
                    link.chat,
                    link.message_id,
                    post_caption,
                )
                for item in items:
                    key = (int(item.source_chat_id or 0), int(item.source_message_id or 0))
                    if key in seen:
                        continue
                    seen.add(key)
                    collected.append(item)
                if single_thread_post and replies and not thread_candidates:
                    thread_candidates = self._attach_discussion_context(
                        self._filter_thread_author_media(
                            replies,
                            author_id=getattr(target_msg, "sender_id", None) if target_msg is not None else None,
                        ),
                        link.chat,
                        link.message_id,
                        post_caption,
                    )
                continue

            try:
                message = await self._client.get_messages(entity, ids=link.message_id)
            except Exception as exc:  # noqa: BLE001 - unreadable link is a user-facing miss
                self._log.warning("source link could not be resolved: %s", type(exc).__name__)
                continue
            post_items = self._to_media_list(await self._expand(message)) if message is not None else []
            if len(links) == 1 and message is not None:
                replies_meta = getattr(message, "replies", None)
                has_comments = bool(
                    replies_meta
                    and getattr(replies_meta, "comments", False)
                    and int(getattr(replies_meta, "replies", 0) or 0) > 0
                )
                if has_comments or (not post_items and bool(getattr(message, "post", False))):
                    replies, post_caption = await self._fetch_comment_thread(entity, link.message_id)
                    if not post_caption:
                        post_caption = str(getattr(message, "message", "") or "").strip()
                    t_items = self._attach_discussion_context(
                        self._filter_thread_author_media(replies),
                        link.chat,
                        link.message_id,
                        post_caption,
                    )
                    if not post_items and t_items:
                        post_items = t_items
                    elif post_items and t_items:
                        thread_candidates = t_items
            for item in post_items:
                key = (int(item.source_chat_id or 0), int(item.source_message_id or 0))
                if key in seen:
                    continue
                seen.add(key)
                collected.append(item)

        deduped_thread: list[IncomingMedia] = []
        t_seen: set[tuple[int, int]] = set()
        for item in thread_candidates:
            key = (int(item.source_chat_id or 0), int(item.source_message_id or 0))
            if key in t_seen:
                continue
            t_seen.add(key)
            deduped_thread.append(item)
        collected_keys = {(int(i.source_chat_id or 0), int(i.source_message_id or 0)) for i in collected}
        thread_keys = {(int(i.source_chat_id or 0), int(i.source_message_id or 0)) for i in deduped_thread}
        final_thread = deduped_thread if (deduped_thread and thread_keys != collected_keys) else []
        return ResolvedLinkResult(media=collected, thread_media=final_thread)

    async def resolve_link(self, url: str) -> list[IncomingMedia]:
        return (await self.resolve_link_bundle(url)).media

    async def _expand(self, message):
        grouped = getattr(message, "grouped_id", None)
        if not grouped:
            return [message]
        try:
            nearby = [
                item
                async for item in self._client.iter_messages(
                    message.chat_id,
                    min_id=max(0, int(message.id) - _ALBUM_SPAN),
                    max_id=int(message.id) + _ALBUM_SPAN,
                )
            ]
        except Exception:  # noqa: BLE001 - fall back to the single message
            return [message]
        album = [item for item in nearby if getattr(item, "grouped_id", None) == grouped]
        album.sort(key=lambda item: int(item.id))
        return album or [message]

    # ---------------------------------------------------------------- helpers
    @classmethod
    def _summarize(cls, message, item: IncomingMedia) -> SourceMediaSummary:
        width, height = cls._message_dimensions(message)
        caption = str(item.caption or "")
        return SourceMediaSummary(
            message_id=int(item.source_message_id or message.id),
            kinds=(item.kind,),
            item_count=1,
            size_bytes=int(item.size_bytes or 0),
            duration_seconds=cls._message_duration(message),
            date=getattr(message, "date", None),
            grouped_id=item.grouped_id,
            video_count=1 if item.kind == MediaKind.VIDEO else 0,
            photo_count=1 if item.kind == MediaKind.PHOTO else 0,
            caption=caption,
            width=width,
            height=height,
            fingerprint=content_fingerprint(
                kinds=(item.kind,),
                size_bytes=int(item.size_bytes or 0),
                width=width,
                height=height,
                caption=caption,
            ),
        )

    @classmethod
    def _merge(cls, summary: SourceMediaSummary, message, item: IncomingMedia) -> SourceMediaSummary:
        kinds = tuple(dict.fromkeys((*summary.kinds, item.kind)))
        added_duration = cls._message_duration(message)
        if summary.duration_seconds and added_duration:
            duration: float | None = summary.duration_seconds + added_duration
        else:
            duration = summary.duration_seconds or added_duration
        w, h = cls._message_dimensions(message)
        width = summary.width or w
        height = summary.height or h
        if w and h and summary.width and summary.height and (w * h > summary.width * summary.height):
            width, height = w, h
        return SourceMediaSummary(
            message_id=summary.message_id,
            kinds=kinds,
            item_count=summary.item_count + 1,
            size_bytes=summary.size_bytes + int(item.size_bytes or 0),
            duration_seconds=duration,
            date=summary.date or getattr(message, "date", None),
            grouped_id=summary.grouped_id,
            video_count=summary.video_count + (1 if item.kind == MediaKind.VIDEO else 0),
            photo_count=summary.photo_count + (1 if item.kind == MediaKind.PHOTO else 0),
            caption=summary.caption or str(item.caption or ""),
            width=width,
            height=height,
            fingerprint=summary.fingerprint,
        )

    @staticmethod
    def _message_dimensions(message) -> tuple[int | None, int | None]:
        return extract_dimensions(message)

    @staticmethod
    def _message_duration(message) -> float | None:
        return extract_duration(message)

    def _to_media_list(self, messages) -> list[IncomingMedia]:
        media: list[IncomingMedia] = []
        for message in messages:
            item = self._to_media(message)
            if item is not None:
                media.append(item)
        return media

    @staticmethod
    def _to_media(message) -> IncomingMedia | None:
        kind = classify_message_media(message)
        if kind is None:
            return None
        file_info = getattr(message, "file", None)
        chat_id = getattr(message, "chat_id", None)
        message_id = getattr(message, "id", None)
        if chat_id is None or message_id is None:
            return None
        return IncomingMedia(
            kind=kind,
            source=f"telegram:{int(chat_id)}:{int(message_id)}",
            caption=str(getattr(message, "message", "") or ""),
            size_bytes=int(getattr(file_info, "size", 0) or 0),
            name=extract_filename(message),
            spoiler=bool(getattr(getattr(message, "media", None), "spoiler", False)),
            grouped_id=getattr(message, "grouped_id", None),
            source_chat_id=int(chat_id),
            source_message_id=int(message_id),
            metadata={"source_type": "user_source", "user_source": True},
        )
