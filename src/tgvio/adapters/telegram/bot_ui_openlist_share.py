"""115 share inspection, batch pagination, duplicate check, explicit save, and Undo mixin."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from telethon import Button

from tgvio.adapters.openlist_client import OpenListApiError, Share115Item
from tgvio.domain.ppee_links import Share115Link, recommend_target_library
from tgvio.observability import log_event

from .bot_ui_openlist_views import (
    ShareBatchSession,
    ShareSession,
    ShareUndoRecord,
    is_video_filename,
    render_share_batch_card,
    render_share_card,
    short_text,
    video_stem_hint,
)


class OpenListShareMixin:
    """Handles 115 share links, batch pagination, pre-save duplicate hints, and exact Undo."""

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
            await self._edit_or_send(chat_id, progress, f"ℹ️ 115 分享（`{active_share.code}`）内容为空或已失效。", None)
            return

        hint_texts = [peek.title, active_share.raw_hint, *(it.name for it in peek.items[:6])]
        recommended = recommend_target_library(hint_texts)
        owned_hints = await self._check_library_duplicates(hint_texts)
        log_event(
            self._log,
            logging.INFO,
            "openlist.share.peek_ok",
            share_code=active_share.code,
            items=len(peek.items),
            recommended=recommended,
        )
        session = ShareSession(
            link=active_share,
            peek=peek,
            recommended=recommended,
            owned_hints=tuple(owned_hints),
            chat_id=cid,
            message=progress,
        )
        token = self._prune_and_put(self._shares, session)
        text, buttons = render_share_card(self._ol, token, session, stealth=self.stealth_enabled)
        session.message = await self._edit_or_send(chat_id, progress, text, buttons)

    async def _open_share_batch_card(self, chat_id: int, shares: list[Share115Link]) -> None:
        session = ShareBatchSession(shares=tuple(shares[:25]), page=0)
        token = self._prune_and_put(self._share_batches, session)
        text, buttons = render_share_batch_card(token, session, stealth=self.stealth_enabled)
        await self._client.send_message(chat_id, text, buttons=buttons, link_preview=False)

    async def _execute_share_save(
        self,
        chat_id: int,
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
            t_wait, b_wait = render_share_card(self._ol, token, session, stealth=self.stealth_enabled)
            await event.edit(t_wait, buttons=b_wait, link_preview=False)
        except Exception:  # noqa: BLE001
            pass

        cur_dir = dir_id_override if dir_id_override is not None else (session.dir_stack[-1][0] if session.dir_stack else "")
        landed_names: list[str] = []
        made_dir = False
        try:
            if hasattr(self._ol, "save_115_share_with_names"):
                saved, landed_names, made_dir = await self._ol.save_115_share_with_names(
                    session.link.canonical_url,
                    path=target_path,
                    ids=ids,
                    dir_id=cur_dir,
                )
            else:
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
            return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), True)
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
            return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), True)

        if target_key == "adult" and hasattr(self._ol, "invalidate_adult_cache"):
            self._ol.invalidate_adult_cache()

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
            landed_names=tuple(landed_names),
            made_dir=made_dir,
        )
        session.organize_note = "⏳ 等待 TMDB 整理结果…" if target_key == "cinema" else ""
        session.redacted = False
        session.media_path = ""
        session.tmdb_token = ""
        session.tmdb_candidates = ()
        if target_key == "cinema":
            watch_targets = tuple(landed_names) or tuple(item.name for item in chosen_items if item.name)
            self._schedule_organize_receipt(chat_id, token, "share", watch_names=watch_targets)
        elif target_key == "adult" and self.stealth_enabled:
            self._schedule_stealth_redact(chat_id, token, "share")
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
            else ("✨ 已归档至 `/@space/扩展库`（稍后自动隐身脱敏）" if self.stealth_enabled else "✨ 将由 PPEEopenlist 私密片库自动扫描刮削与命名")
        )
        session.picking = False
        session.selected_ids.clear()
        head = f"{prefix_note}\n" if prefix_note else ""
        shown_path = "/@space/扩展库" if (target_key == "adult" and self.stealth_enabled) else target_path
        session.status_note = (
            f"{head}✅ **已秒存 {saved} 项到 `{shown_path}`**\n"
            f"{follow}\n"
            "若选错分类，可点下方 **↩️ 撤销** 立即删除或一键改存另一库。"
        )
        return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), True)

    async def _undo_share_save(self, session: ShareSession) -> tuple[bool, str, ShareUndoRecord | None]:
        undo = session.last_save
        if undo is None:
            return (False, "没有可撤销的入库记录。", None)

        to_remove = list(undo.landed_names) if undo.landed_names else list(undo.item_names)
        if not undo.landed_names and undo.loose_video_stem and undo.target_key == "cinema" and hasattr(self._ol, "list_names"):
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
        if undo.target_key == "adult" and hasattr(self._ol, "invalidate_adult_cache"):
            self._ol.invalidate_adult_cache()

        session.last_save = None
        session.organize_note = ""
        session.redacted = False
        session.media_path = ""
        session.tmdb_token = ""
        session.tmdb_candidates = ()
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
            return ("进入挑文件模式", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), False)
        if act == "ov":
            session.picking = False
            return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), False)
        if act == "p" and len(parts) >= 3:
            session.page = max(0, int(parts[2]))
            return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), False)
        if act == "all":
            session.selected_ids = {item.item_id for item in session.peek.items}
            return (f"已选本层 {len(session.selected_ids)} 项", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), False)
        if act == "t" and len(parts) >= 3:
            idx = int(parts[2])
            if 0 <= idx < len(session.peek.items):
                item_id = session.peek.items[idx].item_id
                if item_id in session.selected_ids:
                    session.selected_ids.discard(item_id)
                else:
                    session.selected_ids.add(item_id)
            return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), False)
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
                return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), True)
            return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), False)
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
                return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), True)
            session.picking = False
            return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), False)
        if act == "un":
            await event.answer("↩️ 正在撤销并删除刚存入的文件…")
            _ok, msg, _prev = await self._undo_share_save(session)
            session.status_note = msg
            return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), True)
        if act == "mv" and len(parts) >= 3:
            new_target = "adult" if parts[2] == "a" else "cinema"
            await event.answer(f"🔀 正在撤回并改存到 {self._ol.label_for(new_target)}…")
            prev = session.last_save
            ok, msg, _ = await self._undo_share_save(session)
            if not ok or prev is None:
                session.status_note = msg
                return ("", render_share_card(self._ol, token, session, stealth=self.stealth_enabled), True)
            by_id = {it.item_id: it for it in session.peek.items}
            items_to_save = [
                by_id.get(item_id) or Share115Item(item_id=item_id, name=name, is_dir=False, size_bytes=0)
                for item_id, name in zip(prev.ids, prev.item_names + ("",) * len(prev.ids))
            ]
            return await self._execute_share_save(
                chat_id,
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
            return await self._execute_share_save(chat_id, session, token, target_key, chosen_items, event)
        return ("", None, False)

    async def _handle_share_batch_action(
        self,
        chat_id: int,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        if len(parts) < 2:
            return ("", None, False)
        act, token = parts[0], parts[1]
        session: ShareBatchSession | None = self._get(self._share_batches, token)
        if session is None:
            return ("批量分享卡片已过期，请重发链接", None, False)
        if act == "p" and len(parts) >= 3:
            session.page = max(0, int(parts[2]))
            return ("", render_share_batch_card(token, session, stealth=self.stealth_enabled), False)
        if act == "o" and len(parts) >= 3:
            idx = int(parts[2])
            if not (0 <= idx < len(session.shares)):
                return ("条目不存在", render_share_batch_card(token, session, stealth=self.stealth_enabled), False)
            await event.answer(f"正在打开 #{idx + 1} 预览…")
            await self._open_share_card(chat_id, session.shares[idx])
            return ("", None, True)
        if act in {"bc", "ba"}:
            target_key = "adult" if act == "ba" else "cinema"
            target_path = self._ol.path_for(target_key)
            target_lbl = "🗂 扩展库" if (target_key == "adult" and self.stealth_enabled) else self._ol.label_for(target_key)
            await event.answer(f"⚡ 正在整批存入 {target_lbl}…")
            saved_ok, failed_cnt = 0, 0
            for share in session.shares:
                try:
                    peek = await self._ol.peek_115_share(share.canonical_url)
                    ids = [it.item_id for it in peek.items if it.item_id]
                    if not ids:
                        continue
                    if hasattr(self._ol, "save_115_share_with_names"):
                        await self._ol.save_115_share_with_names(share.canonical_url, path=target_path, ids=ids)
                    else:
                        await self._ol.save_115_share(share.canonical_url, path=target_path, ids=ids)
                    saved_ok += 1
                except Exception:  # noqa: BLE001
                    failed_cnt += 1
                    continue
                await asyncio.sleep(0.2)
            if target_key == "adult" and saved_ok and hasattr(self._ol, "invalidate_adult_cache"):
                self._ol.invalidate_adult_cache()
            session.status_note = (
                f"✅ **整批转存完成**（{target_lbl}）：成功 {saved_ok} 条"
                + (f"，失败/需密码 {failed_cnt} 条（可点上方序号逐条处理）" if failed_cnt else "")
            )
            return ("", render_share_batch_card(token, session, stealth=self.stealth_enabled), True)
        return ("", None, False)
