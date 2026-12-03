"""Magnet selection, pre-save duplicate check, offline submission, and targeted Undo mixin."""

from __future__ import annotations

import logging
from typing import Any

from tgvio.adapters.openlist_client import OpenListApiError
from tgvio.domain.ppee_links import ParsedMagnet, suggest_cinema_folder
from tgvio.observability import log_event

from .bot_ui_openlist_views import (
    MagnetSession,
    MagnetUndoRecord,
    render_magnet_card,
)


class OpenListMagnetMixin:
    """Handles offline magnet cards, 10008 cleanup retry, targeted Undo, and organize receipt."""

    async def _clean_offline_for(self, *, all_tasks: bool = False, hashes: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
        if hashes:
            try:
                return await self._ol.clean_115_offline(all_tasks=all_tasks, hashes=list(hashes))
            except TypeError:
                pass
        return await self._ol.clean_115_offline(all_tasks=all_tasks)

    async def _open_magnet_card(
        self,
        chat_id: int,
        magnets: list[ParsedMagnet],
        *,
        search_meta: dict[str, tuple[str, int]] | None = None,
        owned_override: list[str] | None = None,
        edit_msg: Any = None,
    ) -> None:
        adult_count = sum(1 for item in magnets if item.is_adult)
        recommended = "adult" if adult_count > 0 else "cinema"
        codes = {item.adult_code for item in magnets if item.adult_code}
        if len(magnets) == 1:
            selected = {0}
        elif recommended == "adult" and len(codes) >= 2:
            selected = set(range(min(len(magnets), 20)))
        else:
            selected = {0}
        owned_hints = list(owned_override) if owned_override is not None else await self._check_library_duplicates([m.title for m in magnets[:6]])
        session = MagnetSession(
            magnets=magnets[:20],
            recommended=recommended,
            selected=selected,
            owned_hints=tuple(owned_hints),
            search_meta=dict(search_meta or {}),
            chat_id=int(chat_id),
            message=edit_msg,
        )
        token = self._prune_and_put(self._magnets, session)
        text, buttons = render_magnet_card(self._ol, token, session, stealth=self.stealth_enabled)
        session.message = await self._edit_or_send(chat_id, edit_msg, text, buttons)

    async def _execute_magnet_submit(
        self,
        chat_id: int,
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
        chosen_hashes = tuple(m.info_hash for m in chosen if m.info_hash)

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
                await self._clean_offline_for(all_tasks=False, hashes=chosen_hashes)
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

        if target_key == "adult" and hasattr(self._ol, "invalidate_adult_cache"):
            self._ol.invalidate_adult_cache()

        session.last_submit = MagnetUndoRecord(
            target_key=target_key,
            base_path=target_path,
            target_path=res.target_path,
            folder_created=res.folder_created,
            marked_organize=res.marked_organize,
            urls=tuple(m.url for m in chosen),
            submitted=res.submitted,
            info_hashes=chosen_hashes,
        )
        session.organize_note = "⏳ 等待 115 离线与 TMDB 整理结果…" if target_key == "cinema" else ""
        session.offline_note = ""
        session.dead_seed = False
        session.redacted = False
        session.media_path = ""
        session.tmdb_token = ""
        session.tmdb_candidates = ()
        self._schedule_offline_monitor(chat_id, token)
        if target_key == "cinema":
            watch_names = tuple(p for p in (res.folder_created, suggest_cinema_folder(chosen[0].title)) if p)
            self._schedule_organize_receipt(chat_id, token, "magnet", watch_names=watch_names)
        elif target_key == "adult" and self.stealth_enabled:
            self._schedule_stealth_redact(chat_id, token, "magnet")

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
            else ("✨ 已归档至 `/@space/扩展库`（稍后自动隐身脱敏）" if self.stealth_enabled else "✨ 115 云端离线完成后，将自动进入私密片库刮削封面与番号命名")
        )
        head = f"{prefix_note}\n" if prefix_note else ""
        shown_path = "/@space/扩展库" if (target_key == "adult" and self.stealth_enabled) else res.target_path
        session.status_note = (
            f"{head}✅ **已提交 {res.submitted} 条离线（{res.tool}）**\n"
            f"路径：`{shown_path}`\n{tail}\n"
            "若选错分类，可点下方 **↩️ 撤销** 删除本次目录并精准撤回对应任务，或一键改投另一库。"
        )
        return ("", render_magnet_card(self._ol, token, session, stealth=self.stealth_enabled), True)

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
                cl = await self._clean_offline_for(all_tasks=False, hashes=undo.info_hashes)
                cleaned_cnt = int((cl or {}).get("removed") or 0)
            except Exception:  # noqa: BLE001
                pass

        if undo.target_key == "adult" and hasattr(self._ol, "invalidate_adult_cache"):
            self._ol.invalidate_adult_cache()

        session.last_submit = None
        session.organize_note = ""
        session.offline_note = ""
        session.dead_seed = False
        session.redacted = False
        session.media_path = ""
        session.tmdb_token = ""
        session.tmdb_candidates = ()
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
                f"并清理 {cleaned_cnt} 条对应离线记录。"
            )
        else:
            msg = (
                f"↩️ **已清理 {cleaned_cnt} 条对应 115 离线记录**"
                "（多条批量未单独建目录，为保护原有片库未批量删文件）。"
            )
        return (True, msg, undo)

    async def _handle_magnet_action(
        self,
        chat_id: int,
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
            return ("", render_magnet_card(self._ol, token, session, stealth=self.stealth_enabled), False)
        if act == "all":
            session.selected = set(range(len(session.magnets)))
            return (f"已全选 {len(session.selected)} 条", render_magnet_card(self._ol, token, session, stealth=self.stealth_enabled), False)
        if act == "un":
            await event.answer("↩️ 正在撤销本次离线并清理目录…")
            _ok, msg, _prev = await self._undo_magnet_submit(session)
            session.status_note = msg
            return ("", render_magnet_card(self._ol, token, session, stealth=self.stealth_enabled), True)
        if act == "sw" and len(parts) >= 3:
            if len(session.magnets) <= 1:
                return ("暂无其他候选磁力源", render_magnet_card(self._ol, token, session, stealth=self.stealth_enabled), False)
            cur_max = max(session.selected) if session.selected else 0
            next_idx = (cur_max + 1) % len(session.magnets)
            await event.answer(f"🔄 正在撤回死种并切换至 #{next_idx + 1}…")
            ok, msg, _prev = await self._undo_magnet_submit(session)
            if not ok:
                session.status_note = msg
                return ("", render_magnet_card(self._ol, token, session, stealth=self.stealth_enabled), True)
            session.selected = {next_idx}
            return await self._execute_magnet_submit(
                chat_id,
                session,
                token,
                parts[2],
                [session.magnets[next_idx]],
                event,
                clean_first=False,
                already_answered=True,
                prefix_note=f"🔄 已撤回死种并切换候选 #{next_idx + 1}",
            )
        if act == "mv" and len(parts) >= 3:
            new_code = parts[2]
            new_label = self._ol.label_for("adult" if new_code == "a" else "cinema")
            await event.answer(f"🔀 正在撤回并改投到 {new_label}…")
            prev = session.last_submit
            ok, msg, _ = await self._undo_magnet_submit(session)
            if not ok or prev is None:
                session.status_note = msg
                return ("", render_magnet_card(self._ol, token, session, stealth=self.stealth_enabled), True)
            chosen = [session.magnets[i] for i in sorted(session.selected) if 0 <= i < len(session.magnets)]
            if not chosen:
                chosen = session.magnets[:1]
            return await self._execute_magnet_submit(
                chat_id,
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
                return ("请至少选择 1 条磁力链接", render_magnet_card(self._ol, token, session, stealth=self.stealth_enabled), False)
            return await self._execute_magnet_submit(
                chat_id,
                session,
                token,
                parts[2],
                chosen,
                event,
                clean_first=(act == "cl"),
            )
        return ("", None, False)
