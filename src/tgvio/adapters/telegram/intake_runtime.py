"""Telegram intake for the collector bot.

The bot has no menus: everything is driven from the web console. What remains
here is the input side (media, albums, Telegram links and web URLs the owner
forwards to the bot), the picks the console submits through the personal
session, and the durable scheduling of every Job (prepare, then the ordered
publish dispatcher). Each forwarded batch gets one short reply that points to
the console; failures reach the owner through the notification runtime.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
from typing import Iterable

from telethon import TelegramClient, events
from telethon.tl import functions, types

from tgvio.adapters.telegram.bot_ui import (
    BTN_BEGIN,
    BTN_END,
    BTN_FIND,
    BTN_HOME,
    BTN_JOBS,
    BTN_PICK,
)
from tgvio.adapters.telegram.intake_manual import IntakeManualMixin, _ManualCollection
from tgvio.adapters.telegram.intake_media import IntakeMediaMixin
from tgvio.application.intake import IncomingMedia, IntakeAcceptResult, IntakeService
from tgvio.application.job_control import JobCancelRequested, JobHoldRequested
from tgvio.application.job_runner import JobRunner
from tgvio.application.publish_styles import resolve_style
from tgvio.application.scheduler import OrderedPublishDispatcher, PhaseClaimGuard, PhaseClaimLostError
from tgvio.config import Settings
from tgvio.domain.direct_media import is_direct_media_text
from tgvio.domain.douyin import is_douyin_text
from tgvio.domain.intake import SpoilerMode
from tgvio.domain.job import Job
from tgvio.domain.ppee_links import has_ppee_cloud_links
from tgvio.domain.telegram_links import extract_telegram_channel, is_telegram_link
from tgvio.observability import log_event


@dataclass(slots=True)
class _PendingBatch:
    chat_id: int
    sender_id: int
    media: list[IncomingMedia] = field(default_factory=list)
    first_seen: float = 0.0
    flush_task: asyncio.Task | None = None


class TelethonIntakeRuntime(IntakeMediaMixin, IntakeManualMixin):
    def __init__(
        self,
        client: TelegramClient,
        settings: Settings,
        intake: IntakeService,
        processor: JobRunner,
        *,
        console_url: str = "",
    ) -> None:
        self._client = client
        self._settings = settings
        self._intake = intake
        self._processor = processor
        self._console_url = console_url.strip()
        self._source_reader = None
        self._source_owner_id: int | None = None
        self._ui = None
        self._live_tracker = None
        self._log = logging.getLogger("tgvio.telegram.intake")
        self._tasks: set[asyncio.Task] = set()
        self._pending_batches: dict[tuple[int, int], _PendingBatch] = {}
        self._flush_tasks: set[asyncio.Task] = set()
        self._manual_collections: dict[tuple[int, int], _ManualCollection] = {}
        self._manual_ack_tasks: set[asyncio.Task] = set()
        self._unbegun_notice_at: dict[tuple[int, int], float] = {}
        self._quick_media_batches: dict[str, tuple[float, int, int, list[IncomingMedia]]] = {}
        self._quick_thread_batches: dict[str, list[IncomingMedia]] = {}
        self._semaphore = asyncio.Semaphore(settings.worker_concurrency)
        self._repository = getattr(processor, "repository", None)
        self._dispatcher = (
            OrderedPublishDispatcher(self._repository, processor)
            if self._repository is not None and hasattr(processor, "prepare")
            else None
        )

    # -------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        await self._restore_manual_collections()
        if self._dispatcher is not None:
            await self._dispatcher.start()

    def register(self) -> None:
        self._client.add_event_handler(self._on_album, events.Album())
        self._client.add_event_handler(
            self._on_message,
            events.NewMessage(incoming=True, func=lambda event: event.message.grouped_id is None),
        )

    async def configure_menu(self) -> None:
        """Register minimal Bot commands for manual collection, picking, and control."""

        try:
            await self._client(functions.bots.SetBotCommandsRequest(
                scope=types.BotCommandScopeDefault(), lang_code="",
                commands=[
                    types.BotCommand(command="start", description="打开 115 助手控制台与底栏"),
                    types.BotCommand(command="115", description="PPEEopenlist 115 分享 / 磁力 / 状态"),
                    types.BotCommand(command="find", description="找资源（片名 / 番号搜 115 + BT 磁力）"),
                    types.BotCommand(command="pick", description="挑选禁转频道短视频 → 归档 Yello/短视频"),
                    types.BotCommand(command="begin", description="手动多条合并收集（完后点结束）"),
                    types.BotCommand(command="jobs", description="查看下载上传队列与一键重试"),
                ],
            ))
            await self._client(functions.bots.SetBotMenuButtonRequest(
                user_id=types.InputUserEmpty(), button=types.BotMenuButtonCommands(),
            ))
        except Exception as exc:  # noqa: BLE001 - the menu is cosmetic
            log_event(self._log, logging.WARNING, "telegram.menu.failed", exception_type=type(exc).__name__)

    def attach_ui(self, ui) -> None:
        self._ui = ui
        if hasattr(ui, "bind_quick_media_handler"):
            ui.bind_quick_media_handler(self.handle_quick_media_action)
        if hasattr(ui, "bind_link_submit_handler"):
            ui.bind_link_submit_handler(self.submit_inspected_media)
        tracker = getattr(ui, "live_tracker", None)
        if tracker is not None:
            self._live_tracker = tracker

    def attach_live_tracker(self, tracker) -> None:
        self._live_tracker = tracker

    async def stop(self) -> None:
        for collection in self._manual_collections.values():
            if collection.ack_task is not None:
                collection.ack_task.cancel()
        if self._manual_ack_tasks:
            await asyncio.gather(*tuple(self._manual_ack_tasks), return_exceptions=True)
        await self._flush_all_pending()
        pending = tuple(self._tasks)
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=30)
            except TimeoutError:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        if self._dispatcher is not None:
            await self._dispatcher.stop()

    # ---------------------------------------------------------- personal source
    def set_source(self, client, reader, owner_id: int) -> None:
        del client
        self._source_reader = reader
        self._source_owner_id = int(owner_id)
        log_event(self._log, logging.INFO, "source.reader.ready", "Source reader attached",
                  resolved_chats=len(getattr(reader, "allowed_ids", ()) or ()))

    def clear_source(self) -> None:
        self._source_reader = None

    async def accept_source_media(
        self,
        owner_id: int,
        media,
        label: str = "",
        merge: bool = False,
        options: dict | None = None,
    ) -> tuple[int, int]:
        """Picks and links submitted from the web console; nothing is sent to the chat."""

        policy: dict = {}
        if str(label).strip():
            policy["source_label"] = str(label).strip()
        if merge:
            policy["merge_album"] = True
        options = options or {}
        if options.get("archive_only"):
            policy["archive_only"] = True
        return await self._accept_and_schedule(
            None, int(owner_id), media, policy_extra=policy, spoiler_mode=options.get("spoiler_mode"),
        )

    async def notify_source_owner(self, text: str) -> None:
        owner_id = self._source_owner_id or (self._settings.allowed_users[0] if self._settings.allowed_users else None)
        if owner_id is not None:
            await self._safe_send(int(owner_id), text)

    # ------------------------------------------------------------------ input
    async def _on_message(self, event) -> None:
        if not self._authorized(event.sender_id):
            return
        chat_id = int(event.chat_id)
        sender_id = int(event.sender_id)
        raw_text = (event.raw_text or "").strip()
        cloud_text = self._extract_cloud_text(event.message, raw_text)
        if raw_text in {BTN_BEGIN, BTN_END, BTN_FIND, BTN_PICK, BTN_JOBS, BTN_HOME}:
            if raw_text == BTN_BEGIN:
                await self._begin_collection(chat_id, sender_id)
            elif raw_text == BTN_END:
                await self._end_collection(chat_id, sender_id, archive_only=False)
            elif raw_text == BTN_FIND and self._ui is not None:
                await self._ui.send_openlist_hub(chat_id)
            elif raw_text == BTN_PICK and self._ui is not None:
                await self._ui.send_picker(chat_id, sender_id)
            elif raw_text == BTN_JOBS and self._ui is not None:
                await self._ui.send_jobs(chat_id, "running")
            elif raw_text == BTN_HOME and self._ui is not None:
                await self._ui.send_home(chat_id, sender_id, with_keyboard=False)
            raise events.StopPropagation

        if raw_text.startswith("/"):
            parts = raw_text.split()
            cmd = parts[0].split("@", 1)[0].lower()
            arg = parts[1].lower() if len(parts) > 1 else ""
            if cmd == "/start":
                if self._ui is not None:
                    await self._ui.send_home(chat_id, sender_id, with_keyboard=True)
                else:
                    await self._safe_send(
                        chat_id,
                        self._console_text(
                            "手动收集模式：/begin 开始收集 → 转发视频/图片/链接 → /end 合并发布（/end archive 或 /end_archive 仅存网盘，/undo 撤回上一条，/cancel 取消，/status 查看状态）。"
                        ),
                    )
            elif cmd == "/pick":
                if self._ui is not None:
                    arg_rest = raw_text[len(parts[0]) :].strip()
                    if arg_rest and hasattr(self._ui, "open_channel_browser"):
                        await self._ui.open_channel_browser(chat_id, sender_id, arg_rest)
                    else:
                        await self._ui.send_picker(chat_id, sender_id)
                else:
                    await self._safe_send(chat_id, "频道挑选功能尚未就绪。")
            elif cmd == "/115":
                if self._ui is None:
                    await self._safe_send(chat_id, "PPEEopenlist 115 助手尚未就绪。")
                elif has_ppee_cloud_links(cloud_text):
                    await self._ui.handle_cloud_links(chat_id, cloud_text)
                else:
                    await self._ui.send_openlist_hub(chat_id)
            elif cmd == "/find":
                if self._ui is None:
                    await self._safe_send(chat_id, "PPEEopenlist 站内找资源尚未就绪。")
                else:
                    query = raw_text[len(parts[0]) :].strip()
                    await self._ui.search_openlist(chat_id, query)
            elif cmd == "/jav":
                if self._ui is None or not hasattr(self._ui, "search_adult_openlist"):
                    await self._safe_send(chat_id, "私密磁力检索尚未就绪。")
                else:
                    query = raw_text[len(parts[0]) :].strip()
                    await self._ui.search_adult_openlist(chat_id, query)
            elif cmd == "/doctor":
                if self._ui is None or not hasattr(self._ui, "open_doctor_openlist"):
                    await self._safe_send(chat_id, "片库体检尚未就绪。")
                else:
                    await self._ui.open_doctor_openlist(chat_id)
            elif cmd in {"/douyin", "/dl"}:
                if self._ui is None:
                    await self._safe_send(chat_id, "视频无水印解析功能尚未就绪。")
                elif is_direct_media_text(raw_text) or is_douyin_text(raw_text):
                    await self._ui.analyze_douyin(chat_id, raw_text)
                else:
                    await self._ui.send_douyin_guide(chat_id)
            elif cmd == "/jobs":
                if self._ui is not None:
                    await self._ui.send_jobs(chat_id, "running")
                else:
                    await self._status_report(chat_id, sender_id)
            elif cmd == "/begin":
                await self._begin_collection(chat_id, sender_id)
            elif cmd == "/end":
                archive_only = arg in {"archive", "only", "webdav", "网盘"}
                await self._end_collection(chat_id, sender_id, archive_only=archive_only)
            elif cmd == "/end_archive":
                await self._end_collection(chat_id, sender_id, archive_only=True)
            elif cmd == "/undo":
                await self._undo_collection(chat_id, sender_id)
            elif cmd == "/cancel":
                await self._cancel_collection(chat_id, sender_id)
            elif cmd == "/status":
                await self._status_report(chat_id, sender_id)
            raise events.StopPropagation

        if raw_text and self._ui is not None and getattr(event.message, "media", None) is None:
            reply = await self._ui.handle_pending_text(raw_text, chat_id=chat_id)
            if reply is not None:
                if reply:
                    await self._safe_send(chat_id, reply)
                raise events.StopPropagation

        key = (chat_id, sender_id)
        collection = self._manual_collections.get(key)
        # Forwarded Telegram 115/magnet posts often include a cover photo; parse cloud links directly outside /begin
        if collection is None and self._ui is not None and cloud_text and has_ppee_cloud_links(cloud_text):
            if await self._ui.handle_cloud_links(chat_id, cloud_text):
                return
        incoming = self._from_message(event.message, chat_id)
        if incoming is not None:
            if collection is None:
                await self._offer_unbegun_media(chat_id, sender_id, [incoming])
                return
            await self._collect_manual(collection, [incoming])
            return
        if self._source_reader is not None and raw_text and is_telegram_link(raw_text):
            if collection is None and self._ui is not None and hasattr(self._ui, "open_link_inspector"):
                probing_msg = await self._safe_send(chat_id, "🔍 正在解析链接与评论区全部视频…")
                if await self._ui.open_link_inspector(chat_id, sender_id, raw_text, existing_message=probing_msg):
                    return
            await self._handle_telegram_link_input(chat_id, sender_id, raw_text, collection)
            return
        if collection is None and self._ui is not None and raw_text and hasattr(self._ui, "open_channel_browser"):
            ch_ref = extract_telegram_channel(raw_text)
            if ch_ref:
                await self._ui.open_channel_browser(chat_id, sender_id, ch_ref)
                return
        if self._ui is not None and cloud_text and has_ppee_cloud_links(cloud_text):
            if await self._ui.handle_cloud_links(chat_id, cloud_text):
                return
        if self._ui is not None and raw_text and (
            is_douyin_text(raw_text) or (collection is None and is_direct_media_text(raw_text))
        ):
            await self._ui.analyze_douyin(chat_id, raw_text)
            return
        if self._settings.url_enabled:
            try:
                incoming = self._from_url_message(event.message, chat_id)
            except ValueError:
                await self._safe_send(chat_id, "🛡️ 这个链接不符合安全策略，已拒绝。")
                return
            if incoming is not None:
                if collection is None:
                    await self._notify_unbegun(chat_id, sender_id)
                    return
                await self._collect_manual(collection, [incoming])
                return
        if raw_text:
            if collection is not None:
                collection.captions.append(raw_text)
                await self._persist_manual_collection(key)
                self._schedule_collection_ack(key, collection)
                return
            if self._ui is not None and hasattr(self._ui, "handle_smart_text"):
                if await self._ui.handle_smart_text(chat_id, raw_text):
                    return
            await self._safe_send(
                chat_id,
                self._console_text("请先发送 /begin 开始手动收集，再转发视频、图片或链接，完成后发送 /end 提交。"),
            )

    async def submit_inspected_media(self, chat_id: int, sender_id: int, media: list[IncomingMedia], mode: str) -> str:
        if mode == "col":
            key = (int(chat_id), int(sender_id))
            col = self._manual_collections.get(key)
            if col is None:
                await self._begin_collection(key[0], key[1])
                col = self._manual_collections.get(key)
            if col is None:
                return "⚠️ 启动 `/begin` 收集失败。"
            await self._collect_manual(col, media)
            return f"📥 已将 **{len(media)}** 个媒体加入 `/begin` 草稿。"
        policy_extra = {"archive_only": True} if mode == "arc" else None
        max_items = max(1, int(getattr(self._settings, "batch_max_items", 100)))
        for start in range(0, len(media), max_items):
            await self._accept_and_schedule(chat_id, sender_id, media[start : start + max_items], policy_extra=policy_extra)
        label = "☁️ 仅存短视频网盘" if mode == "arc" else "📤 发频道 + 存短视频网盘"
        return f"✅ 已提交 **{len(media)}** 个媒体（{label}）。"

    async def _handle_telegram_link_input(self, chat_id: int, sender_id: int, raw_text: str, collection) -> None:
        probing_msg = await self._safe_send(chat_id, "🔍 正在读取频道与评论区媒体…") if collection is None else None
        reader = self._source_reader
        if hasattr(reader, "resolve_link_bundle"):
            bundle = await reader.resolve_link_bundle(raw_text)
            media = list(getattr(bundle, "media", ()) or ())
            thread_media = list(getattr(bundle, "thread_media", ()) or ())
        else:
            media = list(await reader.resolve_link(raw_text))
            thread_media = []
        if not media:
            err_text = "⚠️ 读不到这个 Telegram 链接：请确认个人号可访问该频道、链接指向含媒体的帖子或评论区，或使用「🔒 禁转挑选」。"
            if probing_msg is not None and hasattr(self._client, "edit_message"):
                try:
                    await self._client.edit_message(chat_id, getattr(probing_msg, "id", probing_msg), err_text, link_preview=False)
                    return
                except Exception:  # noqa: BLE001
                    pass
            await self._safe_send(chat_id, err_text)
            return
        if collection is not None:
            await self._collect_manual(collection, media)
            extra = (
                [i for i in thread_media if (i.source_chat_id, i.source_message_id, i.source) not in collection.seen_keys]
                if (thread_media and self._ui is not None)
                else []
            )
            if extra:
                from telethon import Button
                import secrets, time
                token = secrets.token_hex(4)
                self._quick_media_batches[token] = (time.monotonic(), int(chat_id), int(sender_id), list(extra))
                self._quick_thread_batches[token] = list(extra)
                await self._safe_send(
                    chat_id,
                    f"💬 同帖评论区还有 **{len(extra)}** 个同源媒体，是否一并加入 `/begin` 草稿？",
                    buttons=[[Button.inline(f"📦 一并加入 ({len(extra)})", f"ui:qm:tcol:{token}".encode()), Button.inline("✕ 不用", f"ui:qm:ign:{token}".encode())]],
                )
            return
        if self._ui is not None and hasattr(self._ui, "offer_quick_media"):
            await self._offer_unbegun_media(chat_id, sender_id, media, thread_media=thread_media or None, existing_message=probing_msg)
            return
        await self._accept_and_schedule(chat_id, sender_id, thread_media or media, status_message=probing_msg)

    async def _on_album(self, event) -> None:
        if not event.messages or not self._authorized(event.messages[0].sender_id):
            return
        chat_id = int(event.chat_id)
        sender_id = int(event.messages[0].sender_id)
        media = [
            incoming
            for incoming in (self._from_message(message, chat_id) for message in event.messages)
            if incoming is not None
        ]
        if not media:
            return
        collection = self._manual_collections.get((chat_id, sender_id))
        if collection is None:
            if self._ui is not None:
                album_cloud = "\n".join(
                    part
                    for part in (
                        self._extract_cloud_text(m, (getattr(m, "raw_text", None) or getattr(m, "message", None) or "").strip())
                        for m in event.messages
                    )
                    if part
                )
                if album_cloud and has_ppee_cloud_links(album_cloud):
                    if await self._ui.handle_cloud_links(chat_id, album_cloud):
                        return
            await self._offer_unbegun_media(chat_id, sender_id, media)
            return
        await self._collect_manual(collection, media)

    @staticmethod
    def _extract_cloud_text(message, raw_text: str) -> str:
        """Merge visible message text with hidden Telegram hyperlink entities & URL buttons."""

        parts: list[str] = []
        if raw_text:
            parts.append(raw_text)
        extra_urls: list[str] = []
        for entity in getattr(message, "entities", None) or ():
            url = getattr(entity, "url", None)
            if isinstance(url, str) and url.strip():
                extra_urls.append(url.strip())
        markup = getattr(message, "reply_markup", None)
        for row in getattr(markup, "rows", None) or ():
            for btn in getattr(row, "buttons", None) or ():
                url = getattr(btn, "url", None)
                if isinstance(url, str) and url.strip():
                    extra_urls.append(url.strip())
        if extra_urls:
            parts.extend(dict.fromkeys(extra_urls))
        return "\n".join(parts)

    def _console_text(self, lead: str) -> str:
        return lead

    # --------------------------------------------------------------- batching
    async def _queue_batch(self, chat_id: int, sender_id: int, media: Iterable[IncomingMedia]) -> None:
        incoming = list(media)
        if not incoming:
            return
        window_ms = int(getattr(self._settings, "batch_window_ms", 0))
        if window_ms <= 0:
            await self._accept_and_schedule(chat_id, sender_id, incoming)
            return
        key = (int(chat_id), int(sender_id))
        loop = asyncio.get_running_loop()
        pending = self._pending_batches.get(key)
        if pending is None:
            pending = _PendingBatch(chat_id=int(chat_id), sender_id=int(sender_id), first_seen=loop.time())
            self._pending_batches[key] = pending
        pending.media.extend(incoming)
        pending.media.sort(key=lambda item: (
            item.source_message_id if item.source_message_id is not None else 2**63,
            item.grouped_id if item.grouped_id is not None else 2**63,
        ))
        max_items = max(1, int(getattr(self._settings, "batch_max_items", 100)))
        while len(pending.media) >= max_items:
            chunk = pending.media[:max_items]
            del pending.media[:max_items]
            await self._accept_and_schedule(pending.chat_id, pending.sender_id, chunk)
            pending.first_seen = loop.time()
        if not pending.media:
            if pending.flush_task is not None:
                pending.flush_task.cancel()
            self._pending_batches.pop(key, None)
            return
        self._schedule_batch_flush(key, pending)

    def _schedule_batch_flush(self, key: tuple[int, int], pending: _PendingBatch) -> None:
        if pending.flush_task is not None:
            pending.flush_task.cancel()
        loop = asyncio.get_running_loop()
        window = int(getattr(self._settings, "batch_window_ms", 1500))
        max_wait_ms = max(window, int(getattr(self._settings, "batch_max_wait_ms", 5000)))
        elapsed = max(0.0, loop.time() - pending.first_seen)
        delay = min(window / 1000.0, max(0.0, max_wait_ms / 1000.0 - elapsed))
        task = asyncio.create_task(self._flush_after(key, delay), name=f"tgvio-intake-batch-{key[0]}-{key[1]}")
        pending.flush_task = task
        self._flush_tasks.add(task)
        task.add_done_callback(self._flush_tasks.discard)

    async def _flush_after(self, key: tuple[int, int], delay: float) -> None:
        if delay > 0:
            await asyncio.sleep(delay)
        await self._flush_batch(key)

    async def _flush_batch(self, key: tuple[int, int]) -> None:
        pending = self._pending_batches.pop(key, None)
        if pending is None or not pending.media:
            return
        current = asyncio.current_task()
        if pending.flush_task is not None and pending.flush_task is not current:
            pending.flush_task.cancel()
        await self._accept_and_schedule(pending.chat_id, pending.sender_id, pending.media)

    async def _flush_all_pending(self) -> None:
        keys = tuple(self._pending_batches)
        for pending in self._pending_batches.values():
            if pending.flush_task is not None:
                pending.flush_task.cancel()
        if self._flush_tasks:
            await asyncio.gather(*tuple(self._flush_tasks), return_exceptions=True)
        for key in keys:
            await self._flush_batch(key)

    # --------------------------------------------------------------- accepting
    async def _accept_and_schedule(
        self,
        chat_id: int | None,
        owner_id: int,
        media: Iterable[IncomingMedia],
        *,
        policy_extra: dict | None = None,
        spoiler_mode: SpoilerMode | None = None,
        status_message=None,
    ) -> tuple[int, int]:
        """Accept one batch and schedule it; returns ``(accepted_items, skipped_items)``.

        ``chat_id`` is the chat to acknowledge in, or None for console submissions.
        """

        batch = list(media)
        preference = await self._intake.get_user_preference(int(owner_id))
        policy: dict = dict(policy_extra or {})
        # The publish style chosen in the console applies to every new Job; with
        # none chosen the process baseline (COVER_MODE / FORWARD_CAPTION) is used.
        _name, style = resolve_style(preference.style_json)
        if style:
            policy["publish_style"] = style
        mode = spoiler_mode or preference.spoiler_mode
        if mode == SpoilerMode.ASK:  # asking needed a chat round-trip; the console has no such step
            mode = SpoilerMode.SOURCE
        accepted: IntakeAcceptResult = await self._intake.accept_once(
            owner_id=int(owner_id),
            destination=self._settings.destination,
            media=batch,
            policy=policy,
            spoiler_mode=mode,
        )
        if not accepted.created:
            log_event(self._log, logging.INFO, "intake.update.duplicate_suppressed",
                      job_id=accepted.job.id, item_count=len(batch))
            dup_text = "这些内容之前已经收到过，不会重复下载。"
            if status_message is not None and chat_id is not None and hasattr(self._client, "edit_message"):
                try:
                    await self._client.edit_message(
                        chat_id,
                        getattr(status_message, "id", status_message),
                        dup_text,
                        link_preview=False,
                    )
                    return (0, len(batch))
                except Exception:  # noqa: BLE001
                    pass
            if chat_id is not None:
                await self._safe_send(chat_id, dup_text)
            return (0, len(batch))
        job = accepted.job
        number = await self._display_number(job.id)
        log_event(self._log, logging.INFO, "intake.job.accepted", job_id=job.id, job_no=number,
                  item_count=len(job.items), archive_only=bool(policy.get("archive_only")),
                  input_kinds=",".join(sorted({item.kind.value for item in job.items})))
        self.schedule(job)
        if self._live_tracker is not None:
            target_chat = int(chat_id) if chat_id is not None else int(owner_id)
            try:
                await self._live_tracker.track_jobs(
                    target_chat,
                    [job.id],
                    existing_message=status_message,
                )
            except Exception as exc:  # noqa: BLE001
                log_event(
                    self._log,
                    logging.WARNING,
                    "telegram.live_progress.track_failed",
                    exception_type=type(exc).__name__,
                )
        elif chat_id is not None:
            label = f"任务 #{number}" if number is not None else "任务"
            await self._safe_send(chat_id, self._console_text(f"✅ 已收到 · {label} · {len(job.items)} 个媒体，开始下载。"))
        return (len(job.items), max(0, len(batch) - len(job.items)))

    async def _display_number(self, job_id: str) -> int | None:
        repository = self._repository
        if repository is None:
            return None
        try:
            value = await repository.get_display_no(job_id)
        except Exception:  # noqa: BLE001 - fall back to the durable order
            value = None
        if value is not None:
            return int(value)
        return await repository.get_accepted_order(job_id)

    # -------------------------------------------------------------- scheduling
    async def recover(self, job: Job) -> None:
        if self._intake.is_spoiler_pending(job):
            # A Job left waiting for an in-chat spoiler answer: there is no chat
            # prompt any more, so it continues the way a timeout always did.
            job = await self._intake.apply_spoiler_decision(job, spoiler=False)
        self.schedule(job)

    def schedule(self, job: Job, **_ignored) -> None:
        task = asyncio.create_task(self._process_job(job), name=f"tgvio-job-{job.id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _process_job(self, job: Job) -> None:
        async with self._semaphore:
            repository = self._repository
            if repository is None or not hasattr(self._processor, "prepare"):
                await self._processor.process(job)
                return
            claim = PhaseClaimGuard(repository, job.id, "prepare")
            if not await claim.start():
                log_event(self._log, logging.INFO, "scheduler.prepare.duplicate_suppressed", job_id=job.id)
                if self._dispatcher is not None:
                    self._dispatcher.notify()
                return
            try:
                try:
                    completed = await claim.run(self._processor.prepare(job))
                except asyncio.CancelledError:
                    raise
                except PhaseClaimLostError:
                    log_event(self._log, logging.WARNING, "scheduler.prepare.claim_lost",
                              "Preparation stopped because its durable claim was lost", job_id=job.id)
                    return
                except JobCancelRequested:
                    log_event(self._log, logging.WARNING, "job.run.cancelled", job_id=job.id)
                    return
                except JobHoldRequested:
                    log_event(self._log, logging.INFO, "job.run.held",
                              "Preparation stopped at a safe boundary because the Job is held", job_id=job.id)
                    return
                except Exception as exc:
                    log_event(self._log, logging.ERROR, "job.run.failed", "Job failed during intake preparation",
                              job_id=job.id, exception_type=type(exc).__name__, exc_info=True)
                    return
            finally:
                await claim.stop()
            log_event(self._log, logging.INFO, "job.prepare.result", job_id=completed.id, state=completed.state.value)
            if self._dispatcher is not None:
                self._dispatcher.notify()

    # ----------------------------------------------------------------- helpers
    def _authorized(self, sender_id: int | None) -> bool:
        return sender_id is not None and int(sender_id) in self._settings.allowed_users

    async def _safe_send(self, chat_id: int, text: str, *, buttons=None):
        try:
            if buttons is not None:
                return await self._client.send_message(chat_id, text, buttons=buttons, link_preview=False)
            return await self._client.send_message(chat_id, text, link_preview=False)
        except Exception as exc:
            log_event(self._log, logging.WARNING, "telegram.send.failed", "Failed to send a message",
                      exception_type=type(exc).__name__)
            return None
