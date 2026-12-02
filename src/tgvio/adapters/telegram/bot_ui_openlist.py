"""Apple-inspired Telegram Bot UI controller for PPEEopenlist (115List) cloud workflows.

Every cloud write (115 share save or magnet offline download) requires an explicit
library choice (``🎬 影视库`` vs ``🔞 Yello/长视频`` — never writing to both) and
immediately offers one-tap ``↩️ 撤销`` and ``🔀 撤回改存另一库`` to prevent mis-filing.
"""

from __future__ import annotations

import logging
import secrets
import time
from typing import Any

from telethon import Button

from tgvio.adapters.openlist_client import (
    OpenListApiError,
    PPEEOpenListClient,
    Share115Item,
)
from tgvio.adapters.telegram.bot_ui_openlist_views import (
    MagnetSession,
    MagnetUndoRecord,
    SearchSession,
    ShareSession,
    ShareUndoRecord,
    is_video_filename,
    render_magnet_card,
    render_search_card,
    render_share_card,
    short_text,
    video_stem_hint,
)
from tgvio.adapters.telegram.bot_ui_pick import fmt_bytes
from tgvio.domain.ppee_links import (
    ParsedMagnet,
    Share115Link,
    extract_share_password_reply,
    has_ppee_cloud_links,
    parse_115_share_links,
    parse_magnets,
    recommend_target_library,
    suggest_cinema_folder,
)
from tgvio.observability import log_event

_CACHE_TTL_SECONDS = 3600.0
_CACHE_MAX_ENTRIES = 50


class BotOpenListUI:
    """In-Bot PPEEopenlist companion controller for 115 shares, magnets, and search."""

    def __init__(self, client, openlist: PPEEOpenListClient) -> None:
        self._client = client
        self._ol = openlist
        self._shares: dict[str, tuple[float, ShareSession]] = {}
        self._magnets: dict[str, tuple[float, MagnetSession]] = {}
        self._searches: dict[str, tuple[float, SearchSession]] = {}
        self._awaiting_search: set[int] = set()
        self._awaiting_share_pwd: dict[int, tuple[float, Share115Link]] = {}
        self._log = logging.getLogger("tgvio.telegram.openlist_ui")

    @property
    def openlist(self) -> PPEEOpenListClient:
        return self._ol

    # ------------------------------------------------------------ cache utils
    @staticmethod
    def _prune_and_put(store: dict[str, tuple[float, Any]], value: Any) -> str:
        now = time.monotonic()
        for key in [k for k, (ts, _v) in store.items() if now - ts > _CACHE_TTL_SECONDS]:
            store.pop(key, None)
        while len(store) >= _CACHE_MAX_ENTRIES:
            oldest = min(store, key=lambda k: store[k][0])
            store.pop(oldest, None)
        token = secrets.token_hex(4)
        store[token] = (now, value)
        return token

    @staticmethod
    def _get(store: dict[str, tuple[float, Any]], token: str):
        entry = store.get(token)
        if entry is None:
            return None
        ts, value = entry
        if time.monotonic() - ts > _CACHE_TTL_SECONDS:
            store.pop(token, None)
            return None
        return value

    # --------------------------------------------------------- hub & telemetry
    async def quick_status_line(self) -> str:
        """Compact 1-line 115 Cloud summary for the Home Control Center."""

        try:
            st = await self._ol.stats()
        except Exception:  # noqa: BLE001
            return "PPEEopenlist：⚠️ 站点暂不可达"
        space = st.get("space") if isinstance(st.get("space"), dict) else {}
        free_b = space.get("free_bytes")
        total_b = space.get("total_bytes")
        state = st.get("state") if isinstance(st.get("state"), dict) else {}
        tripped = bool(state.get("circuit_open") or state.get("tripped"))
        health = "⚠️ 115 冷却中" if tripped else "● 115 正常"
        if isinstance(free_b, (int, float)) and isinstance(total_b, (int, float)) and total_b > 0:
            return f"PPEEopenlist：{health} · 剩余 {fmt_bytes(int(free_b))} / {fmt_bytes(int(total_b))}"
        return f"PPEEopenlist：{health}"

    async def render_hub(self, note: str = "") -> tuple[str, list[list[Any]]]:
        lines = [
            "**☁️ PPEEopenlist · 115 助手**",
            "──────────────────",
        ]
        try:
            st = await self._ol.stats()
            space = st.get("space") if isinstance(st.get("space"), dict) else {}
            used_b = space.get("used_bytes")
            free_b = space.get("free_bytes")
            total_b = space.get("total_bytes")
            state = st.get("state") if isinstance(st.get("state"), dict) else {}
            tripped = bool(state.get("circuit_open") or state.get("tripped"))
            if isinstance(total_b, (int, float)) and total_b > 0:
                lines.append(
                    f"115 空间：已用 {fmt_bytes(int(used_b or 0))} · 剩余 {fmt_bytes(int(free_b or 0))} / {fmt_bytes(int(total_b))}"
                )
            lines.append(f"接口状态：{'⚠️ 115 风控冷却中' if tripped else '● 运行正常'}")
        except OpenListApiError as exc:
            lines.append(f"站点状态：⚠️ {exc}")
        except Exception:  # noqa: BLE001
            lines.append("站点状态：⚠️ 无法获取实时统计")

        lines.extend(
            [
                f"🎬 普通影视：`{self._ol.cinema_path}`",
                f"🔞 成人长视频：`{self._ol.adult_path}`",
                f"📱 短视频归档：`{self._ol.shorts_path}`",
            ]
        )

        try:
            org = await self._ol.organize_recent()
            active = org.get("active") or []
            recent = org.get("items") or []
            if active:
                names = "、".join(short_text(str(a.get("path") or "").rsplit("/", 1)[-1], 16) for a in active[:2])
                lines.append(f"✨ 整理中：{len(active)} 个目录（{names}）")
            elif recent:
                last = recent[0]
                last_name = short_text(str(last.get("path") or "").rsplit("/", 1)[-1], 22)
                tag = "✅ 已自动整理" if last.get("done") else "⏳ 待人工确认"
                lines.append(f"最近整理：{tag} · `{last_name}`")
        except Exception:  # noqa: BLE001
            pass

        if note:
            lines.append(f"──────────────────\n{note}")
        else:
            lines.append(
                "──────────────────\n"
                "直接把 **115 分享链接** 或 **磁力链接** 发给我，会弹出按钮由你选择存入 **影视库** 或 **Yello/长视频**（入库后支持一键撤销防误入）。"
            )

        buttons: list[list[Any]] = [
            [
                Button.inline("🔍 站内找资源", b"ui:ol:f:ask"),
                Button.inline("🧹 清 115 离线记录", b"ui:ol:clean"),
            ],
            [
                Button.inline("↻ 刷新站点状态", b"ui:ol:home"),
                Button.inline("‹ 返回控制台", b"ui:home"),
            ],
        ]
        return ("\n".join(lines), buttons)

    async def send_hub(self, chat_id: int) -> None:
        text, buttons = await self.render_hub()
        await self._client.send_message(chat_id, text, buttons=buttons, link_preview=False)

    # ------------------------------------------------------- incoming parsers
    async def handle_cloud_links(self, chat_id: int, raw_text: str) -> bool:
        """Detect and open interactive choice cards for 115 shares and/or magnet links."""

        shares = parse_115_share_links(raw_text)
        magnets = parse_magnets(raw_text)
        if not shares and not magnets:
            return False
        if shares:
            for share in shares[:3]:
                await self._open_share_card(chat_id, share)
            if len(shares) > 3:
                await self._client.send_message(
                    chat_id,
                    f"ℹ️ 本条消息共包含 {len(shares)} 条 115 分享，已展示前 3 条（可分批发送其余链接）。",
                    link_preview=False,
                )
        if magnets:
            await self._open_magnet_card(chat_id, magnets)
        return True

    async def _open_share_card(self, chat_id: int, share: Share115Link) -> None:
        cid = int(chat_id)
        progress = await self._client.send_message(
            chat_id,
            f"🔍 正在解析 115 分享（`{share.code}`）…",
            link_preview=False,
        )
        log_event(
            self._log,
            logging.INFO,
            "openlist.share.peek_start",
            share_code=share.code,
            has_code=bool(share.password),
            code_has_upper=any(c.isupper() for c in share.password),
            from_tail=share.password_from_tail,
        )
        active_share = share
        try:
            peek = await self._ol.peek_115_share(active_share.canonical_url)
        except OpenListApiError as exc:
            fallbacks: list[str] = []
            if exc.needs_password and active_share.password:
                if active_share.password != active_share.password.lower():
                    fallbacks.append(active_share.password.lower())
                if active_share.password_from_tail:
                    fallbacks.append("")
            for alt_pwd in fallbacks:
                candidate = Share115Link(
                    code=active_share.code,
                    password=alt_pwd,
                    url=active_share.url,
                    raw_hint=active_share.raw_hint,
                )
                try:
                    peek = await self._ol.peek_115_share(candidate.canonical_url)
                    active_share = candidate
                    exc = None  # type: ignore[assignment]
                    break
                except OpenListApiError as retry_exc:
                    exc = retry_exc
            if exc is not None:
                log_event(
                    self._log,
                    logging.WARNING,
                    "openlist.share.peek_failed",
                    share_code=active_share.code,
                    has_code=bool(active_share.password),
                    code_has_upper=any(c.isupper() for c in active_share.password),
                    api_code=exc.code,
                    needs_code=exc.needs_password,
                    reason=str(exc)[:140],
                )
                if exc.needs_password:
                    self._awaiting_share_pwd[cid] = (time.monotonic(), active_share)
                    hint = "未识别到提取码" if not active_share.password else "识别到的提取码未能通过校验（115 访问码区分大小写）"
                    await self._edit_or_send(
                        chat_id,
                        progress,
                        f"🔑 **115 分享（`{active_share.code}`）需要访问码**\n"
                        f"状态：{hint}\n"
                        "请直接回复 **4 位访问码**（注意区分大小写），或重新发送带提取码的完整链接。",
                        [[Button.inline("✕ 取消", b"ui:ol:s:pwc")]],
                    )
                    return
                await self._edit_or_send(chat_id, progress, f"⚠️ 115 分享解析失败：{exc}", None)
                return
        except Exception as exc:  # noqa: BLE001
            log_event(
                self._log,
                logging.WARNING,
                "openlist.share.peek_exception",
                share_code=active_share.code,
                exception_type=type(exc).__name__,
            )
            await self._edit_or_send(chat_id, progress, "⚠️ 115 分享解析失败，请稍后重试。", None)
            return

        self._awaiting_share_pwd.pop(cid, None)
        if not peek.items:
            log_event(self._log, logging.INFO, "openlist.share.peek_empty", share_code=active_share.code, count=peek.count)
            await self._edit_or_send(chat_id, progress, "⚠️ 该 115 分享目录为空，没有可转存的文件。", None)
            return

        hints = [active_share.raw_hint, peek.title, *(item.name for item in peek.items[:15])]
        recommended = recommend_target_library(hints)
        log_event(
            self._log,
            logging.INFO,
            "openlist.share.peek_ok",
            share_code=active_share.code,
            items=len(peek.items),
            recommended=recommended,
        )
        session = ShareSession(link=active_share, peek=peek, recommended=recommended)
        token = self._prune_and_put(self._shares, session)
        text, buttons = render_share_card(self._ol, token, session)
        await self._edit_or_send(chat_id, progress, text, buttons)

    async def _open_magnet_card(self, chat_id: int, magnets: list[ParsedMagnet]) -> None:
        adult_count = sum(1 for item in magnets if item.is_adult)
        recommended = "adult" if adult_count > 0 else "cinema"
        codes = {item.adult_code for item in magnets if item.adult_code}
        if len(magnets) == 1:
            selected = {0}
        elif recommended == "adult" and len(codes) >= 2:
            selected = set(range(min(len(magnets), 20)))
        else:
            selected = {0}
        session = MagnetSession(magnets=magnets[:20], recommended=recommended, selected=selected)
        token = self._prune_and_put(self._magnets, session)
        text, buttons = render_magnet_card(self._ol, token, session)
        await self._client.send_message(chat_id, text, buttons=buttons, link_preview=False)

    async def search_and_reply(self, chat_id: int, query: str) -> None:
        clean = (query or "").strip()
        if not clean:
            self._awaiting_search.add(int(chat_id))
            await self._client.send_message(
                chat_id,
                "🔍 请直接发送要搜索的**片名或关键词**（将调用 PPEEopenlist 内置 PanSou 115 + BT 检索）：",
                buttons=[[Button.inline("✕ 取消", b"ui:ol:f:can")]],
                link_preview=False,
            )
            return
        progress = await self._client.send_message(
            chat_id,
            f"🔍 正在通过 PPEEopenlist 搜索「{short_text(clean, 30)}」…",
            link_preview=False,
        )
        try:
            result = await self._ol.search_resources(clean)
        except OpenListApiError as exc:
            await self._edit_or_send(chat_id, progress, f"⚠️ 找资源失败：{exc}", None)
            return
        except Exception as exc:  # noqa: BLE001
            log_event(self._log, logging.WARNING, "openlist.search.exception", exception_type=type(exc).__name__)
            await self._edit_or_send(chat_id, progress, "⚠️ 站内找资源暂时不可用，请稍后重试。", None)
            return

        hits = [item for item in (result.get("items") or []) if isinstance(item, dict) and item.get("url")][:8]
        in_lib = [item for item in (result.get("in_library") or []) if isinstance(item, dict)]
        session = SearchSession(query=clean, hits=hits, in_library=in_lib)
        token = self._prune_and_put(self._searches, session)
        text, buttons = render_search_card(token, session)
        await self._edit_or_send(chat_id, progress, text, buttons)

    async def handle_pending_text(self, chat_id: int, raw_text: str) -> bool:
        cid = int(chat_id)
        if cid in self._awaiting_search:
            self._awaiting_search.discard(cid)
            await self.search_and_reply(cid, raw_text)
            return True
        pending_entry = self._awaiting_share_pwd.get(cid)
        if pending_entry is not None:
            ts, pending_share = pending_entry
            if time.monotonic() - ts > 600.0:
                self._awaiting_share_pwd.pop(cid, None)
                return False
            if has_ppee_cloud_links(raw_text):
                self._awaiting_share_pwd.pop(cid, None)
                return False
            code_reply = extract_share_password_reply(raw_text)
            if code_reply:
                self._awaiting_share_pwd.pop(cid, None)
                updated = Share115Link(
                    code=pending_share.code,
                    password=code_reply,
                    url=pending_share.url,
                    raw_hint=pending_share.raw_hint,
                )
                await self._open_share_card(cid, updated)
                return True
        return False

    # ------------------------------------------------------ callback dispatch
    async def handle_action(
        self,
        chat_id: int,
        sender_id: int,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        """Handle ``ui:ol:*`` callbacks. Returns ``(toast, optional_view, already_answered)``."""

        del sender_id
        if not parts or parts[0] == "home":
            return ("", await self.render_hub(), False)
        sub = parts[0]

        if sub == "cls":
            tok = parts[1] if len(parts) > 1 else ""
            self._shares.pop(tok, None)
            self._magnets.pop(tok, None)
            self._searches.pop(tok, None)
            return ("已关闭", ("已关闭解析卡片。", [[Button.inline("⌂ 返回控制台", b"ui:home")]]), False)

        if sub == "clean":
            await event.answer("🧹 正在清理 115 已完成/失败的离线记录…")
            try:
                res = await self._ol.clean_115_offline(all_tasks=False)
                note = (
                    f"🧹 已清理 **{int(res.get('removed') or 0)}** 条 115 离线记录"
                    f"（保留进行中 {int(res.get('kept') or 0)} 条）。"
                )
            except OpenListApiError as exc:
                note = f"⚠️ 清理失败：{exc}"
            return ("", await self.render_hub(note=note), True)

        if sub == "f":
            return await self._handle_search_action(chat_id, parts[1:], event)
        if sub == "s":
            return await self._handle_share_action(chat_id, parts[1:], event)
        if sub == "m":
            return await self._handle_magnet_action(parts[1:], event)
        return ("", None, False)

    # --------------------------------------------------------- share actions
    async def _execute_share_save(
        self,
        session: ShareSession,
        token: str,
        target_key: str,
        chosen_items: list[Share115Item],
        event,
        *,
        already_answered: bool = False,
        prefix_note: str = "",
        dir_id_override: str | None = None,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        target_path = self._ol.path_for(target_key)
        target_label = self._ol.label_for(target_key)
        ids = [item.item_id for item in chosen_items]
        if not ids:
            return ("请先勾选要转存的项目", render_share_card(self._ol, token, session), already_answered)

        if not already_answered:
            await event.answer(f"⚡ 正在存入 {target_label} ({len(ids)}项)…")
        session.status_note = f"⚡ **正在转存 {len(ids)} 项到 `{target_path}`…**"
        try:
            t_wait, b_wait = render_share_card(self._ol, token, session)
            await event.edit(t_wait, buttons=b_wait, link_preview=False)
        except Exception:  # noqa: BLE001
            pass

        cur_dir = dir_id_override if dir_id_override is not None else (session.dir_stack[-1][0] if session.dir_stack else "")
        try:
            saved = await self._ol.save_115_share(
                session.link.canonical_url,
                path=target_path,
                ids=ids,
                dir_id=cur_dir,
            )
        except OpenListApiError as exc:
            log_event(
                self._log,
                logging.WARNING,
                "openlist.share.save_failed",
                share_code=session.link.code,
                target=target_key,
                api_code=exc.code,
                reason=str(exc)[:140],
            )
            session.status_note = f"⚠️ 转存失败：{exc}"
            return ("", render_share_card(self._ol, token, session), True)
        except Exception as exc:  # noqa: BLE001
            log_event(
                self._log,
                logging.WARNING,
                "openlist.share.save_exception",
                share_code=session.link.code,
                target=target_key,
                exception_type=type(exc).__name__,
            )
            session.status_note = f"⚠️ 转存失败（{type(exc).__name__}）"
            return ("", render_share_card(self._ol, token, session), True)

        loose_stem = ""
        if target_key == "cinema" and all(not it.is_dir for it in chosen_items):
            first_video = next((it.name for it in chosen_items if is_video_filename(it.name)), "")
            if first_video:
                loose_stem = video_stem_hint(first_video)

        session.last_save = ShareUndoRecord(
            target_key=target_key,
            target_path=target_path,
            item_names=tuple(item.name for item in chosen_items if item.name),
            ids=tuple(ids),
            dir_id=cur_dir,
            loose_video_stem=loose_stem,
            saved_count=saved,
        )
        log_event(
            self._log,
            logging.INFO,
            "openlist.share.save_ok",
            share_code=session.link.code,
            target=target_key,
            saved=saved,
        )
        follow = (
            "✨ PPEEopenlist 已触发 TMDB 海报与自动整理命名"
            if target_key == "cinema"
            else "✨ 将由 PPEEopenlist 私密片库自动扫描刮削与命名"
        )
        session.picking = False
        session.selected_ids.clear()
        head = f"{prefix_note}\n" if prefix_note else ""
        session.status_note = (
            f"{head}✅ **已秒存 {saved} 项到 `{target_path}`**\n"
            f"{follow}\n"
            "若选错分类，可点下方 **↩️ 撤销** 立即删除或一键改存另一库。"
        )
        return ("", render_share_card(self._ol, token, session), True)

    async def _undo_share_save(self, session: ShareSession) -> tuple[bool, str, ShareUndoRecord | None]:
        undo = session.last_save
        if undo is None:
            return (False, "没有可撤销的入库记录。", None)

        to_remove = list(undo.item_names)
        if undo.loose_video_stem and undo.target_key == "cinema" and hasattr(self._ol, "list_names"):
            try:
                existing = await self._ol.list_names(undo.target_path, refresh=True)
                stem = undo.loose_video_stem
                matched_folders = [n for n in existing if n == stem or n.startswith(f"{stem} (")]
                if matched_folders:
                    to_remove = [matched_folders[-1]]
                else:
                    direct_hits = [n for n in undo.item_names if n in existing]
                    if direct_hits:
                        to_remove = direct_hits
            except Exception:  # noqa: BLE001
                pass

        if not to_remove:
            session.last_save = None
            return (False, "无法定位刚存入的文件名，请在 PPEEopenlist 手动检查。", undo)

        try:
            await self._ol.remove(undo.target_path, to_remove)
        except OpenListApiError as exc:
            log_event(
                self._log,
                logging.WARNING,
                "openlist.share.undo_failed",
                share_code=session.link.code,
                target=undo.target_key,
                api_code=exc.code,
                reason=str(exc)[:140],
            )
            return (False, f"⚠️ 撤销删除失败：{exc}", undo)
        except Exception as exc:  # noqa: BLE001
            log_event(
                self._log,
                logging.WARNING,
                "openlist.share.undo_exception",
                share_code=session.link.code,
                exception_type=type(exc).__name__,
            )
            return (False, f"⚠️ 撤销失败（{type(exc).__name__}）", undo)

        if undo.target_key == "cinema" and hasattr(self._ol, "mark_organize"):
            try:
                await self._ol.mark_organize([f"{undo.target_path}/{n}" for n in to_remove], pending=False)
            except Exception:  # noqa: BLE001
                pass

        session.last_save = None
        log_event(
            self._log,
            logging.INFO,
            "openlist.share.undo_ok",
            share_code=session.link.code,
            target=undo.target_key,
            removed=len(to_remove),
        )
        return (True, f"↩️ **已撤销入库**：已从 `{undo.target_path}` 删除 {len(to_remove)} 项。", undo)

    async def _handle_share_action(
        self,
        chat_id: int,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        if parts and parts[0] == "pwc":
            self._awaiting_share_pwd.pop(int(chat_id), None)
            return ("已取消", ("已取消输入 115 访问码。", [[Button.inline("⌂ 返回控制台", b"ui:home")]]), False)
        if len(parts) < 2:
            return ("", None, False)
        act, token = parts[0], parts[1]
        session: ShareSession | None = self._get(self._shares, token)
        if session is None:
            return ("解析已过期，请重新发送 115 分享链接", None, False)

        if act == "pk":
            session.picking = True
            return ("进入挑文件模式", render_share_card(self._ol, token, session), False)
        if act == "ov":
            session.picking = False
            return ("", render_share_card(self._ol, token, session), False)
        if act == "p" and len(parts) >= 3:
            session.page = max(0, int(parts[2]))
            return ("", render_share_card(self._ol, token, session), False)
        if act == "all":
            session.selected_ids = {item.item_id for item in session.peek.items}
            return (f"已选本层 {len(session.selected_ids)} 项", render_share_card(self._ol, token, session), False)
        if act == "t" and len(parts) >= 3:
            idx = int(parts[2])
            if 0 <= idx < len(session.peek.items):
                item_id = session.peek.items[idx].item_id
                if item_id in session.selected_ids:
                    session.selected_ids.discard(item_id)
                else:
                    session.selected_ids.add(item_id)
            return ("", render_share_card(self._ol, token, session), False)
        if act == "cd" and len(parts) >= 3:
            idx = int(parts[2])
            if 0 <= idx < len(session.peek.items) and session.peek.items[idx].is_dir:
                folder = session.peek.items[idx]
                await event.answer(f"📂 正在打开 {folder.name[:20]}…")
                try:
                    sub_peek = await self._ol.peek_115_share(session.link.canonical_url, dir_id=folder.item_id)
                    session.dir_stack.append((folder.item_id, folder.name))
                    session.peek = sub_peek
                    session.selected_ids.clear()
                    session.page = 0
                    session.status_note = ""
                except OpenListApiError as exc:
                    session.status_note = f"⚠️ 打开目录失败：{exc}"
                return ("", render_share_card(self._ol, token, session), True)
            return ("", render_share_card(self._ol, token, session), False)
        if act == "up":
            if session.dir_stack:
                session.dir_stack.pop()
                parent_id = session.dir_stack[-1][0] if session.dir_stack else ""
                await event.answer("⬆ 返回上一级目录…")
                try:
                    session.peek = await self._ol.peek_115_share(session.link.canonical_url, dir_id=parent_id)
                    session.selected_ids.clear()
                    session.page = 0
                    session.status_note = ""
                except OpenListApiError as exc:
                    session.status_note = f"⚠️ 返回失败：{exc}"
                return ("", render_share_card(self._ol, token, session), True)
            session.picking = False
            return ("", render_share_card(self._ol, token, session), False)
        if act == "un":
            await event.answer("↩️ 正在撤销并删除刚存入的文件…")
            _ok, msg, _prev = await self._undo_share_save(session)
            session.status_note = msg
            return ("", render_share_card(self._ol, token, session), True)
        if act == "mv" and len(parts) >= 3:
            new_target = "adult" if parts[2] == "a" else "cinema"
            await event.answer(f"🔀 正在撤回并改存到 {self._ol.label_for(new_target)}…")
            prev = session.last_save
            ok, msg, _ = await self._undo_share_save(session)
            if not ok or prev is None:
                session.status_note = msg
                return ("", render_share_card(self._ol, token, session), True)
            by_id = {it.item_id: it for it in session.peek.items}
            items_to_save = [
                by_id.get(item_id) or Share115Item(item_id=item_id, name=name, is_dir=False, size_bytes=0)
                for item_id, name in zip(prev.ids, prev.item_names + ("",) * len(prev.ids))
            ]
            return await self._execute_share_save(
                session,
                token,
                new_target,
                items_to_save,
                event,
                already_answered=True,
                prefix_note=f"↩️ 已从 `{prev.target_path}` 撤回",
                dir_id_override=prev.dir_id,
            )
        if act in {"sa", "ss"} and len(parts) >= 3:
            target_key = "adult" if parts[2] == "a" else "cinema"
            chosen_items = (
                list(session.peek.items)
                if act == "sa"
                else [item for item in session.peek.items if item.item_id in session.selected_ids]
            )
            return await self._execute_share_save(session, token, target_key, chosen_items, event)
        return ("", None, False)

    # -------------------------------------------------------- magnet actions
    async def _execute_magnet_submit(
        self,
        session: MagnetSession,
        token: str,
        target_code: str,
        chosen: list[ParsedMagnet],
        event,
        *,
        clean_first: bool = False,
        already_answered: bool = False,
        prefix_note: str = "",
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        target_key = "adult" if target_code == "a" else "cinema"
        target_path = self._ol.path_for(target_key)
        target_label = self._ol.label_for(target_key)

        if clean_first:
            if not already_answered:
                await event.answer("🧹 正在清理 115 历史离线记录并重试…")
            session.status_note = "🧹 **正在清理 115 已完成/失败离线记录…**"
            session.retry_clean_target = ""
            try:
                t_wait, b_wait = render_magnet_card(self._ol, token, session)
                await event.edit(t_wait, buttons=b_wait, link_preview=False)
            except Exception:  # noqa: BLE001
                pass
            try:
                await self._ol.clean_115_offline(all_tasks=False)
            except OpenListApiError as exc:
                session.status_note = f"⚠️ 清理离线记录失败：{exc}"
                return ("", render_magnet_card(self._ol, token, session), True)
        else:
            if not already_answered:
                await event.answer(f"⚡ 正在提交 {len(chosen)} 条离线到 {target_label}…")
            session.status_note = f"⚡ **正在提交 {len(chosen)} 条磁力到 `{target_path}`…**"
            session.retry_clean_target = ""
            try:
                t_wait, b_wait = render_magnet_card(self._ol, token, session)
                await event.edit(t_wait, buttons=b_wait, link_preview=False)
            except Exception:  # noqa: BLE001
                pass

        folder_name = ""
        mark_org = target_key == "cinema"
        if len(chosen) == 1:
            if target_key == "adult":
                folder_name = chosen[0].adult_code or suggest_cinema_folder(chosen[0].title)
            else:
                folder_name = suggest_cinema_folder(chosen[0].title)

        try:
            res = await self._ol.submit_offline(
                target_path,
                [m.url for m in chosen],
                create_folder_name=folder_name,
                mark_organize=mark_org,
            )
        except OpenListApiError as exc:
            log_event(
                self._log,
                logging.WARNING,
                "openlist.magnet.submit_failed",
                target=target_key,
                count=len(chosen),
                api_code=exc.code,
                already_exists=exc.already_exists,
                reason=str(exc)[:140],
            )
            session.status_note = f"⚠️ 提交失败：{exc}"
            if exc.already_exists:
                session.retry_clean_target = target_code
            return ("", render_magnet_card(self._ol, token, session), True)
        except Exception as exc:  # noqa: BLE001
            log_event(
                self._log,
                logging.WARNING,
                "openlist.magnet.submit_exception",
                target=target_key,
                count=len(chosen),
                exception_type=type(exc).__name__,
            )
            session.status_note = f"⚠️ 提交离线失败（{type(exc).__name__}）"
            return ("", render_magnet_card(self._ol, token, session), True)

        session.last_submit = MagnetUndoRecord(
            target_key=target_key,
            base_path=target_path,
            target_path=res.target_path,
            folder_created=res.folder_created,
            marked_organize=res.marked_organize,
            urls=tuple(m.url for m in chosen),
            submitted=res.submitted,
        )
        log_event(
            self._log,
            logging.INFO,
            "openlist.magnet.submit_ok",
            target=target_key,
            submitted=res.submitted,
            tool=res.tool,
            folder_created=bool(res.folder_created),
        )
        tail = (
            "✨ 115 云端离线完成后，PPEEopenlist 将自动 TMDB 整理命名与配海报"
            if target_key == "cinema"
            else "✨ 115 云端离线完成后，将自动进入私密片库刮削封面与番号命名"
        )
        head = f"{prefix_note}\n" if prefix_note else ""
        session.status_note = (
            f"{head}✅ **已提交 {res.submitted} 条离线（{res.tool}）**\n"
            f"路径：`{res.target_path}`\n{tail}\n"
            "若选错分类，可点下方 **↩️ 撤销** 删除本次目录并清记录，或一键改投另一库。"
        )
        return ("", render_magnet_card(self._ol, token, session), True)

    async def _undo_magnet_submit(self, session: MagnetSession) -> tuple[bool, str, MagnetUndoRecord | None]:
        undo = session.last_submit
        if undo is None:
            return (False, "没有可撤销的离线记录。", None)

        if undo.marked_organize and undo.folder_created and hasattr(self._ol, "mark_organize"):
            try:
                await self._ol.mark_organize([undo.target_path], pending=False)
            except Exception:  # noqa: BLE001
                pass

        removed_dir = False
        if undo.folder_created and hasattr(self._ol, "remove"):
            try:
                await self._ol.remove(undo.base_path, [undo.folder_created])
                removed_dir = True
            except OpenListApiError as exc:
                log_event(
                    self._log,
                    logging.WARNING,
                    "openlist.magnet.undo_remove_failed",
                    target=undo.target_key,
                    api_code=exc.code,
                    reason=str(exc)[:140],
                )
                return (False, f"⚠️ 撤销删除目录失败：{exc}", undo)

        cleaned_cnt = 0
        if hasattr(self._ol, "clean_115_offline"):
            try:
                cl = await self._ol.clean_115_offline(all_tasks=False)
                cleaned_cnt = int((cl or {}).get("removed") or 0)
            except Exception:  # noqa: BLE001
                pass

        session.last_submit = None
        log_event(
            self._log,
            logging.INFO,
            "openlist.magnet.undo_ok",
            target=undo.target_key,
            removed_dir=removed_dir,
            cleaned_records=cleaned_cnt,
        )
        if removed_dir:
            msg = (
                f"↩️ **已撤销本次离线**：已删除目录 `{undo.target_path}`"
                f"并清理 {cleaned_cnt} 条已完成离线记录（若 115 仍在下载中，请在 115 离线列表顺手取消）。"
            )
        else:
            msg = (
                f"↩️ **已清理 {cleaned_cnt} 条 115 已完成离线记录**"
                "（多条批量未单独建目录，为保护原有片库未批量删文件）。"
            )
        return (True, msg, undo)

    async def _handle_magnet_action(
        self,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        if len(parts) < 2:
            return ("", None, False)
        act, token = parts[0], parts[1]
        session: MagnetSession | None = self._get(self._magnets, token)
        if session is None:
            return ("解析已过期，请重新发送磁力链接", None, False)

        if act == "t" and len(parts) >= 3:
            idx = int(parts[2])
            if 0 <= idx < len(session.magnets):
                if idx in session.selected:
                    session.selected.discard(idx)
                else:
                    session.selected.add(idx)
            return ("", render_magnet_card(self._ol, token, session), False)
        if act == "all":
            session.selected = set(range(len(session.magnets)))
            return (f"已全选 {len(session.selected)} 条", render_magnet_card(self._ol, token, session), False)
        if act == "un":
            await event.answer("↩️ 正在撤销本次离线并清理目录…")
            _ok, msg, _prev = await self._undo_magnet_submit(session)
            session.status_note = msg
            return ("", render_magnet_card(self._ol, token, session), True)
        if act == "mv" and len(parts) >= 3:
            new_code = parts[2]
            new_label = self._ol.label_for("adult" if new_code == "a" else "cinema")
            await event.answer(f"🔀 正在撤回并改投到 {new_label}…")
            prev = session.last_submit
            ok, msg, _ = await self._undo_magnet_submit(session)
            if not ok or prev is None:
                session.status_note = msg
                return ("", render_magnet_card(self._ol, token, session), True)
            chosen = [session.magnets[i] for i in sorted(session.selected) if 0 <= i < len(session.magnets)]
            if not chosen:
                chosen = session.magnets[:1]
            return await self._execute_magnet_submit(
                session,
                token,
                new_code,
                chosen,
                event,
                clean_first=False,
                already_answered=True,
                prefix_note=f"↩️ 已从 `{prev.target_path}` 撤回",
            )
        if act in {"go", "cl"} and len(parts) >= 3:
            chosen = [session.magnets[i] for i in sorted(session.selected) if 0 <= i < len(session.magnets)]
            if not chosen:
                return ("请至少选择 1 条磁力链接", render_magnet_card(self._ol, token, session), False)
            return await self._execute_magnet_submit(
                session,
                token,
                parts[2],
                chosen,
                event,
                clean_first=(act == "cl"),
            )
        return ("", None, False)

    # -------------------------------------------------------- search actions
    async def _handle_search_action(
        self,
        chat_id: int,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        if not parts:
            return ("", None, False)
        act = parts[0]
        if act == "ask":
            self._awaiting_search.add(int(chat_id))
            return (
                "请直接回复片名",
                (
                    "**🔍 PPEEopenlist 站内找资源**\n──────────────────\n"
                    "直接发送要搜的**电影 / 剧集 / 综艺片名**（也可随时发 `/find 片名`），"
                    "将并发检索 115 盘搜与免验证 BT 源，选中后再自选存入影视库或长视频。",
                    [[Button.inline("✕ 取消", b"ui:ol:f:can")]],
                ),
                False,
            )
        if act == "can":
            self._awaiting_search.discard(int(chat_id))
            return ("已取消", await self.render_hub(), False)
        if act in {"op", "sv"} and len(parts) >= 3:
            token, idx = parts[1], int(parts[2])
            session: SearchSession | None = self._get(self._searches, token)
            if session is None:
                return ("搜索结果已过期，请重新搜索", None, False)
            if not 0 <= idx < len(session.hits):
                return ("条目不存在", render_search_card(token, session), False)
            hit = session.hits[idx]
            url = str(hit.get("url") or "").strip()
            title = str(hit.get("title") or session.query).strip()
            await event.answer(f"正在打开 #{idx + 1} 选择存入位置…")
            handled = await self.handle_cloud_links(chat_id, f"{title}\n{url}")
            if not handled:
                session.status_note = f"⚠️ 条目 #{idx + 1} 不是有效的 115 分享或磁力链接。"
            else:
                session.status_note = f"👇 已打开 #{idx + 1}，请在下方卡片选择存入 **影视库** 或 **Yello/长视频**。"
            return ("", render_search_card(token, session), True)
        return ("", None, False)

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
