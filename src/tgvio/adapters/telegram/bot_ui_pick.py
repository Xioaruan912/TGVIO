"""Apple-inspired Telegram Bot UI for restricted-channel picking & source setup.

Design principles applied from Apple Human Interface Guidelines:
- Clarity & Restraint: compact 6-item viewport, scannable metadata rows, zero clutter.
- Spatial Consistency: consistent breadcrumb header + anchored bottom back/home row.
- Progressive Disclosure: submit/merge/ad actions surface dynamically once items are picked.
- Instant Feedback: every callback edits the card in-place with an immediate answer toast.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from telethon import Button

from tgvio.adapters.telegram.source_runtime import SourceCoordinator, SourceLoginError

_PICK_PAGE_SIZE = 6
_DIALOG_PAGE_SIZE = 8


def fmt_bytes(value: int | None) -> str:
    if not value or value <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(value)
    idx = 0
    while size >= 1024 and idx < len(units) - 1:
        size /= 1024.0
        idx += 1
    return f"{size:.0f} {units[idx]}" if size >= 10 or idx == 0 else f"{size:.1f} {units[idx]}"


def fmt_duration(seconds: float | None) -> str:
    if not seconds or seconds <= 0:
        return ""
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _short(text: str, limit: int = 24) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


@dataclass
class _PickSession:
    source_index: int = 0
    page: int = 0
    mode: str = "video"  # video | new | all
    hide_ads: bool = True
    merge: bool = False
    selected: dict[int, str] = field(default_factory=dict)  # message_id -> fingerprint
    page_items: list[tuple[int, str]] = field(default_factory=list)


class BotPickUI:
    """In-Bot restricted-channel video picker and personal source account wizard."""

    def __init__(self, source: SourceCoordinator | None, *, archive_enabled: bool = True) -> None:
        self._source = source
        self._archive_enabled = bool(archive_enabled)
        self._sessions: dict[int, _PickSession] = {}
        self._dialogs_cache: dict[int, list[dict[str, object]]] = {}
        self._link_inspector = None

    def bind_link_inspector(self, inspector) -> None:
        self._link_inspector = inspector

    def _state(self, user_id: int) -> _PickSession:
        state = self._sessions.get(user_id)
        if state is None:
            state = _PickSession()
            self._sessions[user_id] = state
        return state

    # -------------------------------------------------------- channel chooser
    def render_channels(self, user_id: int) -> tuple[str, list[list[Any]]]:
        del user_id
        src = self._source
        if src is None:
            return (
                "**TGVIO · 频道挑选**\n\n未配置个人来源会话（`TGVIO_SOURCE_SESSION`）。",
                [[Button.inline("‹ 返回控制台", b"ui:home")]],
            )
        if not src.active:
            return (
                "**TGVIO · 禁转与来源频道**\n\n"
                "尚未登录个人 Telegram 账号。\n"
                "登录后即可直接识别并下载 **禁止转发（受限）频道** 中的原始视频。",
                [
                    [Button.inline("📱 立即登录个人账号", b"ui:src:login")],
                    [Button.inline("‹ 返回控制台", b"ui:home")],
                ],
            )
        sources = src.sources()
        if not sources:
            return (
                "**TGVIO · 禁转与来源频道**\n\n"
                f"账号状态：{src.status_line()}\n"
                "白名单为空，点击下方按钮从你已加入的频道一键勾选（禁转频道会自动置顶）。",
                [
                    [Button.inline("➕ 从已加入频道选择", b"ui:src:dl:0")],
                    [Button.inline("⌨️ 手动输入频道 ID", b"ui:src:add")],
                    [Button.inline("‹ 返回控制台", b"ui:home")],
                ],
            )
        # Put restricted (noforwards) channels first for instant access.
        ordered = sorted(sources, key=lambda item: (not bool(item.get("restricted")), int(item["index"])))
        restricted_count = sum(1 for item in ordered if item.get("restricted"))
        lines = [
            "**TGVIO · 禁转与来源频道**",
            f"共 {len(ordered)} 个频道（其中 🔒 禁转 {restricted_count} 个）· 点选即可浏览视频：",
        ]
        buttons: list[list[Any]] = []
        row: list[Any] = []
        for entry in ordered[:16]:
            idx = int(entry["index"])
            title = _short(str(entry.get("title") or entry.get("label") or f"频道 #{idx + 1}"), 16)
            prefix = "🔒 " if entry.get("restricted") else "📺 "
            row.append(Button.inline(f"{prefix}{title}", f"ui:pk:o:{idx}".encode()))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        buttons.append(
            [
                Button.inline("➕ 管理频道", b"ui:src"),
                Button.inline("‹ 控制台", b"ui:home"),
            ]
        )
        return ("\n".join(lines), buttons)

    # ------------------------------------------------------------- video list
    async def render_picker(
        self,
        user_id: int,
        *,
        source_index: int | None = None,
        page: int | None = None,
        refresh: bool = False,
    ) -> tuple[str, list[list[Any]]]:
        src = self._source
        if src is None or not src.active:
            return self.render_channels(user_id)
        state = self._state(user_id)
        if source_index is not None and source_index != state.source_index:
            state.source_index = int(source_index)
            state.page = 0
            state.selected.clear()
        if page is not None:
            state.page = max(0, int(page))

        sources = src.sources()
        meta = next((item for item in sources if int(item["index"]) == state.source_index), None)
        if meta is None:
            return self.render_channels(user_id)

        videos_only = state.mode == "video"
        raw_items, has_more, label = await src.list_media(
            state.source_index,
            page=state.page,
            page_size=_PICK_PAGE_SIZE,
            refresh=refresh,
            videos_only=videos_only,
        )
        visible = [
            item
            for item in raw_items
            if (not state.hide_ads or not item.is_ad)
            and (state.mode != "new" or not item.already_submitted)
        ]
        state.page_items = [(int(item.message_id), str(item.fingerprint or "")) for item in visible]

        title = _short(str(meta.get("title") or label or f"频道 #{state.source_index + 1}"), 24)
        lock = " 🔒" if meta.get("restricted") else ""
        mode_name = {"video": "仅视频", "new": "未采集", "all": "全部"}[state.mode]
        lines = [
            f"**{title}{lock}** · 第 {state.page + 1} 页",
            f"筛选：{mode_name} · 防广告：{'开' if state.hide_ads else '关'}"
            + (f" · 已选 **{len(state.selected)}** 项" if state.selected else ""),
            "──────────────────",
        ]
        if not visible:
            lines.append("当前页没有符合条件的视频，可切换筛选或翻页查看。")
        else:
            for pos, item in enumerate(visible, start=1):
                picked = int(item.message_id) in state.selected
                mark = "✓" if picked else "○"
                icon = "💬🎬" if (getattr(item, "comment_count", 0) > 0 and item.has_video) else ("🎬" if item.has_video else "🖼")
                dur = fmt_duration(item.duration_seconds)
                res = f"{item.height}p" if item.height else ""
                if getattr(item, "comment_count", 0) > 0 and item.video_count > 0:
                    count_tag = f"评论{item.video_count}视频"
                elif item.video_count > 1:
                    count_tag = f"{item.video_count}视频"
                elif item.item_count > 1:
                    count_tag = f"{item.item_count}项"
                else:
                    count_tag = ""
                specs = " · ".join(part for part in (dur, fmt_bytes(item.size_bytes), res, count_tag) if part)
                cap = _short(item.caption or f"消息 #{item.message_id}", 26)
                flags = []
                if item.already_submitted:
                    flags.append("✓已采")
                if item.is_ad:
                    flags.append("广告")
                suffix = f" `{' '.join(flags)}`" if flags else ""
                lines.append(f"`{pos}.` {mark} {icon} {specs}\n    {cap}{suffix}")

        buttons: list[list[Any]] = []
        # Segmented filter control (Apple style)
        buttons.append(
            [
                Button.inline(("● " if state.mode == "video" else "○ ") + "仅视频", b"ui:pk:f:video"),
                Button.inline(("● " if state.mode == "new" else "○ ") + "未采集", b"ui:pk:f:new"),
                Button.inline(("● " if state.mode == "all" else "○ ") + "全部", b"ui:pk:f:all"),
            ]
        )
        # Compact 3-per-row selection grid
        if visible:
            sel_row: list[Any] = []
            for pos, item in enumerate(visible, start=1):
                mid = int(item.message_id)
                label_btn = f"✓ {pos}" if mid in state.selected else f"{pos}"
                sel_row.append(Button.inline(label_btn, f"ui:pk:t:{pos - 1}".encode()))
                if len(sel_row) == 3:
                    buttons.append(sel_row)
                    sel_row = []
            if sel_row:
                buttons.append(sel_row)
            if self._link_inspector is not None:
                drill_row: list[Any] = []
                for pos, item in enumerate(visible, start=1):
                    if item.item_count > 1 or getattr(item, "comment_count", 0) > 0:
                        drill_row.append(Button.inline(f"📂 挑#{pos}单集", f"ui:pk:in:{pos - 1}".encode()))
                        if len(drill_row) == 3:
                            buttons.append(drill_row)
                            drill_row = []
                if drill_row:
                    buttons.append(drill_row)

        # Progressive disclosure action dock
        if state.selected:
            n = len(state.selected)
            primary: list[Any] = []
            if self._archive_enabled:
                primary.append(Button.inline(f"☁️ 仅存网盘 ({n})", b"ui:pk:go:arc"))
            primary.append(Button.inline(f"📤 发频道+网盘 ({n})" if self._archive_enabled else f"📤 发布 ({n})", b"ui:pk:go:pub"))
            buttons.append(primary)
            buttons.append(
                [
                    Button.inline(f"🔗 合并: {'开' if state.merge else '关'}", b"ui:pk:mrg"),
                    Button.inline("🚫 标广告", b"ui:pk:ad"),
                    Button.inline("✕ 清空", b"ui:pk:clr"),
                ]
            )
        else:
            buttons.append(
                [
                    Button.inline("☑️ 全选本页", b"ui:pk:all"),
                    Button.inline(f"🚫 过滤广告: {'开' if state.hide_ads else '关'}", b"ui:pk:had"),
                ]
            )

        # Pagination + spatial return anchor
        nav: list[Any] = []
        if state.page > 0:
            nav.append(Button.inline("‹ 上一页", f"ui:pk:p:{state.page - 1}".encode()))
        nav.append(Button.inline("↻ 刷新", b"ui:pk:ref"))
        if has_more:
            nav.append(Button.inline("下一页 ›", f"ui:pk:p:{state.page + 1}".encode()))
        buttons.append(nav)
        buttons.append(
            [
                Button.inline("‹ 切换频道", b"ui:pk"),
                Button.inline("⌂ 控制台", b"ui:home"),
            ]
        )
        return ("\n".join(lines), buttons)

    async def handle_pick_action(
        self,
        user_id: int,
        parts: list[str],
        *,
        chat_id: int = 0,
    ) -> tuple[str, tuple[str, list[list[Any]]]]:
        """Process ``ui:pk:*`` callbacks. Returns ``(toast, (text, buttons))``."""

        state = self._state(user_id)
        if not parts:
            return ("", self.render_channels(user_id))
        action = parts[0]
        if action == "o" and len(parts) >= 2:
            return ("已切换频道", await self.render_picker(user_id, source_index=int(parts[1]), page=0))
        if action == "p" and len(parts) >= 2:
            return ("", await self.render_picker(user_id, page=int(parts[1])))
        if action == "ref":
            return ("已刷新列表", await self.render_picker(user_id, refresh=True))
        if action == "f" and len(parts) >= 2 and parts[1] in {"video", "new", "all"}:
            state.mode = parts[1]
            state.page = 0
            return ("已切换筛选", await self.render_picker(user_id))
        if action == "had":
            state.hide_ads = not state.hide_ads
            return ("已切换广告过滤", await self.render_picker(user_id))
        if action == "mrg":
            state.merge = not state.merge
            return (f"合并提交：{'开' if state.merge else '关'}", await self.render_picker(user_id))
        if action == "clr":
            state.selected.clear()
            return ("已清空选择", await self.render_picker(user_id))
        if action == "all":
            for mid, fp in state.page_items:
                state.selected[mid] = fp
            return (f"已选 {len(state.selected)} 项", await self.render_picker(user_id))
        if action == "t" and len(parts) >= 2:
            idx = int(parts[1])
            if 0 <= idx < len(state.page_items):
                mid, fp = state.page_items[idx]
                if mid in state.selected:
                    state.selected.pop(mid, None)
                    toast = f"已取消（剩 {len(state.selected)} 项）"
                else:
                    state.selected[mid] = fp
                    toast = f"✓ 已选（共 {len(state.selected)} 项）"
                return (toast, await self.render_picker(user_id))
            return ("条目已过期，请刷新", await self.render_picker(user_id, refresh=True))
        if action == "ad":
            if self._source is None or not state.selected:
                return ("请先选择条目", await self.render_picker(user_id))
            count = 0
            for fp in list(state.selected.values()):
                if fp:
                    await self._source.remember_ad(state.source_index, fp)
                    count += 1
            state.selected.clear()
            return (f"已将 {count} 项标记为广告", await self.render_picker(user_id, refresh=True))
        if action == "in" and len(parts) >= 2 and self._link_inspector is not None:
            idx = int(parts[1])
            if 0 <= idx < len(state.page_items):
                mid, _fp = state.page_items[idx]
                return (
                    "已展开视频明细",
                    await self._link_inspector.open_post_view(
                        chat_id or user_id,
                        user_id,
                        state.source_index,
                        mid,
                        back_page=state.page,
                    ),
                )
            return ("条目已过期，请刷新", await self.render_picker(user_id, refresh=True))
        if action == "go" and len(parts) >= 2:
            return await self._submit_selection(user_id, archive_only=(parts[1] == "arc"))
        return ("", self.render_channels(user_id))

    async def _submit_selection(self, user_id: int, *, archive_only: bool) -> tuple[str, tuple[str, list[list[Any]]]]:
        src = self._source
        state = self._state(user_id)
        if src is None or not src.active or not state.selected:
            return ("请先选择要采集的视频", await self.render_picker(user_id))
        chosen = list(state.selected.items())
        options = {"archive_only": True} if archive_only else None
        jobs_created = 0
        failed = 0
        if state.merge and len(chosen) > 1:
            rows = [(state.source_index, mid) for mid, _fp in chosen]
            fps = [fp for _mid, fp in chosen]
            items, _label, row_failed, accepted, _skipped = await src.grab_selection(
                rows, fingerprints=fps, options=options
            )
            failed = row_failed
            jobs_created = 1 if accepted > 0 else 0
            del items
        else:
            for mid, fp in chosen:
                items, _label, accepted, _skipped = await src.grab_message(
                    state.source_index, mid, fingerprint=fp, options=options
                )
                if accepted > 0:
                    jobs_created += 1
                elif items == 0:
                    failed += 1
        state.selected.clear()
        mode_text = "仅存网盘" if archive_only else "发频道+存网盘"
        if jobs_created:
            toast = f"✅ 已提交 {jobs_created} 个{mode_text}任务" + (f"（{failed} 项失败）" if failed else "")
        else:
            toast = "没有新增任务（可能已提交过）"
        return (toast, await self.render_picker(user_id, refresh=True))

    # ---------------------------------------------- source account & dialogs
    def render_source_home(self, user_id: int) -> tuple[str, list[list[Any]]]:
        del user_id
        src = self._source
        if src is None:
            return (
                "**TGVIO · 个人来源账号**\n\n未启用来源账号配置。",
                [[Button.inline("‹ 返回控制台", b"ui:home")]],
            )
        wl = src.whitelist()
        lines = [
            "**TGVIO · 个人来源账号**",
            f"状态：{src.status_line()}",
            f"已配置频道：{len(wl)} 个",
        ]
        if wl:
            lines.append("──────────────────")
            for idx, entry in enumerate(wl[:10], start=1):
                lines.append(f"`{idx}.` `{entry}`")
            if len(wl) > 10:
                lines.append(f"… 共 {len(wl)} 个")
        buttons: list[list[Any]] = []
        if not src.active:
            buttons.append([Button.inline("📱 登录个人账号", b"ui:src:login")])
            if src.awaiting:
                buttons.append([Button.inline("✕ 取消当前登录", b"ui:src:cancel")])
        else:
            buttons.append(
                [
                    Button.inline("➕ 从已加入频道选择", b"ui:src:dl:0"),
                    Button.inline("⌨️ 输入频道 ID", b"ui:src:add"),
                ]
            )
            buttons.append(
                [
                    Button.inline("🎬 去挑选视频", b"ui:pk"),
                    Button.inline("🚪 退出登录", b"ui:src:logout"),
                ]
            )
        buttons.append([Button.inline("‹ 返回控制台", b"ui:home")])
        return ("\n".join(lines), buttons)

    async def render_dialogs(self, user_id: int, page: int = 0, *, refresh: bool = False) -> tuple[str, list[list[Any]]]:
        src = self._source
        if src is None or not src.active:
            return self.render_source_home(user_id)
        if refresh or user_id not in self._dialogs_cache:
            dialogs = await src.dialogs(limit=300)
            dialogs.sort(key=lambda item: (not bool(item.get("restricted")), str(item.get("title") or "").lower()))
            self._dialogs_cache[user_id] = dialogs
        dialogs = self._dialogs_cache[user_id]
        wl = set(src.whitelist())
        start = max(0, int(page)) * _DIALOG_PAGE_SIZE
        chunk = dialogs[start : start + _DIALOG_PAGE_SIZE]
        restricted_total = sum(1 for item in dialogs if item.get("restricted"))
        lines = [
            f"**TGVIO · 已加入频道** · 第 {page + 1} 页",
            f"共发现 {len(dialogs)} 个频道/群（🔒 禁转 {restricted_total} 个，已自动置顶）",
            "点击任意频道一键加入或移出白名单：",
        ]
        buttons: list[list[Any]] = []
        for offset, item in enumerate(chunk):
            abs_idx = start + offset
            cid = str(item["id"])
            uname = f"@{item['username']}" if item.get("username") else ""
            listed = cid in wl or (bool(uname) and uname in wl)
            mark = "✓ " if listed else "○ "
            lock = "🔒 " if item.get("restricted") else ""
            title = _short(str(item.get("title") or cid), 22)
            buttons.append([Button.inline(f"{mark}{lock}{title}", f"ui:src:tg:{abs_idx}:{page}".encode())])
        nav: list[Any] = []
        if page > 0:
            nav.append(Button.inline("‹ 上一页", f"ui:src:dl:{page - 1}".encode()))
        nav.append(Button.inline("↻ 刷新", b"ui:src:dlr"))
        if start + _DIALOG_PAGE_SIZE < len(dialogs):
            nav.append(Button.inline("下一页 ›", f"ui:src:dl:{page + 1}".encode()))
        buttons.append(nav)
        buttons.append(
            [
                Button.inline("🎬 去挑选视频", b"ui:pk"),
                Button.inline("‹ 来源管理", b"ui:src"),
            ]
        )
        return ("\n".join(lines), buttons)

    async def handle_source_action(self, user_id: int, parts: list[str]) -> tuple[str, tuple[str, list[list[Any]]]]:
        src = self._source
        if src is None:
            return ("未启用个人来源", self.render_source_home(user_id))
        if not parts:
            return ("", self.render_source_home(user_id))
        action = parts[0]
        if action == "login":
            src.set_awaiting("phone")
            return (
                "请直接发送你的手机号",
                (
                    "**TGVIO · 登录个人账号**\n\n"
                    "请直接发送带区号的手机号（例如 `+8613800138000`）。\n"
                    "登录后你的 session 仅保存在服务器本地，用于读取禁转频道视频。",
                    [[Button.inline("✕ 取消登录", b"ui:src:cancel")]],
                ),
            )
        if action == "add":
            src.set_awaiting("add_chat")
            return (
                "请发送 @频道名 或 -100 ID",
                (
                    "**TGVIO · 手动添加来源频道**\n\n"
                    "请直接发送频道用户名（如 `@channel`）或私密频道 ID（如 `-1001234567890`）。",
                    [[Button.inline("✕ 取消", b"ui:src:cancel")]],
                ),
            )
        if action == "cancel":
            src.set_awaiting(None)
            return ("已取消", self.render_source_home(user_id))
        if action == "logout":
            msg = await src.logout()
            self._dialogs_cache.pop(user_id, None)
            return (msg, self.render_source_home(user_id))
        if action == "dl" and len(parts) >= 2:
            try:
                return ("", await self.render_dialogs(user_id, int(parts[1])))
            except SourceLoginError as exc:
                return (str(exc), self.render_source_home(user_id))
        if action == "dlr":
            try:
                return ("已刷新频道列表", await self.render_dialogs(user_id, 0, refresh=True))
            except SourceLoginError as exc:
                return (str(exc), self.render_source_home(user_id))
        if action == "tg" and len(parts) >= 3:
            abs_idx = int(parts[1])
            page = int(parts[2])
            dialogs = self._dialogs_cache.get(user_id) or []
            if not 0 <= abs_idx < len(dialogs):
                return ("列表已刷新", await self.render_dialogs(user_id, 0, refresh=True))
            entry = dialogs[abs_idx]
            cid = str(entry["id"])
            uname = f"@{entry['username']}" if entry.get("username") else ""
            wl = src.whitelist()
            try:
                if cid in wl:
                    toast = await src.remove_chat(wl.index(cid))
                elif uname and uname in wl:
                    toast = await src.remove_chat(wl.index(uname))
                else:
                    toast = await src.add_chat(uname or cid)
            except SourceLoginError as exc:
                toast = str(exc)
            return (toast, await self.render_dialogs(user_id, page))
        return ("", self.render_source_home(user_id))

    async def handle_pending_text(self, text: str) -> str | None:
        """Consume plain-text input when awaiting login phone/code/2FA or chat ID."""

        src = self._source
        if src is None or not src.awaiting:
            return None
        phase = src.awaiting
        try:
            if phase == "phone":
                return await src.request_code(text)
            if phase == "code":
                return await src.submit_code(text)
            if phase == "password":
                return await src.submit_password(text)
            if phase == "add_chat":
                src.set_awaiting(None)
                return await src.add_chat(text)
        except SourceLoginError as exc:
            return f"⚠️ {exc}"
        return None
