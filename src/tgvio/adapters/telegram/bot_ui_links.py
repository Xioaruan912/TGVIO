"""Visual multi-link & comment-thread video checklist UI (`ui:lk:*`)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
import secrets
import tempfile
import time
from typing import Any, Awaitable, Callable

from telethon import Button

from tgvio.adapters.telegram.bot_ui_pick import fmt_bytes, fmt_duration
from tgvio.adapters.telegram.source_runtime import SourceCoordinator, SourceLoginError
from tgvio.adapters.telegram.user_source_threads import InspectableMediaItem, LinkInspectionResult
from tgvio.application.intake import IncomingMedia

_LINK_PAGE_SIZE = 6
_SESSION_TTL_SECONDS = 3600.0
_MAX_SESSIONS = 50


@dataclass
class _LinkInspectSession:
    token: str
    chat_id: int
    sender_id: int
    created_at: float
    items: list[InspectableMediaItem]
    selected: set[int] = field(default_factory=set)
    page: int = 0
    channels: list[tuple[str, str]] = field(default_factory=list)
    back_source_index: int | None = None
    back_page: int = 0
    preview_msg_ids: list[int] = field(default_factory=list)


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
        self._submit_handler: Callable[[int, int, list[IncomingMedia], str], Awaitable[str]] | None = None

    def bind_submit_handler(
        self,
        handler: Callable[[int, int, list[IncomingMedia], str], Awaitable[str]],
    ) -> None:
        self._submit_handler = handler

    def _prune_sessions(self) -> None:
        now = time.monotonic()
        expired = [k for k, s in self._sessions.items() if now - s.created_at > _SESSION_TTL_SECONDS]
        for k in expired:
            self._sessions.pop(k, None)
        while len(self._sessions) >= _MAX_SESSIONS:
            oldest = min(self._sessions, key=lambda k: self._sessions[k].created_at)
            self._sessions.pop(oldest, None)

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
        token = secrets.token_hex(4)
        if select_all or not any(it.directly_targeted for it in result.items):
            selected = set(range(len(result.items)))
        else:
            selected = {i for i, it in enumerate(result.items) if it.directly_targeted}
        session = _LinkInspectSession(
            token=token,
            chat_id=int(chat_id),
            sender_id=int(sender_id),
            created_at=time.monotonic(),
            items=list(result.items),
            selected=selected,
            channels=list(result.channels),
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
        res = await self._source.inspect_links(text)
        if res is None or not res.items:
            err = (
                "⚠️ 读不到这些 Telegram 链接里的视频：请确认个人号可访问该频道、"
                "链接指向含媒体的帖子或评论区，或发送频道主链接直接浏览。"
            )
            await self._edit_or_send(chat_id, err, buttons=None, existing_message=existing_message)
            return True
        session = self._create_session(chat_id, sender_id, res, select_all=False)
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
        return self.render_session(session.token)

    def render_session(self, token: str) -> tuple[str, list[list[Any]]]:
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
        for offset, insp in enumerate(chunk):
            abs_idx = start + offset
            pos = offset + 1
            mark = "✓" if abs_idx in session.selected else "○"
            pin = "🎯" if insp.directly_targeted else ""
            icon = "🎬" if insp.media.kind.value == "video" else "🖼"
            dur = fmt_duration(insp.duration_seconds)
            res = f"{insp.height}p" if insp.height else ""
            specs = " · ".join(p for p in (dur, fmt_bytes(insp.media.size_bytes), res) if p)
            lines.append(f"`{pos}.` {mark}{pin} {icon} {specs}\n    {insp.label}")

        buttons: list[list[Any]] = []
        if chunk:
            sel_row: list[Any] = []
            for offset in range(len(chunk)):
                abs_idx = start + offset
                pos = offset + 1
                lbl = f"✓ {pos}" if abs_idx in session.selected else f"{pos}"
                sel_row.append(Button.inline(lbl, f"ui:lk:t:{token}:{abs_idx}".encode()))
                if len(sel_row) == 3:
                    buttons.append(sel_row)
                    sel_row = []
            if sel_row:
                buttons.append(sel_row)

        targeted_n = sum(1 for it in session.items if it.directly_targeted)
        ctrl_row: list[Any] = [Button.inline(f"☑️ 全选({total})", f"ui:lk:all:{token}".encode())]
        if 0 < targeted_n < total:
            ctrl_row.append(Button.inline(f"🎯 仅原链({targeted_n})", f"ui:lk:tgt:{token}".encode()))
        ctrl_row.append(Button.inline("✕ 清空", f"ui:lk:clr:{token}".encode()))
        if session.preview_msg_ids:
            ctrl_row.append(Button.inline("🗑 收起预览", f"ui:lk:dpre:{token}".encode()))
        else:
            ctrl_row.append(Button.inline("🖼 预览图", f"ui:lk:pre:{token}".encode()))
        buttons.append(ctrl_row)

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
                row_a.append(Button.inline(f"☁️ 仅存网盘 ({sel_count})", f"ui:lk:go:{token}:arc".encode()))
            row_a.append(
                Button.inline(
                    f"📤 发频道+存盘 ({sel_count})" if self._archive_enabled else f"📤 发布 ({sel_count})",
                    f"ui:lk:go:{token}:pub".encode(),
                )
            )
            buttons.append(row_a)
            buttons.append([Button.inline(f"📥 加入 /begin 草稿 ({sel_count})", f"ui:lk:go:{token}:col".encode())])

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
        session = self._sessions.get(token)
        if session is None:
            return ("卡片已过期，请重发链接", ("⚠️ 该视频挑选卡片已过期，请重新发送链接。", []), False)

        if act == "t" and len(parts) >= 3:
            idx = int(parts[2])
            if 0 <= idx < len(session.items):
                if idx in session.selected:
                    session.selected.remove(idx)
                    toast = f"已取消（剩 {len(session.selected)} 个）"
                else:
                    session.selected.add(idx)
                    toast = f"✓ 已选（共 {len(session.selected)} 个）"
                return (toast, self.render_session(token), False)
            return ("序号无效", self.render_session(token), False)

        if act == "all":
            session.selected = set(range(len(session.items)))
            return (f"已全选 {len(session.selected)} 个", self.render_session(token), False)

        if act == "tgt":
            session.selected = {i for i, it in enumerate(session.items) if it.directly_targeted}
            return (f"已选原链 {len(session.selected)} 个", self.render_session(token), False)

        if act == "clr":
            session.selected.clear()
            return ("已清空选择", self.render_session(token), False)

        if act == "p" and len(parts) >= 3:
            session.page = int(parts[2])
            return ("", self.render_session(token), False)

        if act == "pre":
            await event.answer("🖼 正在拉取本页视频缩略图…")
            await self._send_page_previews(chat_id, session)
            return ("", self.render_session(token), True)

        if act == "dpre":
            await self._cleanup_previews(chat_id, session)
            return ("已收起预览图", self.render_session(token), False)

        if act == "go" and len(parts) >= 3:
            mode = parts[2]
            if not session.selected:
                return ("请先勾选至少 1 个视频", self.render_session(token), False)
            await event.answer("🚀 正在提交所选视频…")
            chosen = [session.items[i].media for i in sorted(session.selected) if 0 <= i < len(session.items)]
            await self._cleanup_previews(chat_id, session)
            self._sessions.pop(token, None)
            if self._submit_handler is not None:
                summary = await self._submit_handler(chat_id, sender_id, chosen, mode)
            else:
                summary = f"✅ 已选择 {len(chosen)} 个媒体。"
            return ("", (summary, []), True)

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
            self._sessions.pop(token, None)
            return ("", await self._pick.render_picker(sender_id, source_index=src_idx, page=0), True)

        if act == "bk":
            await event.answer("正在返回列表…")
            await self._cleanup_previews(chat_id, session)
            src_idx = session.back_source_index or 0
            b_page = session.back_page
            self._sessions.pop(token, None)
            return ("", await self._pick.render_picker(sender_id, source_index=src_idx, page=b_page), True)

        if act == "cls":
            await self._cleanup_previews(chat_id, session)
            self._sessions.pop(token, None)
            return ("已关闭", ("已关闭本次视频挑选卡片。", []), False)

        return ("未识别的操作", None, False)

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
