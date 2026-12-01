"""Apple-inspired Telegram Bot UI for watermark-free Douyin analysis & direct download.

Users simply paste any Douyin share copy or link directly in chat (or tap
"🎵 抖音去水印" from the Control Center). The card renders structured metadata
in-place and sends the watermark-free video/images directly back to the user,
purging temporary server files immediately after Telegram confirms send.
Douyin items never post to channels and never upload to WebDAV.
"""

from __future__ import annotations

import logging
from pathlib import Path
import secrets
import shutil
import time
from typing import Any

from telethon import Button
from telethon.tl import types

from tgvio.adapters.douyin_resolver import DouyinResolveError, DouyinResolver
from tgvio.adapters.telegram.bot_ui_pick import fmt_bytes, fmt_duration
from tgvio.adapters.telegram.live_progress import SpeedEstimator, ThrottledStatusEditor
from tgvio.adapters.telegram.uploads import _accepts_progress_callback
from tgvio.domain.douyin import DouyinAnalysis
from tgvio.domain.progress import format_progress_bar, format_transfer_line, progress_percent

_CACHE_TTL_SECONDS = 1800.0
_CACHE_MAX_ENTRIES = 40


def _fmt_count(value: int | None) -> str:
    if value is None:
        return ""
    if value >= 10_000:
        return f"{value / 10_000:.1f}万"
    return str(value)


class BotDouyinUI:
    """In-Bot Douyin watermark-free analyzer and direct-to-user sender."""

    def __init__(
        self,
        client,
        resolver: DouyinResolver,
        *,
        temp_root: Path,
    ) -> None:
        self._client = client
        self._resolver = resolver
        self._temp_root = Path(temp_root)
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
            "• 解析后直接把**无水印原片/原图发回给你下载**，发完立刻清空服务器临时缓存（不发频道、不存网盘）。",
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
            [
                Button.inline("🔗 无水印直链", f"ui:dy:lnk:{token}".encode()),
                Button.inline("✕ 关闭", f"ui:dy:cls:{token}".encode()),
            ],
        ]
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

        del sender_id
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
        if action == "dl":
            await event.answer("⬇️ 开始下载无水印原片…")
            editor = ThrottledStatusEditor(
                lambda text, btns: event.edit(text, buttons=btns, link_preview=False),
                min_interval=1.8,
            )
            init_text, init_btns = self.render_card(
                token,
                analysis,
                status_note="⬇️ **正在连接抖音服务器下载无水印原片…**",
            )
            await editor.flush(init_text, init_btns)
            try:
                await self._send_watermark_free_to_user(chat_id, token, analysis, editor=editor)
            except DouyinResolveError as exc:
                await editor.wait()
                err_note = f"⚠️ 下载失败：{exc}"
                return ("", self.render_card(token, analysis, status_note=err_note))
            except Exception as exc:  # noqa: BLE001
                await editor.wait()
                self._log.warning("douyin.send_user.failed type=%s", type(exc).__name__)
                err_note = f"⚠️ 发送失败（{type(exc).__name__}），请稍后重试"
                return ("", self.render_card(token, analysis, status_note=err_note))
            await editor.wait()
            done_note = "✅ 无水印原片已发送给你（服务器临时缓存已清空）"
            return ("", self.render_card(token, analysis, status_note=done_note))
        return ("", None)

    async def _send_watermark_free_to_user(
        self,
        chat_id: int,
        token: str,
        analysis: DouyinAnalysis,
        *,
        editor: ThrottledStatusEditor | None = None,
    ) -> None:
        tmp_dir = self._temp_root / f"douyin-send-{token}-{secrets.token_hex(2)}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        speed = SpeedEstimator()
        can_upload_progress = _accepts_progress_callback(self._client.send_file)

        def _push_note(note: str, *, force: bool = False) -> None:
            if editor is None:
                return
            card_text, card_btns = self.render_card(token, analysis, status_note=note)
            editor.schedule(card_text, card_btns, force=force)

        try:
            caption = self._delivery_caption(analysis)
            if analysis.kind == "images" and analysis.image_urls:
                def on_image_dl(done_cnt: int, total_cnt: int | None) -> None:
                    tot = max(1, int(total_cnt or len(analysis.image_urls)))
                    pct = progress_percent(done_cnt, tot) or 0
                    bar = format_progress_bar(pct)
                    _push_note(
                        f"⬇️ **下载无水印原图 ({done_cnt}/{tot}) {pct}%**\n`{bar}`",
                        force=(done_cnt in {0, tot}),
                    )

                paths = await self._resolver.download_images(
                    analysis,
                    tmp_dir,
                    progress_callback=on_image_dl,
                )
                total_chunks = max(1, (len(paths) + 9) // 10)
                for chunk_no, idx in enumerate(range(0, len(paths), 10), start=1):
                    _push_note(
                        f"⬆️ **上传无水印原图回传中 ({chunk_no}/{total_chunks})…**",
                        force=True,
                    )
                    chunk = [str(p) for p in paths[idx : idx + 10]]
                    await self._client.send_file(
                        chat_id,
                        chunk,
                        caption=caption if idx == 0 else None,
                    )
                return

            expected_size = analysis.size_bytes

            def on_video_dl(current: int, total: int | None) -> None:
                tot = total or expected_size
                spd = speed.update("dy:dl", current)
                note = format_transfer_line("⬇️", "下载无水印原片", current, tot, speed_bps=spd)
                _push_note(note, force=(bool(tot) and current >= tot))

            path = await self._resolver.download_video(
                analysis,
                tmp_dir,
                progress_callback=on_video_dl,
            )
            file_size = path.stat().st_size if path.is_file() else (expected_size or 0)
            if editor is not None:
                up_start = format_transfer_line("⬆️", "上传回传给你", 0, file_size)
                t_up, b_up = self.render_card(token, analysis, status_note=up_start)
                await editor.flush(t_up, b_up)

            def on_video_up(current: int, total: int | None) -> None:
                tot = total or file_size
                spd = speed.update("dy:up", current)
                note = format_transfer_line("⬆️", "上传回传给你", current, tot, speed_bps=spd)
                _push_note(note, force=(bool(tot) and current >= tot))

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
            send_kwargs: dict[str, Any] = {
                "caption": caption,
                "supports_streaming": True,
                "attributes": attributes or None,
            }
            if can_upload_progress and editor is not None:
                send_kwargs["progress_callback"] = on_video_up
            await self._client.send_file(chat_id, str(path), **send_kwargs)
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
