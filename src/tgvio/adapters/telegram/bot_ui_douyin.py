"""Apple-inspired Telegram Bot UI for watermark-free Douyin video analysis & download.

Users simply paste any Douyin share copy or link directly in chat (or tap
"🎵 抖音去水印" from the Control Center). The card renders structured metadata
in-place and offers one-tap watermark-free download directly back to Telegram
chat (purging the temporary file immediately after send) as well as one-tap
submission into TGVIO's Channel + WebDAV archive pipeline.
"""

from __future__ import annotations

import logging
from pathlib import Path
import secrets
import shutil
import time
from typing import Any, Awaitable, Callable

from telethon import Button
from telethon.tl import types

from tgvio.adapters.douyin_resolver import DouyinResolveError, DouyinResolver
from tgvio.adapters.telegram.bot_ui_pick import fmt_bytes, fmt_duration
from tgvio.application.intake import IncomingMedia
from tgvio.domain.douyin import DouyinAnalysis
from tgvio.domain.job import MediaKind

_CACHE_TTL_SECONDS = 1800.0
_CACHE_MAX_ENTRIES = 40

EnqueueDouyinFn = Callable[[int, int, list[IncomingMedia], str, bool], Awaitable[tuple[int, int]]]


def _fmt_count(value: int | None) -> str:
    if value is None:
        return ""
    if value >= 10_000:
        return f"{value / 10_000:.1f}万"
    return str(value)


def analysis_to_incoming_media(analysis: DouyinAnalysis) -> list[IncomingMedia]:
    """Convert one ``DouyinAnalysis`` into durable ``IncomingMedia`` items."""

    caption_parts = []
    if analysis.title:
        caption_parts.append(analysis.title)
    if analysis.author:
        caption_parts.append(f"@{analysis.author}")
    caption = "\n".join(caption_parts).strip()

    if analysis.kind == "images" and analysis.image_urls:
        return [
            IncomingMedia(
                kind=MediaKind.PHOTO,
                source=f"douyin:{analysis.aweme_id}:img:{idx}",
                caption=caption if idx == 0 else "",
                name=f"douyin_{analysis.aweme_id}_{idx + 1:02d}.jpg",
                metadata={
                    "source_type": "douyin",
                    "douyin_aweme_id": analysis.aweme_id,
                    "douyin_source_url": analysis.source_url,
                    "douyin_image_index": idx,
                    "douyin_author": analysis.author,
                },
            )
            for idx, _url in enumerate(analysis.image_urls[:20])
        ]
    return [
        IncomingMedia(
            kind=MediaKind.VIDEO,
            source=f"douyin:{analysis.aweme_id}",
            caption=caption,
            size_bytes=int(analysis.size_bytes or 0),
            name=analysis.safe_filename(),
            metadata={
                "source_type": "douyin",
                "douyin_aweme_id": analysis.aweme_id,
                "douyin_source_url": analysis.source_url,
                "douyin_author": analysis.author,
            },
        )
    ]


class BotDouyinUI:
    """In-Bot Douyin watermark-free analyzer, direct sender, and queue bridge."""

    def __init__(
        self,
        client,
        resolver: DouyinResolver,
        *,
        temp_root: Path,
        archive_enabled: bool = True,
        on_enqueue: EnqueueDouyinFn | None = None,
    ) -> None:
        self._client = client
        self._resolver = resolver
        self._temp_root = Path(temp_root)
        self._archive_enabled = bool(archive_enabled)
        self._on_enqueue = on_enqueue
        self._entries: dict[str, tuple[float, DouyinAnalysis]] = {}
        self._log = logging.getLogger("tgvio.telegram.douyin_ui")

    def _put(self, analysis: DouyinAnalysis) -> str:
        now = time.monotonic()
        expired = [k for k, (ts, _v) in self._entries.items() if now - ts > _CACHE_TTL_SECONDS]
        for k in expired:
            self._entries.pop(k, None)
        while len(self._entries) >= _CACHE_MAX_ENTRIES:
            oldest = min(self._entries, key=lambda k: self._entries[k][0])
            self._entries.pop(oldest, None)
        token = secrets.token_hex(4)
        self._entries[token] = (now, analysis)
        return token

    def _get(self, token: str) -> DouyinAnalysis | None:
        entry = self._entries.get(token)
        if entry is None:
            return None
        ts, analysis = entry
        if time.monotonic() - ts > _CACHE_TTL_SECONDS:
            self._entries.pop(token, None)
            return None
        return analysis

    def render_guide(self) -> tuple[str, list[list[Any]]]:
        return (
            "**🎵 抖音视频分析与去水印**\n"
            "──────────────────\n"
            "直接把抖音 App 复制的**分享文案**或**视频/图文链接**发到聊天里即可（无需任何指令）。\n\n"
            "支持：\n"
            "• `v.douyin.com/...` 短链与整段分享文案\n"
            "• `douyin.com/video/...` 与 `note/...` 图文作品\n"
            "• 解析后可**直接发回无水印原片给你下载**，或一键转存到**频道 + WebDAV 网盘**，传完立刻清空服务器缓存。",
            [[Button.inline("‹ 返回控制台", b"ui:home")]],
        )

    def render_card(
        self,
        token: str,
        analysis: DouyinAnalysis,
        *,
        status_note: str = "✅ 无水印原片已就绪",
    ) -> tuple[str, list[list[Any]]]:
        title = " ".join((analysis.title or "无标题作品").split())[:120]
        lines = [
            "**🎵 抖音无水印解析**",
            "──────────────────",
            f"**标题**：{title}",
        ]
        if analysis.author:
            lines.append(f"**作者**：@{analysis.author}")
        if analysis.kind == "images":
            lines.append(f"**类型**：🖼 图文 · {len(analysis.image_urls)} 张无水印原图")
        else:
            dur = fmt_duration(analysis.duration_seconds)
            size = fmt_bytes(analysis.size_bytes) if analysis.size_bytes else ""
            res = f"{analysis.width}×{analysis.height}" if analysis.width and analysis.height else ""
            spec = " · ".join(part for part in (dur, size, res) if part) or "高清视频"
            lines.append(f"**规格**：🎬 {spec}")
        stats_parts = [
            f"♥ {_fmt_count(analysis.likes)}" if analysis.likes is not None else "",
            f"💬 {_fmt_count(analysis.comments)}" if analysis.comments is not None else "",
            f"↗ {_fmt_count(analysis.shares)}" if analysis.shares is not None else "",
        ]
        stats = " · ".join(part for part in stats_parts if part)
        if stats:
            lines.append(f"**互动**：{stats}")
        lines.append(f"**状态**：{status_note}")

        buttons: list[list[Any]] = [
            [Button.inline("⬇️ 发给我下载（无水印）", f"ui:dy:dl:{token}".encode())],
        ]
        if self._on_enqueue is not None:
            row: list[Any] = []
            if self._archive_enabled:
                row.append(Button.inline("☁️ 仅存网盘", f"ui:dy:arc:{token}".encode()))
            row.append(
                Button.inline(
                    "📤 发频道+网盘" if self._archive_enabled else "📤 发到频道",
                    f"ui:dy:pub:{token}".encode(),
                )
            )
            buttons.append(row)
        buttons.append(
            [
                Button.inline("🔗 无水印直链", f"ui:dy:lnk:{token}".encode()),
                Button.inline("✕ 关闭", f"ui:dy:cls:{token}".encode()),
            ]
        )
        return ("\n".join(lines), buttons)

    async def analyze_and_reply(self, chat_id: int, text: str) -> DouyinAnalysis | None:
        """Analyze a pasted Douyin share link and post the interactive card."""

        progress = await self._client.send_message(
            chat_id,
            "🔍 正在解析抖音无水印作品…",
            link_preview=False,
        )
        try:
            analysis = await self._resolver.analyze(text)
        except DouyinResolveError as exc:
            await self._edit_or_send(chat_id, progress, f"⚠️ {exc}", None)
            return None
        except Exception as exc:  # noqa: BLE001
            self._log.warning("douyin.analyze.failed type=%s", type(exc).__name__)
            await self._edit_or_send(chat_id, progress, "⚠️ 抖音链接解析失败，请稍后重试。", None)
            return None

        token = self._put(analysis)
        card_text, buttons = self.render_card(token, analysis)
        await self._edit_or_send(chat_id, progress, card_text, buttons)
        return analysis

    async def handle_action(
        self,
        chat_id: int,
        sender_id: int,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None]:
        """Handle ``ui:dy:*`` callbacks. Returns ``(toast, optional_new_view)``."""

        if not parts or parts[0] == "help":
            return ("", self.render_guide())
        action = parts[0]
        token = parts[1] if len(parts) >= 2 else ""
        if action == "cls":
            self._entries.pop(token, None)
            return ("已关闭", ("已关闭抖音解析卡片。", [[Button.inline("⌂ 返回控制台", b"ui:home")]]))
        analysis = self._get(token)
        if analysis is None:
            return ("解析已过期，请重新发送抖音链接", None)

        if action == "card":
            return ("", self.render_card(token, analysis))
        if action == "lnk":
            if analysis.kind == "images":
                link_lines = "\n".join(
                    f"{i}. `{u}`" for i, u in enumerate(analysis.image_urls[:8], start=1)
                )
                body = f"**🔗 抖音无水印原图直链**\n──────────────────\n{link_lines}"
            else:
                body = (
                    "**🔗 抖音无水印直链**\n──────────────────\n"
                    f"`{analysis.video_url}`\n\n"
                    "提示：直链具有时效性，建议直接点「发给我下载」保存到本地。"
                )
            return (
                "已展示直链",
                (body, [[Button.inline("‹ 返回解析卡", f"ui:dy:card:{token}".encode())]]),
            )
        if action in {"arc", "pub"}:
            if self._on_enqueue is None:
                return ("当前未开启队列入队", None)
            archive_only = action == "arc"
            media = analysis_to_incoming_media(analysis)
            label = f"抖音_{analysis.author}" if analysis.author else "抖音"
            accepted, _skipped = await self._on_enqueue(chat_id, sender_id, media, label, archive_only)
            mode_label = "仅存网盘" if archive_only else ("发频道+存网盘" if self._archive_enabled else "发到频道")
            note = f"✅ 已加入「{mode_label}」队列" if accepted else "ℹ️ 该作品之前已提交过"
            return (note, self.render_card(token, analysis, status_note=note))
        if action == "dl":
            await event.answer("⬇️ 正在下载无水印原片并回传，请稍候…")
            wait_text, wait_btns = self.render_card(token, analysis, status_note="⬇️ 正在下载无水印原片并发送到聊天…")
            try:
                await event.edit(wait_text, buttons=wait_btns, link_preview=False)
            except Exception:  # noqa: BLE001
                pass
            try:
                await self._send_watermark_free_to_user(chat_id, token, analysis)
            except DouyinResolveError as exc:
                err_note = f"⚠️ 下载失败：{exc}"
                return ("", self.render_card(token, analysis, status_note=err_note))
            except Exception as exc:  # noqa: BLE001
                self._log.warning("douyin.send_user.failed type=%s", type(exc).__name__)
                err_note = f"⚠️ 发送失败（{type(exc).__name__}），请稍后重试"
                return ("", self.render_card(token, analysis, status_note=err_note))
            done_note = "✅ 无水印原片已发送给你（服务器临时缓存已清空）"
            return ("", self.render_card(token, analysis, status_note=done_note))
        return ("", None)

    async def _send_watermark_free_to_user(
        self,
        chat_id: int,
        token: str,
        analysis: DouyinAnalysis,
    ) -> None:
        tmp_dir = self._temp_root / f"douyin-send-{token}-{secrets.token_hex(2)}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            caption = self._delivery_caption(analysis)
            if analysis.kind == "images" and analysis.image_urls:
                paths = await self._resolver.download_images(analysis, tmp_dir)
                for idx in range(0, len(paths), 10):
                    chunk = [str(p) for p in paths[idx : idx + 10]]
                    await self._client.send_file(
                        chat_id,
                        chunk,
                        caption=caption if idx == 0 else None,
                    )
                return
            path = await self._resolver.download_video(analysis, tmp_dir)
            attributes = []
            if analysis.width and analysis.height:
                attributes.append(
                    types.DocumentAttributeVideo(
                        duration=int(round(analysis.duration_seconds or 0)),
                        w=int(analysis.width),
                        h=int(analysis.height),
                        supports_streaming=True,
                    )
                )
            await self._client.send_file(
                chat_id,
                str(path),
                caption=caption,
                supports_streaming=True,
                attributes=attributes or None,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def _delivery_caption(analysis: DouyinAnalysis) -> str:
        parts = []
        if analysis.title:
            parts.append(analysis.title[:800])
        if analysis.author:
            parts.append(f"@{analysis.author} · 无水印原片")
        else:
            parts.append("抖音无水印原片")
        return "\n".join(parts)

    async def _edit_or_send(self, chat_id: int, message, text: str, buttons) -> None:
        if message is not None and hasattr(self._client, "edit_message"):
            try:
                await self._client.edit_message(
                    chat_id,
                    getattr(message, "id", message),
                    text,
                    buttons=buttons,
                    link_preview=False,
                )
                return
            except Exception:  # noqa: BLE001
                pass
        await self._client.send_message(chat_id, text, buttons=buttons, link_preview=False)
