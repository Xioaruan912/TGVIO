"""Apple-inspired Telegram Bot UI controller for PPEEopenlist (115List) cloud workflows.

Every cloud write (115 share save or magnet offline download) requires an explicit
library choice and immediately offers one-tap ``↩️ 撤销`` and ``🔀 撤回改存另一库``
to prevent mis-filing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import secrets
import time
from typing import Any

from telethon import Button

from tgvio.adapters.adult_search import AdultResourceSearcher
from tgvio.adapters.openlist_client import OpenListApiError, PPEEOpenListClient
from tgvio.adapters.telegram.bot_ui_pick import fmt_bytes
from tgvio.domain.ppee_links import (
    Share115Link,
    extract_share_password_reply,
    extract_title_query_hint,
    has_ppee_cloud_links,
    is_standalone_adult_query,
    parse_115_share_links,
    parse_magnets,
    recommend_target_library,
)
from tgvio.observability import log_event

from .bot_ui_openlist_doctor import DoctorSession, OpenListDoctorMixin
from .bot_ui_openlist_magnet import OpenListMagnetMixin
from .bot_ui_openlist_media import (
    OpenListMediaToolsMixin,
    SubtitleSession,
    TmdbListSession,
    TmdbPickSession,
)
from .bot_ui_openlist_share import OpenListShareMixin
from .bot_ui_openlist_views import (
    MagnetSession,
    SearchSession,
    ShareBatchSession,
    ShareSession,
    TextIntentSession,
    mask_path,
    render_magnet_card,
    render_search_card,
    render_share_card,
    render_text_intent_card,
    short_text,
)

_CACHE_TTL_SECONDS = 3600.0
_CACHE_MAX_ENTRIES = 50


class BotOpenListUI(
    OpenListShareMixin,
    OpenListMagnetMixin,
    OpenListDoctorMixin,
    OpenListMediaToolsMixin,
):
    """In-Bot PPEEopenlist companion controller for 115 shares, magnets, doctor, and tools."""

    def __init__(
        self,
        client,
        openlist: PPEEOpenListClient,
        *,
        adult_searcher: AdultResourceSearcher | None = None,
        stealth_fn: Callable[[], bool] | None = None,
        stealth_redact_delay: float = 120.0,
        offline_poll_delays: tuple[float, ...] = (25.0, 95.0),
    ) -> None:
        self._client = client
        self._ol = openlist
        self._adult_searcher = adult_searcher or AdultResourceSearcher()
        self._stealth_fn = stealth_fn
        self._stealth_redact_delay = max(0.01, float(stealth_redact_delay))
        self._offline_poll_delays = tuple(offline_poll_delays)
        self._shares: dict[str, tuple[float, ShareSession]] = {}
        self._share_batches: dict[str, tuple[float, ShareBatchSession]] = {}
        self._magnets: dict[str, tuple[float, MagnetSession]] = {}
        self._searches: dict[str, tuple[float, SearchSession]] = {}
        self._intents: dict[str, tuple[float, TextIntentSession]] = {}
        self._doctors: dict[str, tuple[float, DoctorSession]] = {}
        self._tmdb_picks: dict[str, tuple[float, TmdbPickSession]] = {}
        self._tmdb_lists: dict[str, tuple[float, TmdbListSession]] = {}
        self._subtitles: dict[str, tuple[float, SubtitleSession]] = {}
        self._awaiting_search: set[int] = set()
        self._awaiting_share_pwd: dict[int, tuple[float, Share115Link]] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._log = logging.getLogger("tgvio.telegram.openlist_ui")

    @property
    def openlist(self) -> PPEEOpenListClient:
        return self._ol

    @property
    def stealth_enabled(self) -> bool:
        return bool(self._stealth_fn()) if self._stealth_fn is not None else False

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
        stealth = self.stealth_enabled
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

        adult_lbl = "🗂 扩展片库" if stealth else "🔞 成人长视频"
        lines.extend(
            [
                f"🎬 普通影视：`{self._ol.cinema_path}`",
                f"{adult_lbl}：`{mask_path(self._ol.adult_path, stealth=stealth)}`",
                f"📱 短视频归档：`{mask_path(self._ol.shorts_path, stealth=stealth)}`",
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
                "直接把 **115 分享 / 磁力 / 关键词** 发给我，"
                "会弹出选择按钮由你指定存入位置（支持一键撤销防误入）。"
            )

        buttons: list[list[Any]] = [
            [
                Button.inline("🔍 站内找资源", b"ui:ol:f:ask"),
                Button.inline("🧹 清 115 离线记录", b"ui:ol:clean"),
            ],
            [
                Button.inline("🩺 片库体检", b"ui:ol:doc"),
                Button.inline("🎯 待确认刮削", b"ui:ol:tm:ls"),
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
        shares = parse_115_share_links(raw_text)
        magnets = parse_magnets(raw_text)
        if not shares and not magnets:
            return False
        if len(shares) >= 3:
            await self._open_share_batch_card(chat_id, shares)
        else:
            for share in shares:
                await self._open_share_card(chat_id, share)
        if magnets:
            await self._open_magnet_card(chat_id, magnets)
        return True

    async def search_and_reply(self, chat_id: int, query: str) -> None:
        clean = (query or "").strip()
        if not clean:
            self._awaiting_search.add(int(chat_id))
            await self._client.send_message(
                chat_id,
                "🔍 请直接发送要搜索的**片名、剧名或番号**（如 `沙丘2` 或 `SSIS-816`）：",
                buttons=[[Button.inline("✕ 取消", b"ui:ol:f:can")]],
                link_preview=False,
            )
            return
        code, _tags = is_standalone_adult_query(clean)
        if code:
            await self.search_adult_and_reply(chat_id, code)
            return

        progress = await self._client.send_message(
            chat_id,
            f"🔍 正在检索全网资源「{short_text(clean, 30)}」…",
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

        hits = [item for item in (result.get("items") or []) if isinstance(item, dict) and item.get("url")][:24]
        in_lib = [item for item in (result.get("in_library") or []) if isinstance(item, dict)]
        sources = [item for item in (result.get("sources") or []) if isinstance(item, dict)]
        session = SearchSession(query=clean, hits=hits, in_library=in_lib, sources=sources)
        token = self._prune_and_put(self._searches, session)
        text, buttons = render_search_card(token, session, stealth=self.stealth_enabled)
        await self._edit_or_send(chat_id, progress, text, buttons)

    async def search_adult_and_reply(self, chat_id: int, query: str, *, loading_msg: Any = None) -> None:
        clean = (query or "").strip()
        if not clean:
            prompt = "🗂 请带上要检索的番号或演员关键词。" if self.stealth_enabled else "🔞 请带上要查的**番号或关键词**（例如 `/jav SSIS-816`）。"
            await self._client.send_message(chat_id, prompt, link_preview=False)
            return
        lead = "🔍 正在并发检索扩展磁力" if self.stealth_enabled else "🔞 正在并发检索私密磁力"
        progress = loading_msg or await self._client.send_message(
            chat_id,
            f"{lead} `{short_text(clean, 28)}`…",
            link_preview=False,
        )

        # Prefer 115List's 6-engine + Japanese/Romaji expansion backend when available.
        if hasattr(self._ol, "search_adult_resources"):
            try:
                res = await self._ol.search_adult_resources(clean)
                raw_items = [it for it in (res.get("items") or []) if isinstance(it, dict) and it.get("url")]
                if raw_items:
                    lines: list[str] = []
                    search_meta: dict[str, tuple[str, int]] = {}
                    owned_hints: list[str] = []
                    for it in raw_items[:20]:
                        title = str(it.get("title") or "").strip()
                        url = str(it.get("url") or "").strip()
                        sz = str(it.get("size_str") or "").strip()
                        if not sz and int(it.get("size") or 0) > 0:
                            sz = fmt_bytes(int(it.get("size") or 0))
                        mags_one = parse_magnets(url, adult_hint=True)
                        if mags_one:
                            ih = mags_one[0].info_hash
                            search_meta[ih] = (str(it.get("source") or ""), int(it.get("seeders") or 0))
                        owned = str(it.get("owned") or "").strip()
                        if owned and owned not in owned_hints:
                            owned_hints.append(owned)
                        lines.append(" — ".join(p for p in (title, sz, url) if p))
                    magnets = parse_magnets("\n".join(lines), adult_hint=True)
                    if magnets:
                        await self._open_magnet_card(
                            chat_id,
                            magnets,
                            search_meta=search_meta,
                            owned_override=owned_hints[:2] if owned_hints else None,
                            edit_msg=progress,
                        )
                        return
            except Exception as exc:  # noqa: BLE001 - fall back to direct AdultResourceSearcher
                self._log.debug("115List adult search fallback: %s", exc)

        try:
            report = await self._adult_searcher.search(clean)
        except Exception as exc:  # noqa: BLE001
            await self._edit_or_send(chat_id, progress, f"⚠️ 磁力检索失败：{exc}", None)
            return

        if not report.items:
            err_note = f"（来源诊断：{'; '.join(report.errors)}）" if report.errors else ""
            await self._edit_or_send(
                chat_id,
                progress,
                f"ℹ️ 未检索到 `{report.code or clean}` 的有效磁力。{err_note}",
                [[Button.inline("🔍 改搜通用片名", b"ui:ol:f:ask")]],
            )
            return

        magnets = [item.magnet for item in report.items]
        search_meta = {item.magnet.info_hash: (item.source, item.seeders) for item in report.items}
        await self._open_magnet_card(chat_id, magnets, search_meta=search_meta, edit_msg=progress)

    async def handle_smart_text(self, chat_id: int, raw_text: str) -> bool:
        cid = int(chat_id)
        if await self.handle_pending_text(cid, raw_text):
            return True
        if await self.handle_cloud_links(cid, raw_text):
            return True
        clean = " ".join((raw_text or "").strip().split())
        if not clean or clean.startswith("/"):
            return False

        code, _tags = is_standalone_adult_query(clean)
        if code:
            await self.search_adult_and_reply(cid, code)
            return True

        if "\n" in (raw_text or "").strip() or len(clean) < 2 or len(clean) > 40:
            return False

        cinema_hints: list[str] = []
        adult_hints: list[str] = []
        try:
            tasks = [
                self._ol.check_cinema_owned(clean) if hasattr(self._ol, "check_cinema_owned") else asyncio.sleep(0, result=[]),
                self._ol.check_adult_owned(clean) if hasattr(self._ol, "check_adult_owned") else asyncio.sleep(0, result=[]),
            ]
            c_res, a_res = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.5)
            if isinstance(c_res, list):
                cinema_hints = c_res
            if isinstance(a_res, list):
                adult_hints = a_res
        except Exception:  # noqa: BLE001
            pass

        session = TextIntentSession(
            query=clean,
            cinema_hints=tuple(cinema_hints),
            adult_hints=tuple(adult_hints),
        )
        token = self._prune_and_put(self._intents, session)
        text, buttons = render_text_intent_card(token, session, stealth=self.stealth_enabled)
        await self._client.send_message(cid, text, buttons=buttons, link_preview=False)
        return True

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
        del sender_id
        if not parts or parts[0] == "home":
            return ("", await self.render_hub(), False)
        sub = parts[0]

        if sub == "cls":
            tok = parts[1] if len(parts) > 1 else ""
            self._shares.pop(tok, None)
            self._share_batches.pop(tok, None)
            self._magnets.pop(tok, None)
            self._searches.pop(tok, None)
            self._intents.pop(tok, None)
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

        if sub == "doc":
            await event.answer("🩺 正在体检片库（零 115 损耗）…")
            return await self.open_doctor(chat_id, edit_msg=True)
        if sub == "d":
            return await self._handle_doctor_action(chat_id, parts[1:], event)
        if sub == "tm":
            return await self._handle_tmdb_action(chat_id, parts[1:], event)
        if sub == "sub":
            return await self._handle_subtitle_action(chat_id, parts[1:], event)
        if sub == "mask" and len(parts) >= 3:
            return self._handle_stealth_mask(parts[1], parts[2])
        if sub == "f":
            return await self._handle_search_action(chat_id, parts[1:], event)
        if sub == "s":
            return await self._handle_share_action(chat_id, parts[1:], event)
        if sub == "sb":
            return await self._handle_share_batch_action(chat_id, parts[1:], event)
        if sub == "m":
            return await self._handle_magnet_action(chat_id, parts[1:], event)
        if sub == "q":
            return await self._handle_intent_action(chat_id, parts[1:], event)
        return ("", None, False)

    def _handle_stealth_mask(
        self,
        kind_code: str,
        token: str,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        if kind_code == "s":
            sess = self._get(self._shares, token)
            if sess is None:
                return ("卡片已过期", None, False)
            sess.redacted = True
            return ("已脱敏", render_share_card(self._ol, token, sess, stealth=True), False)
        sess_m = self._get(self._magnets, token)
        if sess_m is None:
            return ("卡片已过期", None, False)
        sess_m.redacted = True
        return ("已脱敏", render_magnet_card(self._ol, token, sess_m, stealth=True), False)

    # -------------------------------------------------------- search & intent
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
                    "直接发送要搜的**电影 / 剧集 / 番号**（也可发 `/find 片名` 或 `/jav 番号`），"
                    "选中后再自选存入目标库。",
                    [[Button.inline("✕ 取消", b"ui:ol:f:can")]],
                ),
                False,
            )
        if act == "can":
            self._awaiting_search.discard(int(chat_id))
            return ("已取消", await self.render_hub(), False)
        if act == "p" and len(parts) >= 3:
            token, page = parts[1], int(parts[2])
            session: SearchSession | None = self._get(self._searches, token)
            if session is None:
                return ("搜索结果已过期，请重新搜索", None, False)
            session.page = max(0, page)
            return ("", render_search_card(token, session, stealth=self.stealth_enabled), False)
        if act == "k" and len(parts) >= 3:
            token, fk = parts[1], parts[2]
            session = self._get(self._searches, token)
            if session is None:
                return ("搜索结果已过期，请重新搜索", None, False)
            session.kind_filter = "115" if fk == "115" else ("magnet" if fk == "mag" else "all")
            session.page = 0
            return ("", render_search_card(token, session, stealth=self.stealth_enabled), False)
        if act == "ad" and len(parts) >= 2:
            token = parts[1]
            session = self._get(self._searches, token)
            if session is None:
                return ("搜索结果已过期，请重新搜索", None, False)
            await event.answer("🔍 正在切换扩展磁力引擎搜索…")
            await self.search_adult_and_reply(chat_id, session.query)
            return ("", render_search_card(token, session, stealth=self.stealth_enabled), True)
        if act in {"op", "sv"} and len(parts) >= 3:
            token, idx = parts[1], int(parts[2])
            session = self._get(self._searches, token)
            if session is None:
                return ("搜索结果已过期，请重新搜索", None, False)
            if not 0 <= idx < len(session.hits):
                return ("条目不存在", render_search_card(token, session, stealth=self.stealth_enabled), False)
            hit = session.hits[idx]
            url = str(hit.get("url") or "").strip()
            title = str(hit.get("title") or session.query).strip()
            await event.answer(f"正在打开 #{idx + 1} 选择存入位置…")
            handled = await self.handle_cloud_links(chat_id, f"{title}\n{url}")
            if not handled:
                session.status_note = f"⚠️ 条目 #{idx + 1} 不是有效的 115 分享或磁力链接。"
            else:
                session.status_note = f"👇 已打开 #{idx + 1}，请在下方卡片选择存入目标库。"
            return ("", render_search_card(token, session, stealth=self.stealth_enabled), True)
        return ("", None, False)

    async def _handle_intent_action(
        self,
        chat_id: int,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        if len(parts) < 2:
            return ("", None, False)
        act, token = parts[0], parts[1]
        session: TextIntentSession | None = self._get(self._intents, token)
        if session is None:
            return ("该搜索选择卡片已过期，请重发关键词", None, False)
        self._intents.pop(token, None)
        if act == "x":
            return ("已忽略", ("已取消该关键词检索。", [[Button.inline("⌂ 返回控制台", b"ui:home")]]), False)
        if act == "m":
            await event.answer("🎬 正在搜影视资源…")
            await self.search_and_reply(chat_id, session.query)
            return ("", (f"🎬 已触发影视检索：`{short_text(session.query, 32)}`", []), True)
        if act == "a":
            await event.answer("🔍 正在搜扩展磁力…")
            await self.search_adult_and_reply(chat_id, session.query)
            return ("", (f"🗂 已触发扩展磁力检索：`{short_text(session.query, 32)}`", []), True)
        return ("", None, False)

    # ---------------------------------------------- duplicates, receipt & stealth
    async def _check_library_duplicates(self, hint_texts: list[str]) -> list[str]:
        hint = extract_title_query_hint(hint_texts)
        if not hint:
            return []
        rec_key = recommend_target_library(hint_texts)
        method = "check_adult_owned" if rec_key == "adult" else "check_cinema_owned"
        fn = getattr(self._ol, method, None)
        if not callable(fn):
            return []
        try:
            res = await asyncio.wait_for(fn(hint), timeout=2.5)
            return list(res) if isinstance(res, list) else []
        except Exception:  # noqa: BLE001
            return []

    def _schedule_stealth_redact(self, chat_id: int, token: str, kind: str) -> None:
        if not chat_id or not hasattr(self._client, "edit_message"):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._redact_after_delay(chat_id, token, kind))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _redact_after_delay(self, chat_id: int, token: str, kind: str) -> None:
        await asyncio.sleep(self._stealth_redact_delay)
        if not self.stealth_enabled:
            return
        store = self._shares if kind == "share" else self._magnets
        session = self._get(store, token)
        if session is None or session.redacted:
            return
        active_record = session.last_save if kind == "share" else session.last_submit
        if active_record is None or active_record.target_key != "adult":
            return
        session.redacted = True
        if session.message is not None:
            text, buttons = (
                render_share_card(self._ol, token, session, stealth=True)
                if kind == "share"
                else render_magnet_card(self._ol, token, session, stealth=True)
            )
            await self._edit_or_send(chat_id, session.message, text, buttons)

    def _schedule_organize_receipt(
        self,
        chat_id: int,
        token: str,
        kind: str,
        *,
        watch_names: tuple[str, ...],
    ) -> None:
        if not chat_id or not watch_names:
            return
        if not hasattr(self._ol, "organize_recent") or not hasattr(self._client, "edit_message"):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(
            self._watch_organize_receipt(chat_id, token, kind, watch_names=watch_names)
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _watch_organize_receipt(
        self,
        chat_id: int,
        token: str,
        kind: str,
        *,
        watch_names: tuple[str, ...],
    ) -> None:
        lower_targets = [w.strip().lower() for w in watch_names if w.strip()]
        if not lower_targets:
            return
        for sec in (6, 10, 15, 20, 30, 45):
            await asyncio.sleep(sec)
            store = self._shares if kind == "share" else self._magnets
            session = self._get(store, token)
            if session is None:
                return
            active_record = session.last_save if kind == "share" else session.last_submit
            if active_record is None or active_record.target_key != "cinema":
                return
            try:
                recent = await self._ol.organize_recent()
            except Exception:  # noqa: BLE001
                continue
            raw_items = recent.get("items") or []
            if not isinstance(raw_items, list):
                continue
            receipt = ""
            matched_path = ""
            needs_person = False
            for entry in raw_items:
                if not isinstance(entry, dict):
                    continue
                path_val = str(entry.get("path") or entry.get("dest") or entry.get("name") or "").strip()
                low_path = path_val.lower()
                if not any(target in low_path for target in lower_targets):
                    continue
                done = bool(entry.get("done"))
                why = str(entry.get("why") or "").strip().lower()
                need = str(entry.get("need") or "").strip()
                leaf = short_text(path_val.rsplit("/", 1)[-1], 28)
                matched_path = path_val
                if done:
                    receipt = f"🎬 **整理回执**：✅ 已 TMDB 刮削整理 → `{leaf}`"
                    session.media_path = path_val
                    break
                if why == "person" or need:
                    needs_person = True
                    receipt = f"🎯 **整理待确认**：`{leaf}` 需要点选 TMDB 匹配（点下方候选直接完成）"
                    break
                if why in {"error", "giveup"}:
                    receipt = f"⚠️ **整理未完成**：`{leaf}`（{why}）"
                    break
            if receipt:
                session.organize_note = receipt
                if needs_person and matched_path:
                    ptok, cands = await self._prepare_tmdb_candidates(matched_path)
                    session.tmdb_token = ptok
                    session.tmdb_candidates = cands
                if session.message is not None:
                    text, buttons = (
                        render_share_card(self._ol, token, session, stealth=self.stealth_enabled)
                        if kind == "share"
                        else render_magnet_card(self._ol, token, session, stealth=self.stealth_enabled)
                    )
                    await self._edit_or_send(chat_id, session.message, text, buttons)
                return

    async def _edit_or_send(self, chat_id: int, message, text: str, buttons):
        clean_btns = buttons if buttons else None
        if message is not None and hasattr(self._client, "edit_message"):
            try:
                await self._client.edit_message(
                    chat_id,
                    getattr(message, "id", message),
                    text,
                    buttons=clean_btns,
                    link_preview=False,
                )
                return message
            except Exception:  # noqa: BLE001
                pass
        return await self._client.send_message(chat_id, text, buttons=clean_btns, link_preview=False)
