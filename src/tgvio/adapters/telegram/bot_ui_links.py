"""Visual multi-link & comment-thread video checklist UI (`ui:lk:*`)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
import secrets
import tempfile
import time
from typing import Any, Awaitable, Callable

from telethon import Button

from tgvio.adapters.telegram.bot_ui_pick import fmt_bytes, fmt_duration
from tgvio.adapters.telegram.link_draft_snapshot import LinkInspectSession as _LinkInspectSession
from tgvio.adapters.telegram.source_runtime import SourceCoordinator, SourceLoginError
from tgvio.adapters.telegram.user_source_threads import InspectableMediaItem, LinkInspectionResult
from tgvio.application.intake import IncomingMedia
from tgvio.application.link_drafts import DRAFT_TTL_SECONDS, LinkDraftStore, LinkSubmitResult

_LINK_PAGE_SIZE = 6
_MAX_SESSIONS = 50
_MAX_DRAFT_MEDIA = 500


class BotLinkInspectUI:
    """Interactive visual video checklist & thumbnail previewer for Telegram links."""

    def __init__(
        self,
        client,
        source: SourceCoordinator | None,
        pick_ui,
        *,
        archive_enabled: bool = True,
    ) -> None:
        self._client = client
        self._source = source
        self._pick = pick_ui
        self._archive_enabled = bool(archive_enabled)
        self._sessions: dict[str, _LinkInspectSession] = {}
        self._busy: set[str] = set()
        self._drafts: LinkDraftStore | None = None
        self._submit_handler: Callable[[int, int, list[IncomingMedia], str], Awaitable[LinkSubmitResult]] | None = None

    def bind_submit_handler(
        self,
        handler: Callable[[int, int, list[IncomingMedia], str], Awaitable[LinkSubmitResult]],
    ) -> None:
        self._submit_handler = handler

    def bind_draft_store(self, store: LinkDraftStore) -> None:
        self._drafts = store

    def _prune_sessions(self) -> None:
        now = int(time.time())
        for token, session in tuple(self._sessions.items()):
            if session.expires_at <= now and token not in self._busy:
                self._sessions.pop(token, None)
        if len(self._sessions) >= _MAX_SESSIONS:
            evictable = [session for session in self._sessions.values() if session.token not in self._busy]
            if evictable:
                self._sessions.pop(min(evictable, key=lambda session: session.expires_at).token, None)

    async def _save(self, session: _LinkInspectSession) -> None:
        if self._drafts is not None:
            await self._drafts.save(
                session.token, session.chat_id, session.sender_id, session.dump(), session.expires_at,
            )

    async def _forget(self, session: _LinkInspectSession) -> None:
        if self._drafts is not None:
            await self._drafts.delete(session.token, session.chat_id, session.sender_id)
        self._sessions.pop(session.token, None)

    async def _load(self, token: str, chat_id: int, sender_id: int) -> _LinkInspectSession | None:
        session = self._sessions.get(token)
        if session is None and self._drafts is not None:
            raw = await self._drafts.load(token, chat_id, sender_id)
            if raw is not None:
                session = _LinkInspectSession.load(token, chat_id, sender_id, raw)
                self._prune_sessions()
                self._sessions[token] = session
        if session is None or (session.chat_id, session.sender_id) != (chat_id, sender_id):
            return None
        if session.expires_at <= int(time.time()):
            return None
        return session

    async def resume_latest(self, chat_id: int, sender_id: int) -> None:
        try:
            latest = await self._drafts.latest(chat_id, sender_id) if self._drafts is not None else None
            if latest is not None:
                token, _raw = latest
                if await self._load(token, chat_id, sender_id) is not None:
                    view, buttons = self.render_session(token)
                    await self._edit_or_send(chat_id, view, buttons=buttons)
                    return
        except Exception:
            await self._edit_or_send(chat_id, "⚠️ 暂时无法读取挑选草稿，请稍后重试。")
            return
        await self._edit_or_send(chat_id, "没有可继续的挑选草稿，或草稿已超过 1 小时。")

    def _create_session(
        self,
        chat_id: int,
        sender_id: int,
        result: LinkInspectionResult,
        *,
        select_all: bool = False,
        back_source_index: int | None = None,
        back_page: int = 0,
    ) -> _LinkInspectSession:
        self._prune_sessions()
        token = secrets.token_hex(12)
        if len(result.items) > _MAX_DRAFT_MEDIA:
            order = sorted(range(len(result.items)), key=lambda idx: not result.items[idx].directly_targeted)
            items = [result.items[idx] for idx in sorted(order[:_MAX_DRAFT_MEDIA])]
        else:
            items = list(result.items)
        if select_all or not any(it.directly_targeted for it in items):
            selected = set(range(len(items)))
        else:
            selected = {i for i, it in enumerate(items) if it.directly_targeted}
        session = _LinkInspectSession(
            token=token,
            chat_id=int(chat_id),
            sender_id=int(sender_id),
            expires_at=int(time.time()) + DRAFT_TTL_SECONDS,
            items=items,
            selected=selected,
            channels=list(result.channels),
            outcomes=list(result.outcomes),
            input_limited=result.input_limited,
            media_limited=len(items) < len(result.items),
            back_source_index=back_source_index,
            back_page=int(back_page),
        )
        self._sessions[token] = session
        return session

    async def open_from_links(
        self,
        chat_id: int,
        sender_id: int,
        text: str,
        *,
        existing_message=None,
    ) -> bool:
        if self._source is None or not self._source.active:
            return False
        try:
            res = await self._source.inspect_links(text)
        except Exception:
            await self._edit_or_send(chat_id, "⚠️ 暂时无法解析，请稍后重发链接。", existing_message=existing_message)
            return True
        if res is None or (not res.items and not res.outcomes):
            err = (
                "⚠️ 读不到这些 Telegram 链接里的视频：请确认个人号可访问该频道、"
                "链接指向含媒体的帖子或评论区，或发送频道主链接直接浏览。"
            )
            await self._edit_or_send(chat_id, err, buttons=None, existing_message=existing_message)
            return True
        session = self._create_session(chat_id, sender_id, res, select_all=False)
        try:
            await self._save(session)
        except Exception:
            self._sessions.pop(session.token, None)
            await self._edit_or_send(chat_id, "⚠️ 挑选草稿未能保存，请重发链接。", existing_message=existing_message)
            return True
        card_text, buttons = self.render_session(session.token)
        await self._edit_or_send(chat_id, card_text, buttons=buttons, existing_message=existing_message)
        return True

    async def open_post_view(
        self,
        chat_id: int,
        sender_id: int,
        source_index: int,
        post_id: int,
        *,
        back_page: int = 0,
    ) -> tuple[str, list[list[Any]]]:
        if self._source is None or not self._source.active:
            return self._pick.render_channels(sender_id)
        res = await self._source.inspect_post(source_index, post_id)
        if res is None or not res.items:
            return await self._pick.render_picker(sender_id, source_index=source_index, page=back_page)
        session = self._create_session(
            chat_id,
            sender_id,
            res,
            select_all=True,
            back_source_index=source_index,
            back_page=back_page,
        )
        try:
            await self._save(session)
        except Exception:
            self._sessions.pop(session.token, None)
            return ("⚠️ 挑选草稿未能保存，请重新打开帖子。", [])
        return self.render_session(session.token)

    def render_session(self, token: str, *, note: str = "") -> tuple[str, list[list[Any]]]:
        session = self._sessions.get(token)
        if session is None:
            return ("⚠️ 该链接挑选卡片已过期，请重新发送链接。", [])
        total = len(session.items)
        pages = max(1, (total + _LINK_PAGE_SIZE - 1) // _LINK_PAGE_SIZE)
        session.page = max(0, min(session.page, pages - 1))
        start = session.page * _LINK_PAGE_SIZE
        chunk = session.items[start : start + _LINK_PAGE_SIZE]

        sel_count = len(session.selected)
        sel_bytes = sum(int(session.items[i].media.size_bytes or 0) for i in session.selected if 0 <= i < total)
        ch_title = session.channels[0][0] if session.channels else "频道媒体"
        lines = [
            f"**🎬 {ch_title} · 视频直观挑选**",
            f"共识别 **{total}** 个媒体 · 已选 **{sel_count}** 个（{fmt_bytes(sel_bytes)}）· 第 {session.page + 1}/{pages} 页",
            "──────────────────",
        ]
        note = note or session.receipt
        if note:
            lines.append(note)
        if session.outcomes:
            counts = {status: sum(entry.status == status for entry in session.outcomes)
                      for status in ("resolved", "no_media", "error", "deferred")}
            lines.append(
                f"链接：已解析 {counts['resolved']} · 无媒体 {counts['no_media']} · "
                f"失败 {counts['error']} · 待继续 {counts['deferred']}"
            )
            mark = {"resolved": "✓", "no_media": "空", "error": "失败", "deferred": "待"}
            lines.append(" ".join(f"{i}{mark[entry.status]}" for i, entry in enumerate(session.outcomes, 1)))
        if session.input_limited:
            lines.append("本卡只记录前 100 个链接目标，其余请另发。")
        if session.media_limited:
            lines.append(f"本卡最多保留 {_MAX_DRAFT_MEDIA} 个媒体；更多内容请分批打开。")
        if session.handled:
            lines.append(f"其中 {len(session.handled)} 个媒体已处理，不会重复提交。")
        for offset, insp in enumerate(chunk):
            abs_idx = start + offset
            pos = offset + 1
            mark = "已处理" if abs_idx in session.handled else "✓" if abs_idx in session.selected else "○"
            pin = "🎯" if insp.directly_targeted else ""
            icon = "🎬" if insp.media.kind.value == "video" else "🖼"
            dur = fmt_duration(insp.duration_seconds)
            res = f"{insp.height}p" if insp.height else ""
            specs = " · ".join(p for p in (dur, fmt_bytes(insp.media.size_bytes), res) if p)
            lines.append(f"`{pos}.` {mark}{pin} {icon} {specs}\n    {insp.label[:80]}")

        buttons: list[list[Any]] = []
        if chunk:
            sel_row: list[Any] = []
            for offset in range(len(chunk)):
                abs_idx = start + offset
                if abs_idx in session.handled:
                    continue
                pos = offset + 1
                lbl = f"✓ {pos}" if abs_idx in session.selected else f"{pos}"
                sel_row.append(Button.inline(lbl, f"ui:lk:t:{token}:{abs_idx}".encode()))
                if len(sel_row) == 3:
                    buttons.append(sel_row)
                    sel_row = []
            if sel_row:
                buttons.append(sel_row)

        pending_n = total - len(session.handled)
        if pending_n:
            targeted_n = sum(it.directly_targeted for i, it in enumerate(session.items) if i not in session.handled)
            ctrl_row = [Button.inline(f"☑️ 全选({pending_n})", f"ui:lk:all:{token}".encode())]
            if 0 < targeted_n < pending_n:
                ctrl_row.append(Button.inline(f"🎯 仅原链({targeted_n})", f"ui:lk:tgt:{token}".encode()))
            ctrl_row.append(Button.inline("✕ 清空", f"ui:lk:clr:{token}".encode()))
            buttons.append(ctrl_row)
        continuations = []
        if any(entry.status == "deferred" for entry in session.outcomes):
            continuations.append(Button.inline("继续解析待处理链接", f"ui:lk:more:{token}".encode()))
        if any(entry.status == "error" for entry in session.outcomes):
            continuations.append(Button.inline("只重试失败链接", f"ui:lk:retry:{token}".encode()))
        if continuations:
            buttons.append(continuations)
        if chunk:
            buttons.append([
                Button.inline("🗑 收起预览", f"ui:lk:dpre:{token}".encode()) if session.preview_msg_ids
                else Button.inline("🖼 预览图", f"ui:lk:pre:{token}".encode()),
            ])

        if pages > 1:
            nav: list[Any] = []
            if session.page > 0:
                nav.append(Button.inline("‹ 上页", f"ui:lk:p:{token}:{session.page - 1}".encode()))
            nav.append(Button.inline(f"{session.page + 1}/{pages}", f"ui:lk:p:{token}:{session.page}".encode()))
            if session.page + 1 < pages:
                nav.append(Button.inline("下页 ›", f"ui:lk:p:{token}:{session.page + 1}".encode()))
            buttons.append(nav)

        if sel_count > 0:
            row_a: list[Any] = []
            if self._archive_enabled:
                row_a.append(Button.inline(f"☁️ 仅存网盘 ({sel_count})", f"ui:lk:go:{token}:arc:{session.revision}".encode()))
            row_a.append(
                Button.inline(
                    f"📤 发频道+存盘 ({sel_count})" if self._archive_enabled else f"📤 发布 ({sel_count})",
                    f"ui:lk:go:{token}:pub:{session.revision}".encode(),
                )
            )
            buttons.append(row_a)
            buttons.append([Button.inline(f"📥 加入 /begin 草稿 ({sel_count})", f"ui:lk:go:{token}:col:{session.revision}".encode())])

        bottom: list[Any] = []
        if session.back_source_index is not None:
            bottom.append(Button.inline("‹ 返回频道列表", f"ui:lk:bk:{token}".encode()))
        elif session.channels:
            ch_name, _ref = session.channels[0]
            short_ch = ch_name[:10] + "…" if len(ch_name) > 10 else ch_name
            bottom.append(Button.inline(f"📺 浏览 {short_ch} 全频道", f"ui:lk:ch:{token}:0".encode()))
        bottom.append(Button.inline("✕ 关闭", f"ui:lk:cls:{token}".encode()))
        buttons.append(bottom)
        return ("\n".join(lines), buttons)

    async def handle_action(
        self,
        chat_id: int,
        sender_id: int,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        if len(parts) < 2:
            return ("无效操作", None, False)
        act, token = parts[0], parts[1]
        if token in self._busy:
            return ("此卡片有操作正在处理，请稍候", None, False)
        self._busy.add(token)
        try:
            session = await self._load(token, int(chat_id), int(sender_id))
            if session is None:
                return ("卡片已过期或不属于当前会话", None, False)
            return await self._apply_action(session, act, parts, event)
        except Exception:
            # The durable copy remains the source of truth if a state update
            # failed. Never display the details of an upstream exception.
            if self._drafts is not None:
                self._sessions.pop(token, None)
            return ("操作未确认，可用 /linkdraft 恢复核对", None, False)
        finally:
            self._busy.discard(token)

    async def _apply_action(self, session: _LinkInspectSession, act: str, parts: list[str], event):
        token, chat_id, sender_id = session.token, session.chat_id, session.sender_id

        if act in {"more", "retry"}:
            if self._source is None or not self._source.active:
                return ("请先恢复来源登录，草稿会保留", None, False)
            status = "deferred" if act == "more" else "error"
            ordered = session.outcomes
            if act == "retry":
                offset = session.retry_offset
                ordered = ordered[offset:] + ordered[:offset]
            refs = [entry.link for entry in ordered if entry.status == status]
            if not refs:
                return ("没有需要解析的链接", None, False)
            await event.answer("正在解析所选链接…")
            try:
                result = await self._source.inspect_references(refs)
            except Exception:
                result = None
            if result is None:
                return ("", self.render_session(token, note="⚠️ 暂时无法读取链接，原选择已保留。"), True)
            if act == "retry":
                attempted = [entry.link for entry in result.outcomes if entry.status != "deferred"]
                if attempted:
                    session.retry_offset = next(
                        (i + 1) % len(session.outcomes)
                        for i, entry in enumerate(session.outcomes) if entry.link == attempted[-1]
                    )
            self._merge(session, result)
            session.revision += 1
            try:
                await self._save(session)
            except Exception:
                if self._drafts is not None:
                    self._sessions.pop(token, None)
                return ("", ("⚠️ 草稿未更新，请用 /linkdraft 恢复。", []), True)
            return ("", self.render_session(token), True)

        if act == "t" and len(parts) >= 3:
            idx = int(parts[2])
            if 0 <= idx < len(session.items) and idx not in session.handled:
                if idx in session.selected:
                    session.selected.remove(idx)
                    toast = f"已取消（剩 {len(session.selected)} 个）"
                else:
                    session.selected.add(idx)
                    toast = f"✓ 已选（共 {len(session.selected)} 个）"
                session.revision += 1
                await self._save(session)
                return (toast, self.render_session(token), False)
            return ("序号无效", self.render_session(token), False)

        if act == "all":
            session.selected = set(range(len(session.items))) - session.handled
            session.revision += 1
            await self._save(session)
            return (f"已全选 {len(session.selected)} 个", self.render_session(token), False)

        if act == "tgt":
            session.selected = {i for i, it in enumerate(session.items) if it.directly_targeted and i not in session.handled}
            session.revision += 1
            await self._save(session)
            return (f"已选原链 {len(session.selected)} 个", self.render_session(token), False)

        if act == "clr":
            session.selected.clear()
            session.revision += 1
            await self._save(session)
            return ("已清空选择", self.render_session(token), False)

        if act == "p" and len(parts) >= 3:
            session.page = int(parts[2])
            await self._save(session)
            return ("", self.render_session(token), False)

        if act == "pre":
            await event.answer("🖼 正在拉取本页视频缩略图…")
            await self._send_page_previews(chat_id, session)
            await self._save(session)
            return ("", self.render_session(token), True)

        if act == "dpre":
            await self._cleanup_previews(chat_id, session)
            await self._save(session)
            return ("已收起预览图", self.render_session(token), False)

        if act == "go" and len(parts) >= 3:
            mode = parts[2]
            if mode not in {"col", "arc", "pub"} or (mode == "arc" and not self._archive_enabled):
                return ("该提交方式不可用", None, False)
            if self._drafts is not None and (len(parts) < 4 or parts[3] != str(session.revision)):
                return ("勾选项已更新，请核对后提交", self.render_session(token), False)
            selected = sorted(session.selected - session.handled)
            if not selected:
                return ("请先勾选至少 1 个视频", self.render_session(token), False)
            if self._submit_handler is None:
                return ("暂时无法提交，选择已保留", self.render_session(token), False)
            await event.answer("🚀 正在提交所选视频…")
            try:
                result = await self._submit_handler(chat_id, sender_id, [session.items[i].media for i in selected], mode)
                if not 0 <= result.processed <= len(selected) or min(result.queued, result.already_received) < 0:
                    raise ValueError("invalid intake receipt")
            except Exception:
                return ("", self.render_session(token, note="⚠️ 提交未确认，已保留选择。重试时不会重复入队。"), True)
            handled = set(selected[:result.processed])
            session.handled.update(handled)
            session.selected.difference_update(handled)
            if handled:
                session.revision += 1
            await self._cleanup_previews(chat_id, session)
            label = "加入收集草稿" if mode == "col" else "加入网盘队列" if mode == "arc" else "加入发布队列"
            note = f"已{label} {result.queued} 项 · 已有记录 {result.already_received} 项"
            if result.job_numbers:
                note += " · " + "、".join(f"#{number}" for number in result.job_numbers[:8])
                if len(result.job_numbers) > 8:
                    note += " 等任务"
            if result.processed < len(selected):
                note += f"\n⚠️ 还有 {len(selected) - result.processed} 项未确认，已保留勾选。"
            elif result.interrupted:
                note += "\n⚠️ 确认中断，请到任务列表核对。"
            session.receipt = note
            try:
                await self._save(session)
            except Exception:
                if self._drafts is not None:
                    self._sessions.pop(token, None)
                return ("", (f"{note}\n⚠️ 草稿回执未更新，请用 /linkdraft 恢复核对。", []), True)
            return ("", self.render_session(token, note=note), True)

        if act == "ch" and len(parts) >= 3:
            ch_idx = int(parts[2])
            if self._source is None or not (0 <= ch_idx < len(session.channels)):
                return ("未找到该频道", self.render_session(token), False)
            await event.answer("📺 正在加载该频道视频列表…")
            await self._cleanup_previews(chat_id, session)
            _title, ch_ref = session.channels[ch_idx]
            try:
                src_idx = await self._source.ensure_chat_and_index(ch_ref)
            except SourceLoginError as exc:
                return ("", (f"⚠️ 无法打开频道 `{ch_ref}`：{exc}", []), True)
            await self._save(session)
            return ("", await self._pick.render_picker(sender_id, source_index=src_idx, page=0), True)

        if act == "bk":
            await event.answer("正在返回列表…")
            await self._cleanup_previews(chat_id, session)
            src_idx = session.back_source_index or 0
            b_page = session.back_page
            await self._save(session)
            return ("", await self._pick.render_picker(sender_id, source_index=src_idx, page=b_page), True)

        if act == "cls":
            await self._cleanup_previews(chat_id, session)
            await self._forget(session)
            return ("已关闭", ("已关闭本次视频挑选卡片。", []), False)

        return ("未识别的操作", None, False)

    @staticmethod
    def _merge(session: _LinkInspectSession, result: LinkInspectionResult) -> None:
        updates = {entry.link: entry for entry in result.outcomes if entry.status != "deferred"}
        session.outcomes = [updates.get(entry.link, entry) for entry in session.outcomes]
        channels = dict((ref, title) for title, ref in session.channels)
        for title, ref in result.channels:
            channels.setdefault(ref, title)
        session.channels = [(title, ref) for ref, title in channels.items()]

        def key(item: InspectableMediaItem) -> tuple[int | None, int | None]:
            return (item.media.source_chat_id, item.media.source_message_id)

        known = {key(item): i for i, item in enumerate(session.items)}
        for item in result.items:
            idx = known.get(key(item))
            if idx is not None:
                if item.directly_targeted and not session.items[idx].directly_targeted:
                    session.items[idx] = replace(session.items[idx], directly_targeted=True)
                continue  # Keep the user's existing selection by stable identity.
            if len(session.items) >= _MAX_DRAFT_MEDIA:
                session.media_limited = True
                continue
            idx = len(session.items)
            known[key(item)] = idx
            session.items.append(item)
            if item.directly_targeted:
                session.selected.add(idx)

    async def _send_page_previews(self, chat_id: int, session: _LinkInspectSession) -> None:
        if self._source is None or not hasattr(self._client, "send_file"):
            return
        await self._cleanup_previews(chat_id, session)
        start = session.page * _LINK_PAGE_SIZE
        chunk = session.items[start : start + _LINK_PAGE_SIZE]
        if not chunk:
            return
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            paths = await asyncio.gather(
                *(
                    self._source.fetch_inspectable_thumb(item, tmp_dir, offset + 1)
                    for offset, item in enumerate(chunk)
                )
            )
            valid: list[tuple[int, Path, InspectableMediaItem]] = [
                (offset + 1, path, chunk[offset])
                for offset, path in enumerate(paths)
                if path is not None and path.is_file()
            ]
            if not valid:
                with suppress(Exception):
                    await self._client.send_message(chat_id, "⚠️ 本页视频暂无可用缩略图，请直接按时长/大小点选。", link_preview=False)
                return
            cap_lines = [f"🖼 第 {session.page + 1} 页缩略图对照（对应下方序号）："]
            for pos, _p, insp in valid:
                dur = fmt_duration(insp.duration_seconds)
                cap_lines.append(f"`{pos}.` {dur} · {fmt_bytes(insp.media.size_bytes)} · {insp.label}")
            file_args = [str(p) for _pos, p, _it in valid]
            sent = await self._client.send_file(
                chat_id,
                file_args if len(file_args) > 1 else file_args[0],
                caption="\n".join(cap_lines),
            )
            msgs = sent if isinstance(sent, list) else [sent]
            session.preview_msg_ids = [int(getattr(m, "id", 0)) for m in msgs if getattr(m, "id", None)]

    async def _cleanup_previews(self, chat_id: int, session: _LinkInspectSession) -> None:
        ids = list(session.preview_msg_ids)
        session.preview_msg_ids = []
        if ids and hasattr(self._client, "delete_messages"):
            with suppress(Exception):
                await self._client.delete_messages(chat_id, ids)

    async def _edit_or_send(self, chat_id: int, text: str, *, buttons=None, existing_message=None) -> None:
        clean_btns = buttons if buttons else None
        if existing_message is not None and hasattr(self._client, "edit_message"):
            try:
                await self._client.edit_message(
                    chat_id,
                    getattr(existing_message, "id", existing_message),
                    text,
                    buttons=clean_btns,
                    link_preview=False,
                )
                return
            except Exception:  # noqa: BLE001
                pass
        await self._client.send_message(chat_id, text, buttons=clean_btns, link_preview=False)
