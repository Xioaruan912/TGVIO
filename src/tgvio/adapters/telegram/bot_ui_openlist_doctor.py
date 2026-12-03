"""Library Doctor UI mixin: zero-cost duplicate, misplaced, and missing-episode audit."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from telethon import Button

from .bot_ui_openlist_views import short_text

_DOC_PAGE_SIZE = 4


@dataclass
class DoctorSession:
    """Paginated library health inspection state."""

    misplaced: list[dict[str, Any]] = field(default_factory=list)
    missing_episodes: list[dict[str, Any]] = field(default_factory=list)
    groups: list[dict[str, Any]] = field(default_factory=list)
    tab: str = "mis"  # "mis" | "gap" | "dup"
    page: int = 0
    status_note: str = ""


def render_doctor_card(token: str, session: DoctorSession) -> tuple[str, list[list[Any]]]:
    mis_n = len(session.misplaced)
    gap_n = len(session.missing_episodes)
    dup_n = len(session.groups)
    items = (
        session.misplaced
        if session.tab == "mis"
        else (session.missing_episodes if session.tab == "gap" else session.groups)
    )
    pages = max(1, (len(items) + _DOC_PAGE_SIZE - 1) // _DOC_PAGE_SIZE)
    page = max(0, min(session.page, pages - 1))
    session.page = page
    start = page * _DOC_PAGE_SIZE
    chunk = items[start : start + _DOC_PAGE_SIZE]

    lines = [
        f"**🩺 片库体检 · 零 115 损耗巡检**（第 {page + 1}/{pages} 页）",
        f"错放 {mis_n} · 缺集 {gap_n} · 重复 {dup_n}",
        "──────────────────",
    ]
    if not chunk:
        lines.append("✅ 当前分类无异常。")
    else:
        for offset, it in enumerate(chunk, start=1):
            if session.tab == "mis":
                title = short_text(str(it.get("title") or it.get("name") or ""), 28)
                parent = short_text(str(it.get("parent_title") or ""), 20)
                lines.append(f"`{offset}.` 📂 {title}（误在 `{parent}`）")
            elif session.tab == "gap":
                title = short_text(str(it.get("title") or ""), 26)
                season = int(it.get("season") or 1)
                missing = [int(x) for x in (it.get("missing") or [])]
                miss_str = ", ".join(f"E{e:02d}" for e in missing[:4]) + ("…" if len(missing) > 4 else "")
                lines.append(f"`{offset}.` 📺 {title} S{season:02d}（缺 {miss_str}）")
            else:
                title = short_text(str(it.get("title") or ""), 28)
                yr = f" ({it['year']})" if it.get("year") else ""
                copies = it.get("copies") or []
                lines.append(f"`{offset}.` 👯 {title}{yr} · 共 {len(copies)} 份")
    if session.status_note:
        lines.append(f"──────────────────\n{session.status_note}")

    buttons: list[list[Any]] = [
        [
            Button.inline(f"{'● ' if session.tab == 'mis' else ''}错放({mis_n})", f"ui:ol:d:tb:{token}:mis".encode()),
            Button.inline(f"{'● ' if session.tab == 'gap' else ''}缺集({gap_n})", f"ui:ol:d:tb:{token}:gap".encode()),
            Button.inline(f"{'● ' if session.tab == 'dup' else ''}重复({dup_n})", f"ui:ol:d:tb:{token}:dup".encode()),
        ]
    ]
    act_row: list[Any] = []
    for offset, it in enumerate(chunk, start=1):
        abs_idx = start + offset - 1
        if session.tab == "mis":
            act_row.append(Button.inline(f"🔧 归位 #{offset}", f"ui:ol:d:rl:{token}:{abs_idx}".encode()))
        elif session.tab == "gap":
            season = int(it.get("season") or 1)
            missing = [int(x) for x in (it.get("missing") or [])]
            ep = missing[0] if missing else 1
            act_row.append(Button.inline(f"🔍 #{offset} S{season:02d}E{ep:02d}", f"ui:ol:d:fe:{token}:{abs_idx}".encode()))
        if len(act_row) == 2:
            buttons.append(act_row)
            act_row = []
    if act_row:
        buttons.append(act_row)

    if session.tab == "mis" and chunk:
        buttons.append([Button.inline("🔧 本页全部一键归位", f"ui:ol:d:ra:{token}".encode())])

    nav: list[Any] = []
    if page > 0:
        nav.append(Button.inline("‹ 上页", f"ui:ol:d:p:{token}:{page - 1}".encode()))
    if page + 1 < pages:
        nav.append(Button.inline("下页 ›", f"ui:ol:d:p:{token}:{page + 1}".encode()))
    nav.append(Button.inline("↻ 重新体检", b"ui:ol:doc"))
    nav.append(Button.inline("‹ 115", b"ui:ol:home"))
    buttons.append(nav)
    return ("\n".join(lines), buttons)


class OpenListDoctorMixin:
    """Handles library health scan, one-tap relocate, and missing-episode search."""

    async def open_doctor(self, chat_id: int, *, edit_msg: Any = None) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        try:
            data = await self._ol.library_duplicates()
        except Exception as exc:  # noqa: BLE001
            msg = f"⚠️ 片库体检失败：{exc}"
            if edit_msg is not None:
                return ("体检失败", (msg, [[Button.inline("‹ 返回 115", b"ui:ol:home")]]), True)
            await self._client.send_message(chat_id, msg, link_preview=False)
            return ("", None, True)

        mis = [dict(x) for x in (data.get("misplaced") or []) if isinstance(x, dict)]
        gap = [dict(x) for x in (data.get("missing_episodes") or []) if isinstance(x, dict)]
        dup = [dict(x) for x in (data.get("groups") or []) if isinstance(x, dict)]
        first_tab = "mis" if mis else ("gap" if gap else ("dup" if dup else "mis"))
        session = DoctorSession(misplaced=mis, missing_episodes=gap, groups=dup, tab=first_tab, page=0)
        token = self._prune_and_put(self._doctors, session)
        view = render_doctor_card(token, session)
        if edit_msg is not None:
            return ("", view, True)
        await self._client.send_message(chat_id, view[0], buttons=view[1], link_preview=False)
        return ("", None, True)

    async def _handle_doctor_action(
        self,
        chat_id: int,
        parts: list[str],
        event,
    ) -> tuple[str, tuple[str, list[list[Any]]] | None, bool]:
        if len(parts) < 2:
            return ("", None, False)
        act, token = parts[0], parts[1]
        session: DoctorSession | None = self._get(self._doctors, token)
        if session is None:
            return ("体检结果已过期，请重新点击片库体检", None, False)

        if act == "tb" and len(parts) >= 3:
            session.tab = parts[2] if parts[2] in {"mis", "gap", "dup"} else "mis"
            session.page = 0
            session.status_note = ""
            return ("", render_doctor_card(token, session), False)
        if act == "p" and len(parts) >= 3:
            session.page = max(0, int(parts[2]))
            return ("", render_doctor_card(token, session), False)
        if act == "rl" and len(parts) >= 3:
            idx = int(parts[2])
            if not (0 <= idx < len(session.misplaced)):
                return ("条目已处理", render_doctor_card(token, session), False)
            item = session.misplaced[idx]
            await event.answer("🔧 正在将错放影片移回片库根目录…")
            try:
                await self._ol.library_relocate(
                    str(item.get("path") or ""),
                    title=str(item.get("title") or ""),
                    year=int(item.get("year") or 0),
                )
                removed = session.misplaced.pop(idx)
                session.status_note = f"✅ 已将 `{short_text(str(removed.get('title') or removed.get('name') or ''), 26)}` 移回片库根目录并同步海报。"
            except Exception as exc:  # noqa: BLE001
                session.status_note = f"⚠️ 归位失败：{exc}"
            return ("", render_doctor_card(token, session), True)
        if act == "ra":
            start = session.page * _DOC_PAGE_SIZE
            chunk = list(session.misplaced[start : start + _DOC_PAGE_SIZE])
            if not chunk:
                return ("当前页无错放项", render_doctor_card(token, session), False)
            await event.answer(f"🔧 正在批量归位 {len(chunk)} 项…")
            ok_cnt, fail_cnt = 0, 0
            for item in chunk:
                try:
                    await self._ol.library_relocate(
                        str(item.get("path") or ""),
                        title=str(item.get("title") or ""),
                        year=int(item.get("year") or 0),
                    )
                    if item in session.misplaced:
                        session.misplaced.remove(item)
                    ok_cnt += 1
                except Exception:  # noqa: BLE001
                    fail_cnt += 1
            session.status_note = f"✅ 批量归位完成：成功 {ok_cnt} 项" + (f"，失败 {fail_cnt} 项" if fail_cnt else "")
            return ("", render_doctor_card(token, session), True)
        if act == "fe" and len(parts) >= 3:
            idx = int(parts[2])
            if not (0 <= idx < len(session.missing_episodes)):
                return ("缺集条目不存在", render_doctor_card(token, session), False)
            item = session.missing_episodes[idx]
            title = str(item.get("title") or "").strip()
            season = int(item.get("season") or 1)
            missing = [int(x) for x in (item.get("missing") or [])]
            ep = missing[0] if missing else 1
            q = f"{title} S{season:02d}E{ep:02d}".strip()
            await event.answer(f"🔍 正在搜索 {q}…")
            await self.search_and_reply(chat_id, q)
            return ("", render_doctor_card(token, session), True)
        return ("", None, False)
