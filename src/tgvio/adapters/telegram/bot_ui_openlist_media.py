"""TMDB candidate picker, offline dead-seed monitor, and subtitle auto-mount mixin."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from telethon import Button

from tgvio.domain.ppee_links import suggest_cinema_folder

from .bot_ui_openlist_views import (
    is_video_filename,
    render_magnet_card,
    render_share_card,
    short_text,
)

_SUB_EXTS = (".ass", ".ssa", ".srt", ".vtt")


@dataclass
class TmdbPickSession:
    """Manual TMDB selection state for one pending folder."""

    folder_path: str
    candidates: tuple[dict[str, Any], ...] = ()


@dataclass
class TmdbListSession:
    """List of folders awaiting manual TMDB confirmation."""

    folders: tuple[str, ...] = ()


@dataclass
class SubtitleSession:
    """Subtitle search result picker bound to a specific cinema video path."""

    video_path: str
    query: str
    items: tuple[dict[str, Any], ...] = ()


def render_tmdb_list_card(token: str, session: TmdbListSession) -> tuple[str, list[list[Any]]]:
    lines = [
        f"**🎯 待人工确认刮削（{len(session.folders)} 项）**",
        "──────────────────",
    ]
    if not session.folders:
        lines.append("✅ 当前影视库暂无待人工确认的目录。")
        return ("\n".join(lines), [[Button.inline("‹ 返回 115", b"ui:ol:home")]])
    buttons: list[list[Any]] = []
    for idx, folder in enumerate(session.folders[:6], start=1):
        leaf = short_text(folder.rsplit("/", 1)[-1], 32)
        lines.append(f"`{idx}.` 📁 `{leaf}`")
        buttons.append([Button.inline(f"🎯 匹配 #{idx} {short_text(leaf, 18)}", f"ui:ol:tm:o:{token}:{idx - 1}".encode())])
    buttons.append([Button.inline("↻ 刷新", b"ui:ol:tm:ls"), Button.inline("‹ 115", b"ui:ol:home")])
    return ("\n".join(lines), buttons)


def render_tmdb_pick_card(token: str, session: TmdbPickSession) -> tuple[str, list[list[Any]]]:
    leaf = short_text(session.folder_path.rsplit("/", 1)[-1], 34)
    lines = [
        f"**🎯 选择 TMDB 匹配**：`{leaf}`",
        "──────────────────",
    ]
    buttons: list[list[Any]] = []
    if not session.candidates:
        lines.append("未找到匹配的 TMDB 候选条目，请回 PPEEopenlist 整理页手动输入。")
    else:
        for idx, cand in enumerate(session.candidates[:5], start=1):
            kind = "🎬 电影" if cand.get("kind") == "movie" else "📺 剧集"
            title = short_text(str(cand.get("title") or ""), 26)
            yr = f" ({cand['year']})" if cand.get("year") else ""
            lines.append(f"`{idx}.` {kind} {title}{yr}")
            buttons.append([Button.inline(f"✅ 选 #{idx} {short_text(title, 18)}{yr}", f"ui:ol:tm:s:{token}:{idx - 1}".encode())])
    buttons.append([Button.inline("‹ 待确认列表", b"ui:ol:tm:ls"), Button.inline("✕ 关闭", b"ui:ol:cls")])
    return ("\n".join(lines), buttons)


def render_subtitle_card(token: str, session: SubtitleSession) -> tuple[str, list[list[Any]]]:
    vname = short_text(session.video_path.rsplit("/", 1)[-1], 34)
    lines = [
        f"**🔤 搜挂中文字幕**：`{vname}`",
        "──────────────────",
    ]
    buttons: list[list[Any]] = []
    if not session.items:
        lines.append("暂未检索到可用中文字幕。")
    else:
        for idx, it in enumerate(session.items[:4], start=1):
            name = short_text(str(it.get("name") or it.get("video") or f"字幕 #{idx}"), 32)
            lang = str(it.get("lang") or "").strip()
            tp = str(it.get("type") or "").strip()
            meta = " · ".join(p for p in (lang, tp) if p)
            lines.append(f"`{idx}.` {name}" + (f"（{meta}）" if meta else ""))
            buttons.append([Button.inline(f"⬇️ 挂载 #{idx} {short_text(name, 20)}", f"ui:ol:sub:g:{token}:{idx - 1}".encode())])
    buttons.append([Button.inline("✕ 关闭", b"ui:ol:cls")])
    return ("\n".join(lines), buttons)


class OpenListMediaToolsMixin:
    """Provides TMDB confirmation, offline dead-seed monitoring, and subtitle mounting."""

    async def _prepare_tmdb_candidates(self, folder_path: str) -> tuple[str, tuple[dict[str, Any], ...]]:
        if not hasattr(self._ol, "poster_search"):
            return ("", ())
        leaf = folder_path.rsplit("/", 1)[-1].strip()
        query = suggest_cinema_folder(leaf) or leaf
        try:
            cands = await self._ol.poster_search(query)
        except Exception:  # noqa: BLE001
            return ("", ())
        top = tuple(cands[:3])
        if not top:
            return ("", ())
        ptok = self._prune_and_put(self._tmdb_picks, TmdbPickSession(folder_path=folder_path, candidates=top))
        return (ptok, top)

    def _schedule_offline_monitor(self, chat_id: int, token: str) -> None:
        if not chat_id or not hasattr(self._ol, "offline_status"):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._watch_offline_progress(chat_id, token))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _watch_offline_progress(self, chat_id: int, token: str) -> None:
        delays = tuple(self._offline_poll_delays)
        for idx, delay in enumerate(delays):
            await asyncio.sleep(max(0.01, float(delay)))
            session = self._get(self._magnets, token)
            if session is None or session.last_submit is None or not session.last_submit.info_hashes:
                return
            try:
                tasks = await self._ol.offline_status(list(session.last_submit.info_hashes))
            except Exception:  # noqa: BLE001
                continue
            if not tasks:
                continue
            all_done = all(bool(t.get("done")) for t in tasks)
            any_failed = any(bool(t.get("failed")) for t in tasks)
            is_dead = any_failed or (
                idx == len(delays) - 1
                and all(float(t.get("percent") or 0.0) <= 0.0 and float(t.get("rate") or 0.0) <= 0.0 and int(t.get("peers") or 0) <= 0 for t in tasks)
            )
            if all_done:
                session.offline_note = "⚡ **115 云端秒离线已完成（100%）**"
                session.dead_seed = False
            elif is_dead:
                session.dead_seed = True
                session.offline_note = "⚠️ **死种/卡死预警**：离线进度仍为 0% 无速度，建议一键撤回或换下一条源。"
            else:
                continue
            if session.message is not None:
                text, buttons = render_magnet_card(self._ol, token, session, stealth=self.stealth_enabled)
                await self._edit_or_send(chat_id, session.message, text, buttons)
            return

    async def _handle_tmdb_action(
        self,
        chat_id: int,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        del chat_id
        if not parts:
            return ("", None, False)
        act = parts[0]
        if act == "ls":
            await event.answer("🎯 正在加载待确认刮削列表…")
            folders: list[str] = []
            try:
                recent = await self._ol.organize_recent()
                for it in (recent.get("items") or []):
                    if isinstance(it, dict) and not it.get("done") and str(it.get("why") or "") == "person":
                        p = str(it.get("path") or "").strip()
                        if p and p not in folders:
                            folders.append(p)
                pending = await self._ol.organize_pending()
                for name in (pending.get("names") or []):
                    p = f"{self._ol.cinema_path.rstrip('/')}/{str(name).strip()}"
                    if str(name).strip() and p not in folders:
                        folders.append(p)
            except Exception as exc:  # noqa: BLE001
                return ("加载失败", (f"⚠️ 读取待确认列表失败：{exc}", [[Button.inline("‹ 115", b"ui:ol:home")]]), True)
            ltok = self._prune_and_put(self._tmdb_lists, TmdbListSession(folders=tuple(folders[:12])))
            return ("", render_tmdb_list_card(ltok, self._tmdb_lists[ltok][1]), True)

        if act == "o" and len(parts) >= 3:
            ltok, idx = parts[1], int(parts[2])
            lst = self._get(self._tmdb_lists, ltok)
            if lst is None or not (0 <= idx < len(lst.folders)):
                return ("列表已过期", None, False)
            folder_path = lst.folders[idx]
            await event.answer("🔍 正在搜索 TMDB 候选…")
            leaf = folder_path.rsplit("/", 1)[-1].strip()
            cands = await self._ol.poster_search(suggest_cinema_folder(leaf) or leaf)
            ptok = self._prune_and_put(self._tmdb_picks, TmdbPickSession(folder_path=folder_path, candidates=tuple(cands[:5])))
            return ("", render_tmdb_pick_card(ptok, self._tmdb_picks[ptok][1]), True)

        if act == "s" and len(parts) >= 3:
            ptok, cidx = parts[1], int(parts[2])
            pick = self._get(self._tmdb_picks, ptok)
            if pick is None or not (0 <= cidx < len(pick.candidates)):
                return ("候选已过期", None, False)
            cand = pick.candidates[cidx]
            parent_dir, _, folder_name = pick.folder_path.rpartition("/")
            if not parent_dir:
                parent_dir = self._ol.cinema_path
            await event.answer(f"🎯 正在绑定 {cand.get('title')}…")
            try:
                await self._ol.poster_set(
                    folder_name,
                    dir_path=parent_dir,
                    kind=str(cand.get("kind") or "movie"),
                    tmdb_id=int(cand.get("id") or 0),
                    season=int(cand.get("season") or 0),
                )
                await self._ol.mark_organize([pick.folder_path], pending=True)
            except Exception as exc:  # noqa: BLE001
                return ("绑定失败", (f"⚠️ 绑定 TMDB 失败：{exc}", [[Button.inline("‹ 115", b"ui:ol:home")]]), True)
            yr = f" ({cand['year']})" if cand.get("year") else ""
            return (
                "已绑定并触发整理",
                (
                    f"✅ 已为 `{short_text(folder_name, 30)}` 绑定 **TMDB：{cand.get('title')}{yr}**，并已触发 PPEEopenlist 自动整理命名。",
                    [[Button.inline("🎯 继续处理待确认", b"ui:ol:tm:ls"), Button.inline("‹ 115", b"ui:ol:home")]],
                ),
                True,
            )
        return ("", None, False)

    async def _find_main_video_path(self, media_path: str) -> str:
        clean = "/" + (media_path or "").strip("/")
        if is_video_filename(clean):
            return clean
        entries = await self._ol.list_entries(clean, refresh=False)
        best_vid = ""
        best_size = -1
        subdirs: list[str] = []
        for entry in entries:
            name = str(entry.get("name") or "")
            if not entry.get("is_dir") and is_video_filename(name):
                sz = int(entry.get("size") or 0)
                if sz > best_size:
                    best_size = sz
                    best_vid = f"{clean}/{name}"
            elif entry.get("is_dir") and not name.startswith("."):
                subdirs.append(f"{clean}/{name}")
        if best_vid:
            return best_vid
        for sub in subdirs[:2]:
            for entry in await self._ol.list_entries(sub, refresh=False):
                name = str(entry.get("name") or "")
                if not entry.get("is_dir") and is_video_filename(name):
                    return f"{sub}/{name}"
        return ""

    async def _handle_subtitle_action(
        self,
        chat_id: int,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        if len(parts) < 2:
            return ("", None, False)
        act, tok = parts[0], parts[1]
        if act in {"s", "m"}:
            session = self._get(self._shares if act == "s" else self._magnets, tok)
            if session is None or not session.media_path:
                return ("未找到已整理影片路径", None, False)
            await event.answer("🔤 正在检索射手网中文字幕…")
            try:
                if not await self._ol.subtitles_status():
                    await self._client.send_message(
                        chat_id,
                        "⚠️ PPEEopenlist 尚未配置射手网（Assrt）Token，请先在网页端字幕设置填写令牌。",
                        link_preview=False,
                    )
                    return ("未配置 Assrt Token", None, True)
                video_path = await self._find_main_video_path(session.media_path)
                if not video_path:
                    await self._client.send_message(chat_id, f"⚠️ 未在 `{session.media_path}` 下找到可挂载字幕的视频文件。", link_preview=False)
                    return ("未找到视频", None, True)
                q = suggest_cinema_folder(session.media_path.rsplit("/", 1)[-1])
                items = await self._ol.subtitles_search(video_path, query=q)
            except Exception as exc:  # noqa: BLE001
                await self._client.send_message(chat_id, f"⚠️ 搜字幕失败：{exc}", link_preview=False)
                return ("搜字幕失败", None, True)

            stok = self._prune_and_put(
                self._subtitles,
                SubtitleSession(video_path=video_path, query=q, items=tuple(items[:4])),
            )
            text, buttons = render_subtitle_card(stok, self._subtitles[stok][1])
            await self._client.send_message(chat_id, text, buttons=buttons, link_preview=False)
            return ("", None, True)

        if act == "g" and len(parts) >= 3:
            idx = int(parts[2])
            sub_sess: SubtitleSession | None = self._get(self._subtitles, tok)
            if sub_sess is None or not (0 <= idx < len(sub_sess.items)):
                return ("字幕列表已过期", None, False)
            chosen = sub_sess.items[idx]
            sub_id = int(chosen.get("id") or 0)
            await event.answer("⬇️ 正在下载并挂载中文字幕…")
            try:
                files = await self._ol.subtitles_files(sub_id)
                picked_name = ""
                for f in files:
                    fn = str(f.get("name") or "")
                    low = fn.lower()
                    if low.endswith(_SUB_EXTS) and any(k in low for k in ("chs", "zh", "简", "中")):
                        picked_name = fn
                        break
                if not picked_name:
                    for f in files:
                        fn = str(f.get("name") or "")
                        if fn.lower().endswith(_SUB_EXTS):
                            picked_name = fn
                            break
                if not picked_name and files:
                    picked_name = str(files[0].get("name") or "")
                if not picked_name:
                    return ("未找到可下载的字幕文件", None, True)
                saved_name = await self._ol.subtitles_save(
                    sub_sess.video_path,
                    sub_id=sub_id,
                    filename=picked_name,
                    lang=str(chosen.get("lang") or "zh"),
                )
            except Exception as exc:  # noqa: BLE001
                return ("挂载失败", (f"⚠️ 挂载字幕失败：{exc}", [[Button.inline("✕ 关闭", b"ui:ol:cls")]]), True)
            return (
                "已挂载字幕",
                (f"✅ 已将中文字幕 `{saved_name}` 保存至影片同目录（播放器会自动挂载）。", [[Button.inline("✕ 关闭", b"ui:ol:cls")]]),
                True,
            )
        return ("", None, False)
