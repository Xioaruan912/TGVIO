"""Apple-inspired Control Center & interactive button router for TGVIO Bot.

Translates Apple's interaction design foundations (instant feedback, restraint,
clear visual hierarchy, spatial consistency, forgiving controls) directly into
Telegram ReplyKeyboard + in-place InlineKeyboard cards.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from telethon import Button, events
from telethon.errors import MessageNotModifiedError

from tgvio.adapters.telegram.bot_ui_douyin import BotDouyinUI
from tgvio.adapters.telegram.bot_ui_links import BotLinkInspectUI
from tgvio.adapters.telegram.bot_ui_openlist import BotOpenListUI
from tgvio.adapters.telegram.bot_ui_pick import BotPickUI, fmt_bytes, fmt_duration
from tgvio.adapters.telegram.live_progress import LiveJobTracker, compact_job_status
from tgvio.adapters.telegram.source_runtime import SourceCoordinator, SourceLoginError
from tgvio.application.bot_control import BotControlError, BotControlService
from tgvio.application.intake import IncomingMedia
from tgvio.application.link_drafts import LinkDraftStore, LinkSubmitResult
from tgvio.domain.progress import describe_progress_phase, format_progress_bar, format_transfer_line, progress_percent
from tgvio.observability import log_event

_ACTIVE_STATES = (
    "received",
    "downloading",
    "downloaded",
    "analyzing",
    "analyzed",
    "planned",
    "publishing",
)
_SPOILER_LABELS = {
    "source": "跟随原消息",
    "always_spoiler": "始终遮罩",
    "always_normal": "不遮罩",
}

BTN_BEGIN = "📥 开始收集"
BTN_END = "✅ 结束收集"
BTN_FIND = "🔍 搜片 / 115"
BTN_PICK = "🔒 禁转挑选"
BTN_JOBS = "📋 任务进度"
BTN_HOME = "⚙️ 控制台"


def reply_keyboard(*, collecting: bool = False) -> list[list[Any]]:
    """Compact 4-key thumb-reachable Apple dock at the bottom of Telegram chat."""

    first = Button.text(BTN_END if collecting else BTN_BEGIN, resize=True)
    return [
        [first, Button.text(BTN_FIND, resize=True)],
        [Button.text(BTN_PICK, resize=True), Button.text(BTN_HOME, resize=True)],
    ]


def collection_inline_buttons(*, archive_enabled: bool = True) -> list[list[Any]]:
    """Contextual inline action dock attached directly to the live /begin status card."""

    top: list[Any] = [Button.inline("📤 发频道+网盘" if archive_enabled else "📤 合并发布", b"ui:col:pub")]
    if archive_enabled:
        top.append(Button.inline("☁️ 仅存网盘", b"ui:col:arc"))
    return [
        top,
        [
            Button.inline("↩️ 撤回上一条", b"ui:col:undo"),
            Button.inline("🗑 取消清空", b"ui:col:can"),
        ],
    ]


class BotUIRouter:
    """Owns all interactive button views and callback routing for the Bot."""

    def __init__(
        self,
        client,
        control: BotControlService,
        *,
        allowed_users: tuple[int, ...],
        source: SourceCoordinator | None = None,
        douyin: BotDouyinUI | None = None,
        openlist: BotOpenListUI | None = None,
        live_tracker: LiveJobTracker | None = None,
        draft_summary: Callable[[int, int], tuple[bool, int, int]] | None = None,
        on_collection_action: Callable[[int, int, str], Awaitable[str]] | None = None,
        stealth_fn: Callable[[], bool] | None = None,
    ) -> None:
        self._client = client
        self._control = control
        self._allowed = {int(uid) for uid in allowed_users}
        self._source = source
        self._douyin = douyin
        self._openlist = openlist
        self._live_tracker = live_tracker
        self._draft_summary = draft_summary
        self._on_collection_action = on_collection_action
        self._stealth_fn = stealth_fn
        self._quick_media_handler: Callable[[int, int, str, str], Awaitable[tuple[str, tuple[str, list[list[Any]]] | None]]] | None = None
        self._pick = BotPickUI(source, archive_enabled=control.archive_enabled)
        self._links = BotLinkInspectUI(client, source, self._pick, archive_enabled=control.archive_enabled)
        self._pick.bind_link_inspector(self._links)
        self._log = logging.getLogger("tgvio.telegram.ui")

    def _mask_private_path(self, raw_path: str) -> str:
        text = str(raw_path or "")
        if self._stealth_fn is not None and self._stealth_fn() and "yello" in text.lower():
            if "短视频" in text:
                return "/@space/短视频"
            return "/@space/扩展库"
        return text

    def bind_quick_media_handler(
        self,
        handler: Callable[[int, int, str, str], Awaitable[tuple[str, tuple[str, list[list[Any]]] | None]]],
    ) -> None:
        self._quick_media_handler = handler

    def bind_link_submit_handler(
        self,
        handler: Callable[[int, int, list[IncomingMedia], str], Awaitable[LinkSubmitResult]],
    ) -> None:
        self._links.bind_submit_handler(handler)

    def bind_link_draft_store(self, store: LinkDraftStore) -> None:
        self._links.bind_draft_store(store)

    async def resume_link_draft(self, chat_id: int, sender_id: int) -> None:
        if self._authorized(sender_id):
            await self._links.resume_latest(chat_id, sender_id)

    async def open_link_inspector(self, chat_id: int, sender_id: int, text: str, *, existing_message=None) -> bool:
        return await self._links.open_from_links(chat_id, sender_id, text, existing_message=existing_message)

    async def open_channel_browser(self, chat_id: int, sender_id: int, channel_ref: str) -> None:
        if self._source is None or not self._source.active:
            await self._client.send_message(chat_id, "⚠️ 请先在 `/pick` 中登录个人来源账号后再浏览频道视频。", link_preview=False)
            return
        probing = await self._client.send_message(chat_id, f"📺 正在加载频道 `{channel_ref}` 的视频列表…", link_preview=False)
        try:
            src_idx = await self._source.ensure_chat_and_index(channel_ref)
            text, buttons = await self._pick.render_picker(sender_id, source_index=src_idx, page=0)
        except SourceLoginError as exc:
            text, buttons = (f"⚠️ 无法打开频道 `{channel_ref}`：{exc}", None)
        clean_btns = buttons if buttons else None
        try:
            await self._client.edit_message(chat_id, getattr(probing, "id", probing), text, buttons=clean_btns, link_preview=False)
        except Exception:  # noqa: BLE001
            await self._client.send_message(chat_id, text, buttons=clean_btns, link_preview=False)

    @property
    def douyin(self) -> BotDouyinUI | None:
        return self._douyin

    @property
    def openlist(self) -> BotOpenListUI | None:
        return self._openlist

    @property
    def live_tracker(self) -> LiveJobTracker | None:
        return self._live_tracker

    async def send_openlist_hub(self, chat_id: int) -> None:
        if self._openlist is None:
            await self._client.send_message(
                chat_id,
                "PPEEopenlist 接口未配置（请在 .env 配置 TGVIO_OPENLIST_URL 或 WebDAV 凭据）。",
                link_preview=False,
            )
            return
        await self._openlist.send_hub(chat_id)

    async def handle_cloud_links(self, chat_id: int, text: str) -> bool:
        if self._openlist is None:
            await self._client.send_message(
                chat_id,
                "⚠️ 检测到 115 分享或磁力链接，但尚未连接 PPEEopenlist 接口（请检查 WebDAV/OpenList 配置）。",
                link_preview=False,
            )
            return True
        return await self._openlist.handle_cloud_links(chat_id, text)

    async def search_openlist(self, chat_id: int, query: str) -> None:
        if self._openlist is None:
            await self._client.send_message(chat_id, "PPEEopenlist 站内找资源未启用。", link_preview=False)
            return
        await self._openlist.search_and_reply(chat_id, query)

    async def search_adult_openlist(self, chat_id: int, query: str) -> None:
        if self._openlist is None:
            await self._client.send_message(chat_id, "PPEEopenlist 私密磁力检索未启用。", link_preview=False)
            return
        await self._openlist.search_adult_and_reply(chat_id, query)

    async def open_doctor_openlist(self, chat_id: int) -> None:
        if self._openlist is None:
            await self._client.send_message(chat_id, "PPEEopenlist 片库体检未启用。", link_preview=False)
            return
        await self._openlist.open_doctor(chat_id)

    async def handle_smart_text(self, chat_id: int, text: str) -> bool:
        if self._openlist is None:
            return False
        return await self._openlist.handle_smart_text(chat_id, text)

    async def offer_quick_media(
        self,
        chat_id: int,
        token: str,
        count: int,
        *,
        thread_count: int = 0,
        existing_message=None,
    ) -> None:
        if thread_count > 0:
            text = (
                "**💬 识别到评论区多视频合集**\n"
                "──────────────────\n"
                f"当前链接含 **{count}** 个媒体，同帖评论区共有 **{thread_count}** 个同源媒体。\n"
                "无需先输入 `/begin`，直接选择抓取范围："
            )
            buttons = [
                [
                    Button.inline(f"📤 整楼 ({thread_count}) · 发频道+存盘", f"ui:qm:tpub:{token}".encode()),
                    Button.inline(f"☁️ 整楼 ({thread_count}) · 仅存网盘", f"ui:qm:tarc:{token}".encode()),
                ],
                [
                    Button.inline(f"🎯 仅本条 ({count}) · 发频道+存盘", f"ui:qm:pub:{token}".encode()),
                    Button.inline(f"☁️ 仅本条 ({count}) · 仅存网盘", f"ui:qm:arc:{token}".encode()),
                ],
                [
                    Button.inline("📥 整楼转入 /begin", f"ui:qm:tcol:{token}".encode()),
                    Button.inline("✕ 忽略", f"ui:qm:ign:{token}".encode()),
                ],
            ]
        else:
            label = f"收到 **{count}** 个媒体文件" if count > 1 else "收到 **1** 个媒体文件"
            text = (
                f"**📥 {label}**\n"
                "──────────────────\n"
                "无需先输入 `/begin`，直接选择本次处理方式："
            )
            buttons = [
                [
                    Button.inline("📤 发频道+存短视频", f"ui:qm:pub:{token}".encode()),
                    Button.inline("☁️ 仅存短视频", f"ui:qm:arc:{token}".encode()),
                ],
                [
                    Button.inline("📥 转入 /begin 收集", f"ui:qm:col:{token}".encode()),
                    Button.inline("✕ 忽略", f"ui:qm:ign:{token}".encode()),
                ],
            ]
        if existing_message is not None and hasattr(self._client, "edit_message"):
            try:
                await self._client.edit_message(
                    chat_id,
                    getattr(existing_message, "id", existing_message),
                    text,
                    buttons=buttons,
                    link_preview=False,
                )
                return
            except Exception:  # noqa: BLE001 - fall back to sending a fresh card
                pass
        await self._client.send_message(chat_id, text, buttons=buttons, link_preview=False)

    async def send_douyin_guide(self, chat_id: int) -> None:
        if self._douyin is None:
            await self._client.send_message(chat_id, "抖音解析模块未启用。", link_preview=False)
            return
        text, buttons = self._douyin.render_guide()
        await self._client.send_message(chat_id, text, buttons=buttons, link_preview=False)

    async def analyze_douyin(self, chat_id: int, text: str) -> None:
        if self._douyin is None:
            await self._client.send_message(chat_id, "抖音解析模块未启用。", link_preview=False)
            return
        await self._douyin.analyze_and_reply(chat_id, text)

    def register(self) -> None:
        self._client.add_event_handler(self._on_callback, events.CallbackQuery())

    def _authorized(self, sender_id: int | None) -> bool:
        return sender_id is not None and int(sender_id) in self._allowed

    async def handle_pending_text(self, text: str, *, chat_id: int = 0) -> str | None:
        reply = await self._pick.handle_pending_text(text)
        if reply is not None:
            return reply
        if self._openlist is not None and chat_id and await self._openlist.handle_pending_text(chat_id, text):
            return ""
        return None

    # ------------------------------------------------------------ entry cards
    async def send_home(self, chat_id: int, sender_id: int, *, with_keyboard: bool = True) -> None:
        text, buttons = await self.render_home(chat_id, sender_id)
        if with_keyboard:
            collecting = bool(self._draft_summary and self._draft_summary(chat_id, sender_id)[0])
            await self._client.send_message(
                chat_id,
                "已就绪 — 可直接转发链接或使用下方快捷栏：",
                buttons=reply_keyboard(collecting=collecting),
            )
        await self._client.send_message(chat_id, text, buttons=buttons, link_preview=False)

    async def send_picker(self, chat_id: int, sender_id: int) -> None:
        text, buttons = self._pick.render_channels(sender_id)
        await self._client.send_message(chat_id, text, buttons=buttons, link_preview=False)

    async def send_jobs(self, chat_id: int, filter_key: str = "running") -> None:
        text, buttons = await self.render_jobs(filter_key, 0)
        await self._client.send_message(chat_id, text, buttons=buttons, link_preview=False)

    # ------------------------------------------------------------- renderers
    async def render_home(self, chat_id: int, sender_id: int) -> tuple[str, list[list[Any]]]:
        status = await self._control.status()
        jobs = status["jobs"]
        running = sum(int(jobs.get(k, 0)) for k in _ACTIVE_STATES)
        failed = int(status.get("actionable_failures", jobs.get("failed", 0)))
        succeeded = int(jobs.get("succeeded", 0))
        arc = status["archive"]
        arc_states = arc["states"]
        arc_committed = int(arc_states.get("committed", 0))
        arc_failed = int(arc_states.get("failed", 0))
        cache = status.get("cache")
        cache_text = fmt_bytes(cache["bytes_used"]) if cache else "0 B"
        free_text = fmt_bytes(status.get("disk_free_bytes")) if status.get("disk_free_bytes") else "未知"

        queue_label = "⏸ 已暂停" if status["queue_paused"] else (f"● 运行中（{running}）" if running else "● 空闲就绪")
        title_line = "**PPEEopenlist 助手 · 控制台**" if self._openlist is not None else "**TGVIO 控制台**"
        lines = [
            title_line,
            f"队列：{queue_label} · 已完成 {succeeded}" + (f" · ⚠️ 异常 {failed}" if failed else ""),
        ]
        if self._openlist is not None:
            lines.append(await self._openlist.quick_status_line())
        for active_item in (status.get("active_jobs") or [])[:2]:
            no = active_item.get("number") or "?"
            lines.append(f"进度：`#{no}` {compact_job_status(active_item)}")
        if arc["enabled"]:
            arc_root = self._mask_private_path(arc["root"])
            arc_line = f"网盘：`{arc_root}` · 已备份 {arc_committed}"
            if arc_failed:
                arc_line += f" · ⚠️ 失败 {arc_failed}"
            lines.append(arc_line)
        lines.append(f"磁盘：本地缓存 {cache_text} · 剩余 {free_text}")
        if self._source is not None:
            if self._source.active:
                sources = self._source.sources()
                locked = sum(1 for item in sources if item.get("restricted"))
                lines.append(f"来源：已连接 · {len(sources)} 个频道（🔒 禁转 {locked}）")
            else:
                lines.append("来源：未登录个人号（登录后可抓禁转频道）")
        collecting = False
        if self._draft_summary is not None:
            collecting, media_cnt, cap_cnt = self._draft_summary(chat_id, sender_id)
            if collecting:
                lines.append(f"──────────────────\n📥 **草稿收集中**：已暂存 {media_cnt} 媒体 · {cap_cnt} 文字")

        jobs_badge = f" ({failed}异常)" if failed else (f" ({running})" if running else "")
        jobs_entry = b"ui:jb:failed:0" if failed else b"ui:jb:running:0"
        buttons: list[list[Any]] = []
        if self._openlist is not None:
            buttons.append(
                [
                    Button.inline("☁️ 115 分享 / 磁力入库", b"ui:ol:home"),
                    Button.inline("🔍 站内找资源", b"ui:ol:f:ask"),
                ]
            )
        buttons.extend(
            [
                [
                    Button.inline("🔒 禁转与频道挑选", b"ui:pk"),
                    Button.inline("✅ 结束收集" if collecting else "📥 开始收集", b"ui:col:toggle"),
                ],
                [
                    Button.inline(f"📋 任务队列{jobs_badge}", jobs_entry),
                    Button.inline("👤 来源账号与频道", b"ui:src"),
                ],
                [
                    Button.inline("☁️ 网盘与缓存", b"ui:st"),
                    Button.inline("⚙️ 风格与设置", b"ui:cf"),
                ],
                [
                    Button.inline("🎬 抖音/多平台直下", b"ui:dy:help"),
                    Button.inline("↻ 刷新状态", b"ui:home"),
                ],
            ]
        )
        return ("\n".join(lines), buttons)

    async def render_jobs(self, filter_key: str = "running", page: int = 0) -> tuple[str, list[list[Any]]]:
        data = await self._control.jobs(filter_key, page, page_size=6)
        items = data["items"]
        lines = [
            f"**TGVIO · 任务队列**（第 {data['page'] + 1}/{max(1, data['pages'])} 页 · 共 {data['total']}）",
            "──────────────────",
        ]
        if not items:
            empty = {
                "running": "当前没有进行中的任务。",
                "failed": "当前没有待处理的异常任务，队列与网盘状态正常。",
                "completed": "今日暂无已完成记录，可切「历史」查看过往任务。",
                "history": "暂无历史任务记录。",
            }.get(filter_key, "暂无任务记录。")
            lines.append(empty)
        else:
            for item in items:
                no = item["number"] or "?"
                badge = compact_job_status(item)
                title = (item.get("title") or "").strip()[:24]
                media = item["media"]
                summary = f"{media['video']}视频" if media["video"] else f"{media['photo']}图"
                lines.append(
                    f"`#{no}` **{badge}** · {summary} · {fmt_bytes(item['size_bytes'])}"
                    + (f"\n    {title}" if title else "")
                )

        buttons: list[list[Any]] = [
            [
                Button.inline(("● " if filter_key == "running" else "○ ") + "进行中", b"ui:jb:running:0"),
                Button.inline(("● " if filter_key == "failed" else "○ ") + "异常", b"ui:jb:failed:0"),
                Button.inline(("● " if filter_key == "completed" else "○ ") + "已完成", b"ui:jb:completed:0"),
                Button.inline(("● " if filter_key == "history" else "○ ") + "历史", b"ui:jb:history:0"),
            ]
        ]
        if filter_key == "failed" and data["total"] > 0:
            buttons.append([Button.inline(f"🔄 一键全部重试 ({data['total']})", b"ui:jra")])
        row: list[Any] = []
        for item in items:
            no = item["number"] or "?"
            row.append(Button.inline(f"#{no} 详情", f"ui:jd:{item['id']}".encode()))
            if len(row) == 3:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        nav: list[Any] = []
        if data["page"] > 0:
            nav.append(Button.inline("‹ 上一页", f"ui:jb:{filter_key}:{data['page'] - 1}".encode()))
        nav.append(Button.inline("↻ 刷新", f"ui:jb:{filter_key}:{data['page']}".encode()))
        if data["page"] + 1 < data["pages"]:
            nav.append(Button.inline("下一页 ›", f"ui:jb:{filter_key}:{data['page'] + 1}".encode()))
        buttons.append(nav)
        buttons.append([Button.inline("‹ 返回控制台", b"ui:home")])
        return ("\n".join(lines), buttons)

    async def render_job_detail(self, job_id: str) -> tuple[str, list[list[Any]]]:
        job = await self._control.job(job_id)
        no = job["number"] or "?"
        lines = [
            f"**任务 #{no}** · {job['state_label']}" + (" · 仅存网盘" if job["archive_only"] else ""),
            "──────────────────",
        ]
        if job.get("title"):
            lines.append(f"标题：{job['title']}")
        prog = job.get("progress")
        if prog and job["state"] not in {"succeeded", "failed", "cancelled"} and not job.get("held"):
            phase = str(prog.get("phase") or "")
            detail = prog.get("detail_code")
            if phase == "downloading":
                lines.append(
                    format_transfer_line(
                        "⬇️", "下载中", prog.get("current"), prog.get("total"),
                        item_index=prog.get("item_index"), item_total=prog.get("item_total"),
                    )
                )
            elif phase == "publishing" and detail == "uploading":
                lines.append(
                    format_transfer_line(
                        "⬆️", "上传频道中", prog.get("current"), prog.get("total"),
                        item_index=prog.get("item_index"), item_total=prog.get("item_total"),
                    )
                )
            else:
                icon, verb = describe_progress_phase(phase, detail_code=detail)
                pct = progress_percent(prog.get("current"), prog.get("total"))
                if phase == "publishing" and pct is not None and (prog.get("total") or 0) > 1:
                    lines.append(f"{icon} **{verb} {pct}%** · `{format_progress_bar(pct)}`")
                else:
                    lines.append(f"{icon} **{verb}…**")
        media = job["media"]
        lines.append(
            f"媒体：{media['video']} 视频 / {media['photo']} 图片 / {media['document']} 文件 · {fmt_bytes(job['size_bytes'])}"
        )
        if not job["archive_only"]:
            lines.append(f"频道发布：已发 {job['confirmed_messages']} 条")
        arc = job.get("archive")
        if arc:
            lines.append(f"网盘归档：{arc['state_label']}（{arc['stored']}/{arc['objects']}）")
            arc_prog = arc.get("progress")
            if arc_prog and arc_prog.get("detail_code") == "uploading":
                lines.append(
                    format_transfer_line(
                        "☁️", "上传网盘中", arc_prog.get("current"), arc_prog.get("total"),
                        item_index=arc_prog.get("item_index"), item_total=arc_prog.get("item_total"),
                    )
                )
            elif arc_prog and arc_prog.get("detail_code") == "verifying":
                lines.append("☁️ **校验网盘完整性中…**")
            lines.append(f"路径：`{arc['path']}`")
            if arc.get("error"):
                lines.append(f"⚠️ 网盘异常：{arc['error']['title']}")
        if job.get("error"):
            lines.append(f"⚠️ 任务异常：{job['error']['title']}\n{job['error']['explanation']}")
        if job.get("items"):
            lines.append("──────────────────")
            for entry in job["items"][:6]:
                dur = fmt_duration(entry.get("duration_seconds"))
                name = (entry.get("name") or f"#{entry['index'] + 1}")[:28]
                lines.append(f"• `{name}` · {fmt_bytes(entry['size_bytes'])}" + (f" · {dur}" if dur else ""))
            if len(job["items"]) > 6:
                lines.append(f"… 共 {len(job['items'])} 项")

        active = job["state"] not in {"succeeded", "failed", "cancelled"}
        actions: list[Any] = []
        if job.get("retryable"):
            actions.append(Button.inline("🔄 重试任务", f"ui:ja:r:{job['id']}".encode()))
        if arc and arc.get("retryable"):
            actions.append(Button.inline("☁️ 重存网盘", f"ui:ja:a:{job['id']}".encode()))
        if active:
            if job.get("held"):
                actions.append(Button.inline("▶ 继续", f"ui:ja:u:{job['id']}".encode()))
            else:
                actions.append(Button.inline("⏸ 暂停", f"ui:ja:h:{job['id']}".encode()))
            actions.append(Button.inline("🗑 取消", f"ui:ja:c:{job['id']}".encode()))

        buttons: list[list[Any]] = []
        if actions:
            buttons.append(actions[:2])
            if len(actions) > 2:
                buttons.append(actions[2:])
        buttons.append(
            [
                Button.inline("↻ 刷新", f"ui:jd:{job['id']}".encode()),
                Button.inline("‹ 任务列表", b"ui:jb:running:0"),
            ]
        )
        return ("\n".join(lines), buttons)

    async def render_storage(self, probe_note: str = "") -> tuple[str, list[list[Any]]]:
        status = await self._control.status()
        arc = status["archive"]
        cache = status.get("cache")
        arc_root = self._mask_private_path(arc["root"]) if arc.get("root") else ""
        lines = [
            "**TGVIO · 网盘与存储**",
            "──────────────────",
            f"队列状态：{'⏸ 已暂停' if status['queue_paused'] else '● 运行中'}",
            f"目标频道：`{status['destination']}`",
            f"网盘归档：{'已开启 `' + arc_root + '`' if arc['enabled'] else '未开启'}",
            f"本地缓存：{fmt_bytes(cache['bytes_used']) if cache else '0 B'}"
            + (f"（可清理 {cache['eligible_jobs']} 项）" if cache else ""),
            f"磁盘剩余：{fmt_bytes(status.get('disk_free_bytes'))}",
        ]
        if probe_note:
            lines.append(f"──────────────────\n{probe_note}")
        buttons: list[list[Any]] = [
            [
                Button.inline("☁️ 网盘连通检测", b"ui:st:probe"),
                Button.inline("🧹 立即清理缓存", b"ui:st:clean"),
            ],
            [
                Button.inline(
                    "▶ 恢复队列" if status["queue_paused"] else "⏸ 暂停队列",
                    b"ui:st:qres" if status["queue_paused"] else b"ui:st:qpau",
                ),
                Button.inline("↻ 刷新", b"ui:st"),
            ],
            [Button.inline("‹ 返回控制台", b"ui:home")],
        ]
        return ("\n".join(lines), buttons)

    async def render_settings(self) -> tuple[str, list[list[Any]]]:
        cfg = await self._control.settings()
        flags = cfg["flags"]
        lines = [
            "**TGVIO · 发布风格与设置**",
            "──────────────────",
            f"发布风格：`{cfg['style']}`",
            f"防剧透遮罩：`{_SPOILER_LABELS.get(cfg['spoiler_mode'], cfg['spoiler_mode'])}`",
            f"异常私信提醒：{'开' if flags.get('alerts_enabled') else '关'}",
            f"每日自动整理：{'开' if flags.get('daily_cleanup_enabled') else '关'}",
            f"隐私隐身文案：{'开' if flags.get('stealth_mode', True) else '关'}",
        ]
        style_row = [
            Button.inline(
                ("● " if s["key"] == cfg["style"] else "○ ") + str(s["label"]),
                f"ui:cf:st:{s['key']}".encode(),
            )
            for s in cfg["styles"][:3]
        ]
        spoiler_row = [
            Button.inline(
                ("● " if m == cfg["spoiler_mode"] else "○ ") + _SPOILER_LABELS.get(m, m),
                f"ui:cf:sp:{m}".encode(),
            )
            for m in cfg["spoiler_modes"]
        ]
        buttons: list[list[Any]] = [
            style_row,
            spoiler_row,
            [
                Button.inline(
                    f"🔔 异常提醒: {'开' if flags.get('alerts_enabled') else '关'}",
                    b"ui:cf:fl:alerts_enabled",
                ),
                Button.inline(
                    f"🧹 每日清理: {'开' if flags.get('daily_cleanup_enabled') else '关'}",
                    b"ui:cf:fl:daily_cleanup_enabled",
                ),
            ],
            [
                Button.inline(
                    f"🕵️ 隐身文案: {'开' if flags.get('stealth_mode', True) else '关'}",
                    b"ui:cf:fl:stealth_mode",
                ),
            ],
            [Button.inline("‹ 返回控制台", b"ui:home")],
        ]
        return ("\n".join(lines), buttons)

    # ------------------------------------------------------ callback dispatch
    async def _on_callback(self, event) -> None:
        if not self._authorized(getattr(event, "sender_id", None)):
            await event.answer("无权操作", alert=True)
            return
        raw = getattr(event, "data", b"")
        data = raw.decode("utf-8", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
        if not data.startswith("ui:"):
            return
        parts = data.split(":")
        section = parts[1] if len(parts) > 1 else "home"
        chat_id = int(getattr(event, "chat_id", 0) or getattr(event, "sender_id", 0))
        sender_id = int(event.sender_id)
        toast = ""
        view: tuple[str, list[list[Any]]] | None = None
        already_answered = False
        try:
            if section == "home":
                view = await self.render_home(chat_id, sender_id)
            elif section == "dy":
                if self._douyin is None:
                    toast = "抖音解析未启用"
                else:
                    already_answered = len(parts) > 2 and parts[2] == "dl"
                    toast, view = await self._douyin.handle_action(chat_id, sender_id, parts[2:], event)
            elif section == "ol":
                if self._openlist is None:
                    toast = "PPEEopenlist 未配置"
                else:
                    toast, view, already_answered = await self._openlist.handle_action(
                        chat_id, sender_id, parts[2:], event
                    )
            elif section == "pk":
                pk_sub = parts[2] if len(parts) > 2 else ""
                if pk_sub in {"o", "p", "ref", "go", "in"}:
                    already_answered = True
                    if pk_sub == "go":
                        mode_hint = "仅存网盘" if len(parts) > 3 and parts[3] == "arc" else "发频道+存网盘"
                        hint = f"🚀 正在提交{mode_hint}任务…"
                    elif pk_sub == "in":
                        hint = "📂 正在展开该帖评论区视频…"
                    else:
                        hint = "🔍 正在读取频道视频列表…"
                    await event.answer(hint)
                toast, view = await self._pick.handle_pick_action(sender_id, parts[2:], chat_id=chat_id)
            elif section == "lk":
                toast, view, already_answered = await self._links.handle_action(chat_id, sender_id, parts[2:], event)
            elif section == "src":
                src_sub = parts[2] if len(parts) > 2 else ""
                if src_sub == "dl":
                    already_answered = True
                    await event.answer("🔍 正在读取已加入频道…")
                toast, view = await self._pick.handle_source_action(sender_id, parts[2:])
            elif section == "jb":
                fkey = parts[2] if len(parts) > 2 else "running"
                page = int(parts[3]) if len(parts) > 3 else 0
                view = await self.render_jobs(fkey, page)
            elif section == "jd" and len(parts) > 2:
                view = await self.render_job_detail(parts[2])
            elif section == "ja" and len(parts) > 3:
                act, jid = parts[2], parts[3]
                action_map = {
                    "r": (self._control.retry, "已重新入队"),
                    "a": (self._control.retry_archive, "已重新加入网盘归档"),
                    "h": (self._control.hold, "已暂停任务"),
                    "u": (self._control.resume, "已恢复任务"),
                    "c": (self._control.cancel, "已请求取消"),
                }
                if act in action_map:
                    fn, done_msg = action_map[act]
                    await fn(jid)
                    toast = done_msg
                    if act in {"r", "a", "u"} and self._live_tracker is not None:
                        await self._live_tracker.track_jobs(chat_id, [jid])
                    view = await self.render_job_detail(jid)
            elif section == "jra":
                res = await self._control.retry_all()
                toast = f"已重试 {res['retried']} 任务 / {res['archives']} 归档"
                if self._live_tracker is not None and (res.get("retried") or res.get("archives")):
                    running_now = await self._control.jobs("running", 0, page_size=6)
                    active_ids = [item["id"] for item in running_now.get("items") or []]
                    if active_ids:
                        await self._live_tracker.track_jobs(chat_id, active_ids)
                view = await self.render_jobs("failed", 0)
            elif section == "st":
                sub = parts[2] if len(parts) > 2 else ""
                note = ""
                if sub == "probe":
                    try:
                        wait_text, wait_btns = await self.render_storage("🔍 正在检测网盘连通性…")
                        await event.edit(wait_text, buttons=wait_btns, link_preview=False)
                    except Exception:  # noqa: BLE001
                        pass
                    res = await self._control.probe_archive()
                    if res.get("ok"):
                        note = f"✅ 网盘连接正常（延迟 {res.get('latency_ms', 0)} ms）"
                        toast = f"网盘正常 · {res.get('latency_ms', 0)} ms"
                    else:
                        note = f"❌ 网盘异常：{res.get('error') or '未知错误'}"
                        toast = "网盘检测失败"
                elif sub == "clean":
                    res = await self._control.clean_cache()
                    note = f"🧹 已清理 {res['removed_jobs']} 个任务缓存，释放 {fmt_bytes(res['removed_bytes'])}"
                    toast = f"释放 {fmt_bytes(res['removed_bytes'])}"
                elif sub == "qpau":
                    await self._control.pause_queue()
                    toast = "队列已暂停"
                elif sub == "qres":
                    await self._control.resume_queue()
                    toast = "队列已恢复"
                view = await self.render_storage(note)
            elif section == "cf":
                sub = parts[2] if len(parts) > 2 else ""
                if sub == "st" and len(parts) > 3:
                    await self._control.update_settings({"style": parts[3]})
                    toast = "已切换发布风格"
                elif sub == "sp" and len(parts) > 3:
                    await self._control.update_settings({"spoiler_mode": parts[3]})
                    toast = "已更新遮罩模式"
                elif sub == "fl" and len(parts) > 3:
                    cfg = await self._control.settings()
                    key = parts[3]
                    current = bool(cfg["flags"].get(key, True))
                    await self._control.update_settings({"flags": {key: not current}})
                    toast = "设置已保存"
                view = await self.render_settings()
            elif section == "col" and len(parts) > 2 and self._on_collection_action is not None:
                toast = await self._on_collection_action(chat_id, sender_id, parts[2])
                view = await self.render_home(chat_id, sender_id)
            elif section == "qm" and len(parts) >= 4 and self._quick_media_handler is not None:
                await event.answer("⏳ 正在处理媒体…")
                already_answered = True
                toast, view = await self._quick_media_handler(chat_id, sender_id, parts[2], parts[3])
        except BotControlError as exc:
            if not already_answered:
                await event.answer(str(exc), alert=True)
            else:
                await self._client.send_message(chat_id, f"⚠️ {exc}", link_preview=False)
            return
        except Exception as exc:  # noqa: BLE001
            log_event(self._log, logging.WARNING, "telegram.ui.callback_failed", exception_type=type(exc).__name__)
            if not already_answered:
                await event.answer("操作失败，请稍后重试", alert=True)
            return

        if not already_answered:
            await event.answer(toast[:180] if toast else "")
        if view is not None:
            text, buttons = view
            clean_btns = buttons if buttons else None
            try:
                await event.edit(text, buttons=clean_btns, link_preview=False)
            except MessageNotModifiedError:
                pass
            except Exception:  # noqa: BLE001 - fall back to fresh message if original vanished
                await self._client.send_message(chat_id, text, buttons=clean_btns, link_preview=False)
        raise events.StopPropagation
