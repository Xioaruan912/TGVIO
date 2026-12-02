"""Apple-inspired Telegram Bot UI for PPEEopenlist (115List) cloud workflows.

Handles:
- 115 Share link analysis, interactive file/season picking, and one-tap cloud
  transfer into ``影视库`` or ``Yello/长视频`` (with automatic TMDB organize).
- Magnet link & adult JAV/FC2 magnet parsing, tag/size ranking, smart target
  routing (``Yello/长视频`` vs ``影视库``), 115 Cloud offline submission, and
  one-tap 10008 stale-record cleanup & retry.
- PPEEopenlist Hub panel (115 quota, API health, auto-organize status, 115
  offline history cleaner, and built-in PanSou/BT resource search).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import secrets
import time
from typing import Any

from telethon import Button

from tgvio.adapters.openlist_client import (
    OpenListApiError,
    PPEEOpenListClient,
    Share115Item,
    Share115Peek,
)
from tgvio.adapters.telegram.bot_ui_pick import fmt_bytes
from tgvio.domain.ppee_links import (
    ParsedMagnet,
    Share115Link,
    extract_share_password_reply,
    has_ppee_cloud_links,
    parse_115_share_links,
    parse_adult_code,
    parse_magnets,
    recommend_target_library,
    suggest_cinema_folder,
)
from tgvio.observability import log_event

_CACHE_TTL_SECONDS = 3600.0
_CACHE_MAX_ENTRIES = 50
_PICK_PAGE_SIZE = 6


def _short(text: str, limit: int = 38) -> str:
    clean = " ".join((text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


@dataclass
class _ShareSession:
    link: Share115Link
    peek: Share115Peek
    recommended: str  # "cinema" | "adult"
    dir_stack: list[tuple[str, str]] = field(default_factory=list)  # [(dir_id, label)]
    page: int = 0
    selected_ids: set[str] = field(default_factory=set)
    picking: bool = False
    status_note: str = ""


@dataclass
class _MagnetSession:
    magnets: list[ParsedMagnet]
    recommended: str  # "cinema" | "adult"
    selected: set[int] = field(default_factory=set)
    status_note: str = ""
    retry_clean_target: str = ""  # "c" | "a" when 10008 occurred


@dataclass
class _SearchSession:
    query: str
    hits: list[dict[str, Any]]
    in_library: list[dict[str, Any]]
    status_note: str = ""


class BotOpenListUI:
    """In-Bot PPEEopenlist companion controller for 115 shares, magnets, and search."""

    def __init__(self, client, openlist: PPEEOpenListClient) -> None:
        self._client = client
        self._ol = openlist
        self._shares: dict[str, tuple[float, _ShareSession]] = {}
        self._magnets: dict[str, tuple[float, _MagnetSession]] = {}
        self._searches: dict[str, tuple[float, _SearchSession]] = {}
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
                f"🎬 影视库：`{self._ol.cinema_path}`",
                f"🔞 长视频：`{self._ol.adult_path}`",
                f"📱 短视频：`{self._ol.shorts_path}`",
            ]
        )

        try:
            org = await self._ol.organize_recent()
            active = org.get("active") or []
            recent = org.get("items") or []
            if active:
                names = "、".join(_short(str(a.get("path") or "").rsplit("/", 1)[-1], 16) for a in active[:2])
                lines.append(f"✨ 整理中：{len(active)} 个目录（{names}）")
            elif recent:
                last = recent[0]
                last_name = _short(str(last.get("path") or "").rsplit("/", 1)[-1], 22)
                tag = "✅ 已自动整理" if last.get("done") else "⏳ 待人工确认"
                lines.append(f"最近整理：{tag} · `{last_name}`")
        except Exception:  # noqa: BLE001
            pass

        if note:
            lines.append(f"──────────────────\n{note}")
        else:
            lines.append(
                "──────────────────\n"
                "直接把 **115 分享链接** 或 **磁力链接（支持番号/批量）** 发给我，自动识别入库目录并一键云端秒存/离线。"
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
        """Detect and open interactive cards for 115 shares and/or magnet links."""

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
        session = _ShareSession(link=active_share, peek=peek, recommended=recommended)
        token = self._prune_and_put(self._shares, session)
        text, buttons = self._render_share_card(token, session)
        await self._edit_or_send(chat_id, progress, text, buttons)

    async def _open_magnet_card(self, chat_id: int, magnets: list[ParsedMagnet]) -> None:
        adult_count = sum(1 for item in magnets if item.is_adult)
        recommended = "adult" if adult_count > 0 else "cinema"
        codes = {item.adult_code for item in magnets if item.adult_code}
        # Multi-magnet smart selection: batch of distinct JAV codes selects all; multiple rips of 1 title selects best #1
        if len(magnets) == 1:
            selected = {0}
        elif recommended == "adult" and len(codes) >= 2:
            selected = set(range(min(len(magnets), 20)))
        else:
            selected = {0}
        session = _MagnetSession(magnets=magnets[:20], recommended=recommended, selected=selected)
        token = self._prune_and_put(self._magnets, session)
        text, buttons = self._render_magnet_card(token, session)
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
            f"🔍 正在通过 PPEEopenlist 搜索「{_short(clean, 30)}」…",
            link_preview=False,
        )
        try:
            result = await self._ol.search_resources(clean)
        except OpenListApiError as exc:
            await self._edit_or_send(chat_id, progress, f"⚠️ 找资源失败：{exc}", None)
            return
        except Exception as exc:  # noqa: BLE001
            self._log.warning("openlist.search.failed type=%s", type(exc).__name__)
            await self._edit_or_send(chat_id, progress, "⚠️ 站内找资源暂时不可用，请稍后重试。", None)
            return

        hits = [item for item in (result.get("items") or []) if isinstance(item, dict) and item.get("url")][:8]
        in_lib = [item for item in (result.get("in_library") or []) if isinstance(item, dict)]
        session = _SearchSession(query=clean, hits=hits, in_library=in_lib)
        token = self._prune_and_put(self._searches, session)
        text, buttons = self._render_search_card(token, session)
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
            # If the user sent a brand new link, clear the pending password prompt and let normal parsing run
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

    # -------------------------------------------------------------- renderers
    def _render_share_card(self, token: str, session: _ShareSession) -> tuple[str, list[list[Any]]]:
        peek = session.peek
        rec_key = session.recommended
        rec_label = self._ol.label_for(rec_key)
        rec_path = self._ol.path_for(rec_key)
        total_size = sum(item.size_bytes for item in peek.items if not item.is_dir)
        size_part = f" · {fmt_bytes(total_size)}" if total_size else ""
        pwd_part = f" · 提取码 `{peek.password or session.link.password}`" if (peek.password or session.link.password) else ""
        title = _short(peek.title or session.link.raw_hint or f"分享 {peek.code}", 48)

        if not session.picking:
            lines = [
                f"**☁️ 115 分享解析** · 推荐 {rec_label}",
                "──────────────────",
                f"**名称**：{title}",
                f"**内容**：共 {len(peek.items)} 项{size_part}{pwd_part}",
                f"**推荐目录**：`{rec_path}`",
            ]
            preview_lines: list[str] = []
            for idx, item in enumerate(peek.items[:6], start=1):
                icon = "📁" if item.is_dir else "🎬"
                sz = f" · {fmt_bytes(item.size_bytes)}" if item.size_bytes else ""
                preview_lines.append(f"`{idx}.` {icon} {_short(item.name, 34)}{sz}")
            if preview_lines:
                lines.append("──────────────────")
                lines.extend(preview_lines)
                if len(peek.items) > 6:
                    lines.append(f"… 其余 {len(peek.items) - 6} 项可点「挑文件 / 选季」查看")
            if session.status_note:
                lines.append(f"──────────────────\n{session.status_note}")

            n = len(peek.items)
            c_btn = Button.inline(f"⚡ 秒存到 影视库 ({n}项)", f"ui:ol:s:sa:{token}:c".encode())
            a_btn = Button.inline(f"⚡ 秒存到 Yello/长视频 ({n}项)", f"ui:ol:s:sa:{token}:a".encode())
            alt_c = Button.inline("🎬 改存 影视库", f"ui:ol:s:sa:{token}:c".encode())
            alt_a = Button.inline("🔞 改存 Yello/长视频", f"ui:ol:s:sa:{token}:a".encode())
            primary = [a_btn] if rec_key == "adult" else [c_btn]
            secondary = [alt_c if rec_key == "adult" else alt_a, Button.inline("📂 挑文件 / 选季", f"ui:ol:s:pk:{token}".encode())]
            buttons: list[list[Any]] = [
                primary,
                secondary,
                [Button.inline("✕ 关闭", f"ui:ol:cls:{token}".encode())],
            ]
            return ("\n".join(lines), buttons)

        # Interactive file / season picker view
        crumb = " / ".join(label for _id, label in session.dir_stack)
        path_hdr = f"目录：`/{crumb}`" if crumb else f"根目录：`{title}`"
        total_items = len(peek.items)
        pages = max(1, (total_items + _PICK_PAGE_SIZE - 1) // _PICK_PAGE_SIZE)
        page = max(0, min(session.page, pages - 1))
        session.page = page
        start = page * _PICK_PAGE_SIZE
        chunk = peek.items[start : start + _PICK_PAGE_SIZE]
        lines = [
            f"**📂 115 挑文件 / 选季**（第 {page + 1}/{pages} 页）",
            path_hdr + (f" · 已选 **{len(session.selected_ids)}** 项" if session.selected_ids else ""),
            "──────────────────",
        ]
        for offset, item in enumerate(chunk, start=1):
            mark = "✓" if item.item_id in session.selected_ids else "○"
            icon = "📁" if item.is_dir else "🎬"
            sz = f" · {fmt_bytes(item.size_bytes)}" if item.size_bytes else ""
            lines.append(f"`{offset}.` {mark} {icon} {_short(item.name, 32)}{sz}")
        if session.status_note:
            lines.append(f"──────────────────\n{session.status_note}")

        buttons = []
        # Number toggle buttons (3 per row)
        t_row: list[Any] = []
        dir_row: list[Any] = []
        for offset, item in enumerate(chunk, start=1):
            abs_idx = start + offset - 1
            lbl = f"✓ {offset}" if item.item_id in session.selected_ids else f"{offset}"
            t_row.append(Button.inline(lbl, f"ui:ol:s:t:{token}:{abs_idx}".encode()))
            if len(t_row) == 3:
                buttons.append(t_row)
                t_row = []
            if item.is_dir and len(dir_row) < 3:
                dir_row.append(Button.inline(f"📁 进 #{offset}", f"ui:ol:s:cd:{token}:{abs_idx}".encode()))
        if t_row:
            buttons.append(t_row)
        if dir_row:
            buttons.append(dir_row)

        sel_n = len(session.selected_ids)
        if sel_n > 0:
            buttons.append(
                [
                    Button.inline(f"🎬 存影视库 ({sel_n})", f"ui:ol:s:ss:{token}:c".encode()),
                    Button.inline(f"🔞 存长视频 ({sel_n})", f"ui:ol:s:ss:{token}:a".encode()),
                ]
            )
        else:
            buttons.append([Button.inline("☑️ 全选本层", f"ui:ol:s:all:{token}".encode())])

        nav: list[Any] = []
        if page > 0:
            nav.append(Button.inline("‹ 上页", f"ui:ol:s:p:{token}:{page - 1}".encode()))
        if session.dir_stack:
            nav.append(Button.inline("⬆ 上一级", f"ui:ol:s:up:{token}".encode()))
        else:
            nav.append(Button.inline("‹ 概览", f"ui:ol:s:ov:{token}".encode()))
        if page + 1 < pages:
            nav.append(Button.inline("下页 ›", f"ui:ol:s:p:{token}:{page + 1}".encode()))
        buttons.append(nav)
        return ("\n".join(lines), buttons)

    def _render_magnet_card(self, token: str, session: _MagnetSession) -> tuple[str, list[list[Any]]]:
        magnets = session.magnets
        rec_key = session.recommended
        rec_path = self._ol.path_for(rec_key)
        header = "**🔞 成人磁力解析**" if rec_key == "adult" else "**🧲 影视磁力解析**"
        codes = list(dict.fromkeys(m.adult_code for m in magnets if m.adult_code))
        lines = [
            f"{header} · 共 {len(magnets)} 条",
            "──────────────────",
        ]
        if codes:
            code_str = " · ".join(f"`{c}`" for c in codes[:4]) + (" …" if len(codes) > 4 else "")
            lines.append(f"**识别番号**：{code_str}")
        lines.append(f"**推荐目录**：`{rec_path}`")
        lines.append("──────────────────")
        for idx, mag in enumerate(magnets[:6]):
            mark = "✓" if idx in session.selected else "○"
            tag_str = f" `[{'·'.join(mag.tags[:4])}]`" if mag.tags else ""
            sz_str = f" · {fmt_bytes(mag.size_bytes)}" if mag.size_bytes else ""
            prefix = f"`{idx + 1}.` {mark} " if len(magnets) > 1 else "• "
            lines.append(f"{prefix}{_short(mag.title, 38)}{sz_str}{tag_str}")
        if len(magnets) > 6:
            lines.append(f"… 共解析 {len(magnets)} 条（已选 {len(session.selected)} 条）")
        if session.status_note:
            lines.append(f"──────────────────\n{session.status_note}")

        buttons: list[list[Any]] = []
        if session.retry_clean_target:
            buttons.append(
                [
                    Button.inline(
                        "🧹 清 115 离线记录并立即重试",
                        f"ui:ol:m:cl:{token}:{session.retry_clean_target}".encode(),
                    )
                ]
            )
        if len(magnets) > 1:
            t_row: list[Any] = []
            for idx in range(min(len(magnets), 6)):
                lbl = f"✓ {idx + 1}" if idx in session.selected else f"{idx + 1}"
                t_row.append(Button.inline(lbl, f"ui:ol:m:t:{token}:{idx}".encode()))
                if len(t_row) == 3:
                    buttons.append(t_row)
                    t_row = []
            if t_row:
                buttons.append(t_row)

        sel_cnt = len(session.selected)
        cnt_suffix = f" ({sel_cnt}条)" if len(magnets) > 1 else ""
        a_primary = Button.inline(f"⚡ 离线到 Yello/长视频{cnt_suffix}", f"ui:ol:m:go:{token}:a".encode())
        c_primary = Button.inline(f"⚡ 离线到 影视库{cnt_suffix}", f"ui:ol:m:go:{token}:c".encode())
        a_alt = Button.inline("🔞 改存 Yello/长视频", f"ui:ol:m:go:{token}:a".encode())
        c_alt = Button.inline("🎬 改存 影视库", f"ui:ol:m:go:{token}:c".encode())

        if rec_key == "adult":
            buttons.append([a_primary])
            row2 = [c_alt]
        else:
            buttons.append([c_primary])
            row2 = [a_alt]
        if len(magnets) > 1:
            row2.append(Button.inline(f"☑️ 全选 ({len(magnets)})", f"ui:ol:m:all:{token}".encode()))
        row2.append(Button.inline("✕ 关闭", f"ui:ol:cls:{token}".encode()))
        buttons.append(row2)
        return ("\n".join(lines), buttons)

    def _render_search_card(self, token: str, session: _SearchSession) -> tuple[str, list[list[Any]]]:
        lines = [
            f"**🔍 站内找资源**：`{_short(session.query, 28)}`",
            "──────────────────",
        ]
        if session.in_library:
            owned = "、".join(_short(str(x.get("title") or x.get("name") or ""), 16) for x in session.in_library[:3])
            lines.append(f"📚 **片库已有**：{owned}（避免重复入库）")
        if not session.hits:
            lines.append("没有搜到可用资源，可换个关键词重试。")
        else:
            for idx, hit in enumerate(session.hits[:6], start=1):
                icon = "☁️115" if hit.get("kind") == "115" else "🧲"
                sz = hit.get("size_str") or (fmt_bytes(int(hit["size"])) if hit.get("size") else "")
                tags = hit.get("tags") or []
                tag_str = f" `[{'·'.join(str(t) for t in tags[:3])}]`" if tags else ""
                src = str(hit.get("source") or "")
                meta = " · ".join(part for part in (sz, src) if part)
                lines.append(f"`{idx}.` {icon} {_short(str(hit.get('title') or ''), 34)}\n    {meta}{tag_str}")
        if session.status_note:
            lines.append(f"──────────────────\n{session.status_note}")

        buttons: list[list[Any]] = []
        row: list[Any] = []
        for idx, hit in enumerate(session.hits[:6], start=1):
            act_icon = "☁️" if hit.get("kind") == "115" else "🧲"
            row.append(Button.inline(f"{act_icon} 存 #{idx}", f"ui:ol:f:sv:{token}:{idx - 1}".encode()))
            if len(row) == 3:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        buttons.append(
            [
                Button.inline("🔍 换个片名", b"ui:ol:f:ask"),
                Button.inline("‹ 115 助手", b"ui:ol:home"),
            ]
        )
        return ("\n".join(lines), buttons)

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
        session: _ShareSession | None = self._get(self._shares, token)
        if session is None:
            return ("解析已过期，请重新发送 115 分享链接", None, False)

        if act == "pk":
            session.picking = True
            return ("进入挑文件模式", self._render_share_card(token, session), False)
        if act == "ov":
            session.picking = False
            return ("", self._render_share_card(token, session), False)
        if act == "p" and len(parts) >= 3:
            session.page = max(0, int(parts[2]))
            return ("", self._render_share_card(token, session), False)
        if act == "all":
            session.selected_ids = {item.item_id for item in session.peek.items}
            return (f"已选本层 {len(session.selected_ids)} 项", self._render_share_card(token, session), False)
        if act == "t" and len(parts) >= 3:
            idx = int(parts[2])
            if 0 <= idx < len(session.peek.items):
                item_id = session.peek.items[idx].item_id
                if item_id in session.selected_ids:
                    session.selected_ids.discard(item_id)
                else:
                    session.selected_ids.add(item_id)
            return ("", self._render_share_card(token, session), False)
        if act == "cd" and len(parts) >= 3:
            idx = int(parts[2])
            if 0 <= idx < len(session.peek.items) and session.peek.items[idx].is_dir:
                folder = session.peek.items[idx]
                await event.answer(f"📂 正在打开 {folder.name[:20]}…")
                try:
                    sub_peek = await self._ol.peek_115_share(
                        session.link.canonical_url,
                        dir_id=folder.item_id,
                    )
                    session.dir_stack.append((folder.item_id, folder.name))
                    session.peek = sub_peek
                    session.selected_ids.clear()
                    session.page = 0
                    session.status_note = ""
                except OpenListApiError as exc:
                    session.status_note = f"⚠️ 打开目录失败：{exc}"
                return ("", self._render_share_card(token, session), True)
            return ("", self._render_share_card(token, session), False)
        if act == "up":
            if session.dir_stack:
                session.dir_stack.pop()
                parent_id = session.dir_stack[-1][0] if session.dir_stack else ""
                await event.answer("⬆ 返回上一级目录…")
                try:
                    session.peek = await self._ol.peek_115_share(
                        session.link.canonical_url,
                        dir_id=parent_id,
                    )
                    session.selected_ids.clear()
                    session.page = 0
                    session.status_note = ""
                except OpenListApiError as exc:
                    session.status_note = f"⚠️ 返回失败：{exc}"
                return ("", self._render_share_card(token, session), True)
            session.picking = False
            return ("", self._render_share_card(token, session), False)
        if act in {"sa", "ss"} and len(parts) >= 3:
            target_key = "adult" if parts[2] == "a" else "cinema"
            target_path = self._ol.path_for(target_key)
            target_label = self._ol.label_for(target_key)
            ids = (
                [item.item_id for item in session.peek.items]
                if act == "sa"
                else [item.item_id for item in session.peek.items if item.item_id in session.selected_ids]
            )
            if not ids:
                return ("请先勾选要转存的项目", self._render_share_card(token, session), False)
            await event.answer(f"⚡ 正在秒存 {len(ids)} 项到 {target_label}…")
            session.status_note = f"⚡ **正在转存 {len(ids)} 项到 `{target_path}`…**"
            try:
                t_wait, b_wait = self._render_share_card(token, session)
                await event.edit(t_wait, buttons=b_wait, link_preview=False)
            except Exception:  # noqa: BLE001
                pass
            cur_dir = session.dir_stack[-1][0] if session.dir_stack else ""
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
                return ("", self._render_share_card(token, session), True)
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
                return ("", self._render_share_card(token, session), True)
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
            session.status_note = f"✅ **已秒存 {saved} 项到 `{target_path}`**\n{follow}"
            return ("", self._render_share_card(token, session), True)
        return ("", None, False)

    async def _handle_magnet_action(
        self,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        if len(parts) < 2:
            return ("", None, False)
        act, token = parts[0], parts[1]
        session: _MagnetSession | None = self._get(self._magnets, token)
        if session is None:
            return ("解析已过期，请重新发送磁力链接", None, False)

        if act == "t" and len(parts) >= 3:
            idx = int(parts[2])
            if 0 <= idx < len(session.magnets):
                if idx in session.selected:
                    session.selected.discard(idx)
                else:
                    session.selected.add(idx)
            return ("", self._render_magnet_card(token, session), False)
        if act == "all":
            session.selected = set(range(len(session.magnets)))
            return (f"已全选 {len(session.selected)} 条", self._render_magnet_card(token, session), False)
        if act in {"go", "cl"} and len(parts) >= 3:
            target_code = parts[2]
            target_key = "adult" if target_code == "a" else "cinema"
            target_path = self._ol.path_for(target_key)
            target_label = self._ol.label_for(target_key)
            chosen = [session.magnets[i] for i in sorted(session.selected) if 0 <= i < len(session.magnets)]
            if not chosen:
                return ("请至少选择 1 条磁力链接", self._render_magnet_card(token, session), False)

            if act == "cl":
                await event.answer("🧹 正在清理 115 历史离线记录并重试…")
                session.status_note = "🧹 **正在清理 115 已完成/失败离线记录…**"
                session.retry_clean_target = ""
                try:
                    t_wait, b_wait = self._render_magnet_card(token, session)
                    await event.edit(t_wait, buttons=b_wait, link_preview=False)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await self._ol.clean_115_offline(all_tasks=False)
                except OpenListApiError as exc:
                    session.status_note = f"⚠️ 清理离线记录失败：{exc}"
                    return ("", self._render_magnet_card(token, session), True)
            else:
                await event.answer(f"⚡ 正在提交 {len(chosen)} 条离线到 {target_label}…")
                session.status_note = f"⚡ **正在提交 {len(chosen)} 条磁力到 `{target_path}`…**"
                session.retry_clean_target = ""
                try:
                    t_wait, b_wait = self._render_magnet_card(token, session)
                    await event.edit(t_wait, buttons=b_wait, link_preview=False)
                except Exception:  # noqa: BLE001
                    pass

            folder_name = ""
            mark_org = False
            if target_key == "cinema":
                mark_org = True
                if len(chosen) == 1:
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
                return ("", self._render_magnet_card(token, session), True)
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
                return ("", self._render_magnet_card(token, session), True)
            log_event(
                self._log,
                logging.INFO,
                "openlist.magnet.submit_ok",
                target=target_key,
                submitted=res.submitted,
                tool=res.tool,
            )

            tail = (
                "✨ 115 云端离线完成后，PPEEopenlist 将自动 TMDB 整理命名与配海报"
                if target_key == "cinema"
                else "✨ 115 云端离线完成后，将自动进入私密片库刮削封面与番号命名"
            )
            session.status_note = (
                f"✅ **已提交 {res.submitted} 条离线（{res.tool}）**\n"
                f"路径：`{res.target_path}`\n{tail}"
            )
            return ("", self._render_magnet_card(token, session), True)
        return ("", None, False)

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
                    "将并发检索 115 盘搜与免验证 BT 源，并自动提示片库是否已有。",
                    [[Button.inline("✕ 取消", b"ui:ol:f:can")]],
                ),
                False,
            )
        if act == "can":
            self._awaiting_search.discard(int(chat_id))
            return ("已取消", await self.render_hub(), False)
        if act == "sv" and len(parts) >= 3:
            token, idx = parts[1], int(parts[2])
            session: _SearchSession | None = self._get(self._searches, token)
            if session is None:
                return ("搜索结果已过期，请重新搜索", None, False)
            if not 0 <= idx < len(session.hits):
                return ("条目不存在", self._render_search_card(token, session), False)
            hit = session.hits[idx]
            url = str(hit.get("url") or "").strip()
            title = str(hit.get("title") or session.query).strip()
            kind = str(hit.get("kind") or "")
            await event.answer("⚡ 正在提交到 影视库…")
            try:
                folder = suggest_cinema_folder(title)
                res = await self._ol.submit_offline(
                    self._ol.cinema_path,
                    [url],
                    create_folder_name=("" if kind == "115" else folder),
                    mark_organize=(kind != "115"),
                )
                label = "115 云端秒存" if kind == "115" or res.shares > 0 else f"115 离线（{res.tool}）"
                session.status_note = f"✅ 已提交 #{idx + 1}（{label}）→ `{res.target_path}`"
            except OpenListApiError as exc:
                session.status_note = f"⚠️ 提交 #{idx + 1} 失败：{exc}"
            return ("", self._render_search_card(token, session), True)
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
