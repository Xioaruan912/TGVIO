"""Manual draft collection (/begin … /end) and persistence mixin for Telegram intake."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
import json
import logging
import secrets
import time
from typing import Any, Iterable

from tgvio.adapters.telegram.bot_ui import collection_inline_buttons
from tgvio.application.intake import IncomingMedia
from tgvio.domain.job import MediaKind
from tgvio.observability import log_event


@dataclass(slots=True)
class _ManualCollection:
    chat_id: int
    sender_id: int
    media: list[IncomingMedia] = field(default_factory=list)
    captions: list[str] = field(default_factory=list)
    seen_keys: set[tuple[int | None, int | None, str]] = field(default_factory=set)
    started_at: float = 0.0
    ack_task: asyncio.Task | None = None
    ack_message_id: int | None = None


class IntakeManualMixin:
    """Owns persisted /begin…/end manual draft collection and status reporting."""

    def draft_summary(self, chat_id: int, sender_id: int) -> tuple[bool, int, int]:
        collection = self._manual_collections.get((int(chat_id), int(sender_id)))
        if collection is None:
            return (False, 0, 0)
        return (True, len(collection.media), len(collection.captions))

    async def handle_collection_ui_action(self, chat_id: int, sender_id: int, action: str) -> str:
        key = (int(chat_id), int(sender_id))
        if action == "toggle":
            if key in self._manual_collections:
                await self._end_collection(chat_id, sender_id, archive_only=False)
                return "已结束收集并提交"
            await self._begin_collection(chat_id, sender_id)
            return "已开始手动收集"
        if action == "pub":
            await self._end_collection(chat_id, sender_id, archive_only=False)
            return "已合并提交（发频道+存网盘）"
        if action == "arc":
            await self._end_collection(chat_id, sender_id, archive_only=True)
            return "已提交为仅存网盘"
        if action == "undo":
            await self._undo_collection(chat_id, sender_id)
            return "已撤回上一条"
        if action == "can":
            await self._cancel_collection(chat_id, sender_id)
            return "已取消并清空草稿"
        return ""

    async def _begin_collection(self, chat_id: int, sender_id: int) -> None:
        key = (int(chat_id), int(sender_id))
        existing = self._manual_collections.get(key)
        if existing is not None:
            await self._safe_send(
                chat_id,
                f"已在手动收集模式中（当前已暂存 {len(existing.media)} 个媒体）。继续转发内容，完成后发送 /end 提交，或 /cancel 取消。",
            )
            return
        loop = asyncio.get_running_loop()
        self._manual_collections[key] = _ManualCollection(
            chat_id=int(chat_id),
            sender_id=int(sender_id),
            started_at=loop.time(),
        )
        self._unbegun_notice_at.pop(key, None)
        await self._persist_manual_collection(key)
        buttons = (
            collection_inline_buttons(archive_enabled=bool(getattr(self._settings, "archive_enabled", True)))
            if self._ui is not None
            else None
        )
        await self._safe_send(
            chat_id,
            "🟢 已开始手动收集（会话已持久化，重启不丢）。\n请依次转发视频、图片、禁转频道链接或文字；发完点下方按钮或发送 /end 提交。",
            buttons=buttons,
        )

    async def _end_collection(self, chat_id: int, sender_id: int, *, archive_only: bool = False) -> None:
        key = (int(chat_id), int(sender_id))
        collection = self._manual_collections.pop(key, None)
        if collection is None:
            await self._safe_send(chat_id, "当前没有进行中的收集，请先发送 /begin 开始。")
            return
        if collection.ack_task is not None:
            collection.ack_task.cancel()
        await self._persist_manual_collection(key)
        if not collection.media:
            await self._safe_send(chat_id, "已结束本次收集，但没有收到任何媒体，未创建任务。")
            return
        items = list(collection.media)
        if collection.captions:
            merged_caption = "\n".join(text for text in collection.captions if text).strip()
            if merged_caption:
                first = items[0]
                combined = f"{merged_caption}\n{first.caption}".strip() if first.caption else merged_caption
                items[0] = replace(first, caption=combined)
        policy_extra = {"archive_only": True} if archive_only else None
        max_items = max(1, int(getattr(self._settings, "batch_max_items", 100)))
        for start in range(0, len(items), max_items):
            await self._accept_and_schedule(
                chat_id,
                sender_id,
                items[start : start + max_items],
                policy_extra=policy_extra,
            )

    async def _undo_collection(self, chat_id: int, sender_id: int) -> None:
        key = (int(chat_id), int(sender_id))
        collection = self._manual_collections.get(key)
        if collection is None:
            await self._safe_send(chat_id, "当前没有进行中的收集。")
            return
        if collection.media:
            removed = collection.media.pop()
            collection.seen_keys.discard((removed.source_chat_id, removed.source_message_id, removed.source))
            await self._persist_manual_collection(key)
            await self._safe_send(
                chat_id,
                f"↩️ 已撤回最后 1 个媒体（当前剩余 {len(collection.media)} 个媒体，{len(collection.captions)} 条文字）。",
            )
            return
        if collection.captions:
            collection.captions.pop()
            await self._persist_manual_collection(key)
            await self._safe_send(
                chat_id,
                f"↩️ 已撤回最后 1 条文字（当前剩余 {len(collection.media)} 个媒体，{len(collection.captions)} 条文字）。",
            )
            return
        await self._safe_send(chat_id, "当前暂存为空，没有可撤回的内容。")

    async def _cancel_collection(self, chat_id: int, sender_id: int) -> None:
        key = (int(chat_id), int(sender_id))
        collection = self._manual_collections.pop(key, None)
        if collection is None:
            await self._safe_send(chat_id, "当前没有进行中的收集。")
            return
        if collection.ack_task is not None:
            collection.ack_task.cancel()
        await self._persist_manual_collection(key)
        await self._safe_send(chat_id, f"已取消本次收集（清空了 {len(collection.media)} 个暂存媒体）。")

    async def _status_report(self, chat_id: int, sender_id: int) -> None:
        key = (int(chat_id), int(sender_id))
        collection = self._manual_collections.get(key)
        lines: list[str] = []
        if collection is not None:
            lines.append(
                f"📥 手动收集进行中：已暂存 {len(collection.media)} 个媒体、{len(collection.captions)} 条文字。"
            )
        else:
            lines.append("⏸️ 当前未在收集模式（发送 /begin 开始收集）。")
        repo = self._repository
        if repo is not None and hasattr(repo, "job_state_counts"):
            try:
                job_counts = await repo.job_state_counts()
                active = sum(
                    int(job_counts.get(s, 0))
                    for s in ("received", "downloading", "downloaded", "analyzing", "analyzed", "planned", "publishing")
                )
                failed = int(job_counts.get("failed", 0))
                lines.append(f"📋 任务队列：{active} 个进行中，{failed} 个失败。")
            except Exception:  # noqa: BLE001
                pass
        if repo is not None and hasattr(repo, "archive_state_counts"):
            try:
                arc = await repo.archive_state_counts()
                uploading = sum(int(arc.get(s, 0)) for s in ("planned", "staging", "uploading", "verifying"))
                lines.append(
                    f"☁️ 网盘归档：{uploading} 个进行中，已备份 {int(arc.get('committed', 0))}，失败 {int(arc.get('failed', 0))}。"
                )
            except Exception:  # noqa: BLE001
                pass
        await self._safe_send(chat_id, self._console_text("\n".join(lines)))

    async def _collect_manual(
        self, collection: _ManualCollection, media: Iterable[IncomingMedia], *, durable: bool = False,
    ) -> int:
        added = 0
        for item in media:
            dedupe_key = (item.source_chat_id, item.source_message_id, item.source)
            if dedupe_key in collection.seen_keys:
                continue
            collection.seen_keys.add(dedupe_key)
            collection.media.append(item)
            added += 1
        if added or durable:
            key = (collection.chat_id, collection.sender_id)
            await self._persist_manual_collection(key, strict=durable)
            if not durable:
                self._schedule_collection_ack(key, collection)
        return added

    @staticmethod
    def _collection_flag_key(key: tuple[int, int]) -> str:
        return f"manual_collection:{key[0]}:{key[1]}"

    async def _persist_manual_collection(self, key: tuple[int, int], *, strict: bool = False) -> None:
        repo = self._repository
        if repo is None or not hasattr(repo, "set_runtime_flag"):
            if strict:
                raise RuntimeError("manual draft storage unavailable")
            return
        collection = self._manual_collections.get(key)
        flag_key = self._collection_flag_key(key)
        try:
            if collection is None:
                await repo.set_runtime_flag(flag_key, "")
                return
            payload = {
                "chat_id": collection.chat_id,
                "sender_id": collection.sender_id,
                "captions": list(collection.captions),
                "media": [
                    {
                        "kind": item.kind.value,
                        "source": item.source,
                        "caption": item.caption,
                        "size_bytes": item.size_bytes,
                        "name": item.name,
                        "spoiler": item.spoiler,
                        "grouped_id": item.grouped_id,
                        "source_chat_id": item.source_chat_id,
                        "source_message_id": item.source_message_id,
                        "metadata": dict(item.metadata),
                    }
                    for item in collection.media
                ],
            }
            await repo.set_runtime_flag(flag_key, json.dumps(payload, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001 - best-effort for legacy /begin callers
            if strict:
                raise
            log_event(self._log, logging.WARNING, "intake.manual.persist_failed", exception_type=type(exc).__name__)

    async def _restore_manual_collections(self) -> None:
        repo = self._repository
        if repo is None or not hasattr(repo, "get_runtime_flags"):
            return
        try:
            flags = await repo.get_runtime_flags()
        except Exception:  # noqa: BLE001
            return
        loop = asyncio.get_running_loop()
        for flag_key, raw in flags.items():
            if not flag_key.startswith("manual_collection:") or not raw:
                continue
            try:
                data = json.loads(raw)
                chat_id = int(data["chat_id"])
                sender_id = int(data["sender_id"])
                collection = _ManualCollection(
                    chat_id=chat_id,
                    sender_id=sender_id,
                    captions=[str(c) for c in data.get("captions", [])],
                    started_at=loop.time(),
                )
                for row in data.get("media", []):
                    item = IncomingMedia(
                        kind=MediaKind(str(row["kind"])),
                        source=str(row["source"]),
                        caption=str(row.get("caption") or ""),
                        size_bytes=int(row.get("size_bytes") or 0),
                        name=row.get("name"),
                        spoiler=bool(row.get("spoiler", False)),
                        grouped_id=row.get("grouped_id"),
                        source_chat_id=row.get("source_chat_id"),
                        source_message_id=row.get("source_message_id"),
                        metadata=dict(row.get("metadata") or {}),
                    )
                    collection.seen_keys.add((item.source_chat_id, item.source_message_id, item.source))
                    collection.media.append(item)
                self._manual_collections[(chat_id, sender_id)] = collection
            except Exception:  # noqa: BLE001
                continue

    def _schedule_collection_ack(self, key: tuple[int, int], collection: _ManualCollection) -> None:
        if collection.ack_task is not None:
            collection.ack_task.cancel()
        delay_ms = int(getattr(self._settings, "batch_window_ms", 1200))
        delay = max(0.0, min(delay_ms / 1000.0, 1.5))
        task = asyncio.create_task(self._send_collection_ack(key, delay), name=f"tgvio-manual-ack-{key[0]}-{key[1]}")
        collection.ack_task = task
        self._manual_ack_tasks.add(task)
        task.add_done_callback(self._manual_ack_tasks.discard)

    async def _send_collection_ack(self, key: tuple[int, int], delay: float) -> None:
        if delay > 0:
            await asyncio.sleep(delay)
        collection = self._manual_collections.get(key)
        if collection is None:
            return
        text_part = f" · {len(collection.captions)} 条文字" if collection.captions else ""
        text = f"📥 已暂存 {len(collection.media)} 个媒体{text_part}。继续转发或点下方按钮提交。"
        buttons = (
            collection_inline_buttons(archive_enabled=bool(getattr(self._settings, "archive_enabled", True)))
            if self._ui is not None
            else None
        )
        if collection.ack_message_id is not None and hasattr(self._client, "edit_message"):
            try:
                if buttons is not None:
                    await self._client.edit_message(collection.chat_id, collection.ack_message_id, text, buttons=buttons)
                else:
                    await self._client.edit_message(collection.chat_id, collection.ack_message_id, text)
                return
            except Exception:  # noqa: BLE001 - fall back to posting a fresh status line
                pass
        message = await self._safe_send(collection.chat_id, text, buttons=buttons)
        message_id = getattr(message, "id", None)
        if message_id is not None:
            collection.ack_message_id = int(message_id)

    async def _notify_unbegun(self, chat_id: int, sender_id: int) -> None:
        key = (int(chat_id), int(sender_id))
        now = asyncio.get_running_loop().time()
        last = self._unbegun_notice_at.get(key, -1e9)
        if now - last < 5.0:
            return
        self._unbegun_notice_at[key] = now
        await self._safe_send(
            chat_id,
            "当前为手动收集模式，不会按单条消息直接创建任务。\n请先发送 /begin 开始收集，全部转发后再发送 /end 合并提交。",
        )

    def list_manual_collections(self) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for (_chat_id, _sender_id), collection in sorted(self._manual_collections.items()):
            result.append(
                {
                    "chat_id": collection.chat_id,
                    "sender_id": collection.sender_id,
                    "count": len(collection.media),
                    "captions": list(collection.captions),
                    "items": [
                        {
                            "index": idx,
                            "kind": item.kind.value,
                            "name": item.name or "",
                            "caption": item.caption or "",
                            "size_bytes": int(item.size_bytes or 0),
                        }
                        for idx, item in enumerate(collection.media)
                    ],
                }
            )
        return result

    async def remove_manual_item(
        self,
        chat_id: int,
        sender_id: int,
        index: int,
    ) -> list[dict[str, object]]:
        key = (int(chat_id), int(sender_id))
        collection = self._manual_collections.get(key)
        if collection is None:
            raise KeyError("draft not found")
        if index < 0 or index >= len(collection.media):
            raise IndexError("item index out of range")
        removed = collection.media.pop(index)
        collection.seen_keys.discard((removed.source_chat_id, removed.source_message_id, removed.source))
        await self._persist_manual_collection(key)
        return self.list_manual_collections()

    async def submit_manual_collection(
        self,
        chat_id: int,
        sender_id: int,
        *,
        archive_only: bool = False,
    ) -> list[dict[str, object]]:
        key = (int(chat_id), int(sender_id))
        if key not in self._manual_collections:
            raise KeyError("draft not found")
        await self._end_collection(int(chat_id), int(sender_id), archive_only=bool(archive_only))
        return self.list_manual_collections()

    async def discard_manual_collection(
        self,
        chat_id: int,
        sender_id: int,
    ) -> list[dict[str, object]]:
        key = (int(chat_id), int(sender_id))
        if key not in self._manual_collections:
            raise KeyError("draft not found")
        await self._cancel_collection(int(chat_id), int(sender_id))
        return self.list_manual_collections()

    async def _offer_unbegun_media(
        self,
        chat_id: int,
        sender_id: int,
        media: list[IncomingMedia],
        *,
        thread_media: list[IncomingMedia] | None = None,
        existing_message=None,
    ) -> None:
        if self._ui is not None and hasattr(self._ui, "offer_quick_media") and media:
            now = time.monotonic()
            thread_batches = getattr(self, "_quick_thread_batches", None)
            if thread_batches is None:
                thread_batches = {}
                self._quick_thread_batches = thread_batches
            expired = [k for k, (ts, _, _, _) in self._quick_media_batches.items() if now - ts > 3600.0]
            for k in expired:
                self._quick_media_batches.pop(k, None)
                thread_batches.pop(k, None)
            while len(self._quick_media_batches) >= 50:
                oldest = min(self._quick_media_batches, key=lambda k: self._quick_media_batches[k][0])
                self._quick_media_batches.pop(oldest, None)
                thread_batches.pop(oldest, None)
            token = secrets.token_hex(4)
            self._quick_media_batches[token] = (now, int(chat_id), int(sender_id), list(media))
            thread_count = len(thread_media) if thread_media else 0
            if thread_media:
                thread_batches[token] = list(thread_media)
            try:
                await self._ui.offer_quick_media(
                    int(chat_id),
                    token,
                    len(media),
                    thread_count=thread_count,
                    existing_message=existing_message,
                )
            except TypeError:
                await self._ui.offer_quick_media(int(chat_id), token, len(media))
            return
        await self._notify_unbegun(chat_id, sender_id)

    async def handle_quick_media_action(
        self,
        chat_id: int,
        sender_id: int,
        act: str,
        token: str,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None]:
        entry = self._quick_media_batches.pop(token, None)
        thread_batch = getattr(self, "_quick_thread_batches", {}).pop(token, None)
        if entry is None or (time.monotonic() - entry[0] > 3600.0):
            return ("快捷卡片已过期，请重发媒体", ("⚠️ 该快捷操作卡片已过期，请重新转发媒体。", []))
        _ts, stored_chat, stored_sender, batch = entry
        if act == "ign":
            return ("已忽略", ("已忽略本次内容。", []))
        if act in {"col", "tcol"}:
            chosen = (thread_batch or batch) if act == "tcol" else batch
            key = (stored_chat or int(chat_id), stored_sender or int(sender_id))
            collection = self._manual_collections.get(key)
            if collection is None:
                await self._begin_collection(key[0], key[1])
                collection = self._manual_collections.get(key)
            if collection is None:
                return ("无法进入收集模式", ("⚠️ 启动 `/begin` 收集失败，请手动输入 `/begin`。", []))
            await self._collect_manual(collection, chosen)
            return ("已加入收集草稿", (f"📥 已将 {len(chosen)} 个媒体转入 `/begin` 草稿，可继续转发或点结束。", []))
        if act in {"pub", "arc", "tpub", "tarc"}:
            chosen = (thread_batch or batch) if act in {"tpub", "tarc"} else batch
            archive_only = act in {"arc", "tarc"}
            policy_extra = {"archive_only": True} if archive_only else None
            max_items = max(1, int(getattr(self._settings, "batch_max_items", 100)))
            target_chat = stored_chat or int(chat_id)
            target_sender = stored_sender or int(sender_id)
            for start in range(0, len(chosen), max_items):
                await self._accept_and_schedule(
                    target_chat,
                    target_sender,
                    chosen[start : start + max_items],
                    policy_extra=policy_extra,
                )
            label = "☁️ 仅存短视频网盘" if archive_only else "📤 发频道 + 存短视频网盘"
            return ("已提交任务", (f"✅ 已提交 {len(chosen)} 个媒体（{label}）。", []))
        return ("未识别的操作", None)
