"""Session models and Apple-inspired card renderers for PPEEopenlist Bot UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telethon import Button

from tgvio.adapters.openlist_client import PPEEOpenListClient, Share115Peek
from tgvio.adapters.telegram.bot_ui_pick import fmt_bytes
from tgvio.domain.ppee_links import ParsedMagnet, Share115Link, parse_adult_code

PICK_PAGE_SIZE = 6
_VIDEO_EXTS = frozenset({".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".ts", ".m2ts", ".rmvb", ".iso"})


def short_text(text: str, limit: int = 38) -> str:
    clean = " ".join((text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def is_video_filename(name: str) -> bool:
    return Path((name or "").strip()).suffix.lower() in _VIDEO_EXTS


def video_stem_hint(name: str) -> str:
    clean = (name or "").strip()
    if not clean:
        return ""
    suffix = Path(clean).suffix.lower()
    stem = clean[: -len(suffix)] if suffix in _VIDEO_EXTS else clean
    return stem.strip(" .")[:100]


def mask_path(raw_path: str, *, stealth: bool) -> str:
    text = str(raw_path or "")
    if not stealth:
        return text
    low = text.lower()
    if "yello" in low:
        return "/@space/短视频" if "短视频" in text else "/@space/扩展库"
    return text


def target_display(ol: PPEEOpenListClient, target_key: str, *, stealth: bool) -> tuple[str, str]:
    if target_key == "adult":
        if stealth:
            return ("🗂 扩展库", "/@space/扩展库")
        return (ol.label_for("adult"), ol.adult_path)
    return (ol.label_for("cinema"), ol.cinema_path)


@dataclass
class ShareUndoRecord:
    """Undo metadata for a just-completed 115 share save."""

    target_key: str  # "cinema" | "adult"
    target_path: str
    item_names: tuple[str, ...]
    ids: tuple[str, ...]
    dir_id: str
    loose_video_stem: str = ""
    saved_count: int = 0
    landed_names: tuple[str, ...] = ()
    made_dir: bool = False


@dataclass
class ShareSession:
    link: Share115Link
    peek: Share115Peek
    recommended: str  # "cinema" | "adult"
    dir_stack: list[tuple[str, str]] = field(default_factory=list)
    page: int = 0
    selected_ids: set[str] = field(default_factory=set)
    picking: bool = False
    status_note: str = ""
    last_save: ShareUndoRecord | None = None
    owned_hints: tuple[str, ...] = ()
    organize_note: str = ""
    media_path: str = ""
    tmdb_token: str = ""
    tmdb_candidates: tuple[dict[str, Any], ...] = ()
    redacted: bool = False
    chat_id: int = 0
    message: Any = None


@dataclass
class ShareBatchSession:
    """Paginated batch chooser when >= 3 115 share links arrive together."""

    shares: tuple[Share115Link, ...]
    page: int = 0
    status_note: str = ""


@dataclass
class MagnetUndoRecord:
    """Undo metadata for a just-submitted 115 Cloud offline download."""

    target_key: str  # "cinema" | "adult"
    base_path: str
    target_path: str
    folder_created: str
    marked_organize: bool
    urls: tuple[str, ...]
    submitted: int
    info_hashes: tuple[str, ...] = ()


@dataclass
class MagnetSession:
    magnets: list[ParsedMagnet]
    recommended: str  # "cinema" | "adult"
    selected: set[int] = field(default_factory=set)
    status_note: str = ""
    retry_clean_target: str = ""  # "c" | "a" when 10008 occurred
    last_submit: MagnetUndoRecord | None = None
    owned_hints: tuple[str, ...] = ()
    organize_note: str = ""
    offline_note: str = ""
    dead_seed: bool = False
    media_path: str = ""
    tmdb_token: str = ""
    tmdb_candidates: tuple[dict[str, Any], ...] = ()
    redacted: bool = False
    chat_id: int = 0
    search_meta: dict[str, tuple[str, int]] = field(default_factory=dict)
    message: Any = None


@dataclass
class SearchSession:
    query: str
    hits: list[dict[str, Any]]
    in_library: list[dict[str, Any]]
    status_note: str = ""
    page: int = 0
    kind_filter: str = "all"  # "all" | "115" | "magnet"
    sources: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class TextIntentSession:
    """Disambiguation card when a plain text title/actor query arrives without commands."""

    query: str
    cinema_hints: tuple[str, ...] = ()
    adult_hints: tuple[str, ...] = ()


def render_share_card(
    ol: PPEEOpenListClient,
    token: str,
    session: ShareSession,
    *,
    stealth: bool = False,
) -> tuple[str, list[list[Any]]]:
    """Render 115 share card with explicit library choice and one-tap Undo/Move."""

    if session.redacted and session.last_save is not None:
        count = max(1, session.last_save.saved_count)
        text = (
            "**🗂 扩展归档已完成**\n"
            "──────────────────\n"
            f"✅ 已安全归档 {count} 项至 `/@space/扩展库`（标题已隐身脱敏）。"
        )
        return (
            text,
            [
                [
                    Button.inline("↩️ 撤销（删刚存入）", f"ui:ol:s:un:{token}".encode()),
                    Button.inline("✕ 关闭", f"ui:ol:cls:{token}".encode()),
                ]
            ],
        )

    peek = session.peek
    rec_lbl, rec_path = target_display(ol, session.recommended, stealth=stealth)
    rec_hint = f"{rec_lbl}（`{rec_path}`）"
    total_size = sum(item.size_bytes for item in peek.items if not item.is_dir)
    size_part = f" · {fmt_bytes(total_size)}" if total_size else ""
    pwd_val = peek.password or session.link.password
    pwd_part = f" · 提取码 `{pwd_val}`" if pwd_val else ""
    title = short_text(peek.title or session.link.raw_hint or f"分享 {peek.code}", 48)
    adult_btn_lbl = "🗂 存入扩展库" if stealth else "🔞 存入长视频 (成人)"

    if not session.picking:
        header = "**☁️ 115 分享 · 已入库**" if session.last_save else "**☁️ 115 分享 · 请选择存入位置**"
        lines = [
            header,
            "──────────────────",
            f"**名称**：{title}",
            f"**内容**：共 {len(peek.items)} 项{size_part}{pwd_part}",
            f"**参考分类**：{rec_hint}",
        ]
        if session.owned_hints:
            lines.append(f"⚠️ **库内已有**：{' / '.join(session.owned_hints[:2])}（防重复提醒）")
        preview_lines: list[str] = []
        for idx, item in enumerate(peek.items[:6], start=1):
            icon = "📁" if item.is_dir else "🎬"
            sz = f" · {fmt_bytes(item.size_bytes)}" if item.size_bytes else ""
            preview_lines.append(f"`{idx}.` {icon} {short_text(item.name, 34)}{sz}")
        if preview_lines:
            lines.append("──────────────────")
            lines.extend(preview_lines)
            if len(peek.items) > 6:
                lines.append(f"… 其余 {len(peek.items) - 6} 项可点「挑文件 / 选季」查看")
        if session.status_note:
            lines.append(f"──────────────────\n{session.status_note}")
        if session.organize_note:
            lines.append(session.organize_note)

        if session.last_save is not None:
            saved_to = session.last_save.target_key
            alt_code = "a" if saved_to == "cinema" else "c"
            alt_lbl = ("🔀 撤回改存扩展库" if stealth else "🔀 撤回改存长视频") if alt_code == "a" else "🔀 撤回改存影视库"
            buttons: list[list[Any]] = [
                [
                    Button.inline("↩️ 撤销（删刚存入）", f"ui:ol:s:un:{token}".encode()),
                    Button.inline(alt_lbl, f"ui:ol:s:mv:{token}:{alt_code}".encode()),
                ]
            ]
            if session.tmdb_token and session.tmdb_candidates:
                for cidx, cand in enumerate(session.tmdb_candidates[:3]):
                    ct = short_text(str(cand.get("title") or ""), 20)
                    cy = f" ({cand['year']})" if cand.get("year") else ""
                    buttons.append([Button.inline(f"🎯 {ct}{cy}", f"ui:ol:tm:s:{session.tmdb_token}:{cidx}".encode())])
            if session.media_path and saved_to == "cinema":
                buttons.append([Button.inline("🔤 搜挂中文字幕", f"ui:ol:sub:s:{token}".encode())])
            bottom_done: list[Any] = [Button.inline("📂 挑文件 / 选季", f"ui:ol:s:pk:{token}".encode())]
            if saved_to == "adult" and stealth:
                bottom_done.append(Button.inline("🙈 立即脱敏", f"ui:ol:mask:s:{token}".encode()))
            bottom_done.append(Button.inline("✕ 关闭", f"ui:ol:cls:{token}".encode()))
            buttons.append(bottom_done)
            return ("\n".join(lines), buttons)

        buttons = [
            [
                Button.inline("🎬 存入影视库 (普通)", f"ui:ol:s:sa:{token}:c".encode()),
                Button.inline(adult_btn_lbl, f"ui:ol:s:sa:{token}:a".encode()),
            ],
            [
                Button.inline("📂 挑文件 / 选季", f"ui:ol:s:pk:{token}".encode()),
                Button.inline("✕ 取消", f"ui:ol:cls:{token}".encode()),
            ],
        ]
        return ("\n".join(lines), buttons)

    crumb = " / ".join(label for _id, label in session.dir_stack)
    path_hdr = f"目录：`/{crumb}`" if crumb else f"根目录：`{title}`"
    total_items = len(peek.items)
    pages = max(1, (total_items + PICK_PAGE_SIZE - 1) // PICK_PAGE_SIZE)
    page = max(0, min(session.page, pages - 1))
    session.page = page
    start = page * PICK_PAGE_SIZE
    chunk = peek.items[start : start + PICK_PAGE_SIZE]
    lines = [
        f"**📂 115 挑文件 / 选季**（第 {page + 1}/{pages} 页）",
        path_hdr + (f" · 已选 **{len(session.selected_ids)}** 项" if session.selected_ids else ""),
        "──────────────────",
    ]
    if session.owned_hints:
        lines.append(f"⚠️ **库内已有**：{' / '.join(session.owned_hints[:2])}（防重复提醒）")
    for offset, item in enumerate(chunk, start=1):
        mark = "✓" if item.item_id in session.selected_ids else "○"
        icon = "📁" if item.is_dir else "🎬"
        sz = f" · {fmt_bytes(item.size_bytes)}" if item.size_bytes else ""
        lines.append(f"`{offset}.` {mark} {icon} {short_text(item.name, 32)}{sz}")
    if session.status_note:
        lines.append(f"──────────────────\n{session.status_note}")

    buttons = []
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
        adult_pick_lbl = f"🗂 存扩展库 ({sel_n})" if stealth else f"🔞 存长视频 ({sel_n})"
        buttons.append(
            [
                Button.inline(f"🎬 存影视库 ({sel_n})", f"ui:ol:s:ss:{token}:c".encode()),
                Button.inline(adult_pick_lbl, f"ui:ol:s:ss:{token}:a".encode()),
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


def render_share_batch_card(
    token: str,
    session: ShareBatchSession,
    *,
    stealth: bool = False,
) -> tuple[str, list[list[Any]]]:
    """Render paginated chooser when >= 3 115 shares arrive in one message."""

    page_size = 5
    total = len(session.shares)
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(session.page, pages - 1))
    session.page = page
    start = page * page_size
    chunk = session.shares[start : start + page_size]

    lines = [
        f"**☁️ 批量 115 分享 · 共 {total} 条**（第 {page + 1}/{pages} 页）",
        "──────────────────",
        "点序号逐条预览挑文件，或选择单一目标库整批转存：",
    ]
    for offset, share in enumerate(chunk, start=1):
        pwd = f"提取码 `{share.password}`" if share.password else "无提取码"
        lines.append(f"`{offset}.` `{share.code}` · {pwd}")
    if session.status_note:
        lines.append(f"──────────────────\n{session.status_note}")

    buttons: list[list[Any]] = []
    open_row: list[Any] = []
    for offset, share in enumerate(chunk, start=1):
        abs_idx = start + offset - 1
        open_row.append(Button.inline(f"#{offset} {share.code[:8]}", f"ui:ol:sb:o:{token}:{abs_idx}".encode()))
        if len(open_row) == 3:
            buttons.append(open_row)
            open_row = []
    if open_row:
        buttons.append(open_row)

    adult_batch_lbl = "🗂 本批全存扩展库" if stealth else "🔞 本批全存长视频"
    buttons.append(
        [
            Button.inline("🎬 本批全存影视库", f"ui:ol:sb:bc:{token}".encode()),
            Button.inline(adult_batch_lbl, f"ui:ol:sb:ba:{token}".encode()),
        ]
    )
    nav: list[Any] = []
    if page > 0:
        nav.append(Button.inline("‹ 上页", f"ui:ol:sb:p:{token}:{page - 1}".encode()))
    if page + 1 < pages:
        nav.append(Button.inline("下页 ›", f"ui:ol:sb:p:{token}:{page + 1}".encode()))
    nav.append(Button.inline("✕ 关闭", f"ui:ol:cls:{token}".encode()))
    buttons.append(nav)
    return ("\n".join(lines), buttons)


def render_magnet_card(
    ol: PPEEOpenListClient,
    token: str,
    session: MagnetSession,
    *,
    stealth: bool = False,
) -> tuple[str, list[list[Any]]]:
    """Render magnet parsing card with explicit library choice and one-tap Undo/Move."""

    if session.redacted and session.last_submit is not None:
        count = max(1, session.last_submit.submitted)
        text = (
            "**🗂 扩展离线已提交**\n"
            "──────────────────\n"
            f"✅ 已提交 {count} 条离线至 `/@space/扩展库`（详情已隐身脱敏）。"
        )
        return (
            text,
            [
                [
                    Button.inline("↩️ 撤销（防误入）", f"ui:ol:m:un:{token}".encode()),
                    Button.inline("✕ 关闭", f"ui:ol:cls:{token}".encode()),
                ]
            ],
        )

    magnets = session.magnets
    rec_key = session.recommended
    rec_lbl, rec_path = target_display(ol, rec_key, stealth=stealth)
    rec_hint = f"{rec_lbl}（`{rec_path}`）"
    if session.last_submit is not None:
        header = "**🧲 磁力离线 · 已提交**"
    elif rec_key == "adult" and not stealth:
        header = "**🔞 成人磁力 · 请选择离线位置**"
    else:
        header = "**🧲 磁力解析 · 请选择离线位置**"

    codes = list(dict.fromkeys(m.adult_code for m in magnets if m.adult_code))
    lines = [
        f"{header} · 共 {len(magnets)} 条",
        "──────────────────",
    ]
    if codes and not stealth:
        code_str = " · ".join(f"`{c}`" for c in codes[:4]) + (" …" if len(codes) > 4 else "")
        lines.append(f"**识别番号**：{code_str}")
    lines.append(f"**参考分类**：{rec_hint}")
    if session.owned_hints:
        lines.append(f"⚠️ **库内已有**：{' / '.join(session.owned_hints[:2])}（防重复提醒）")
    lines.append("──────────────────")
    for idx, mag in enumerate(magnets[:6]):
        mark = "✓" if idx in session.selected else "○"
        tag_str = f" `[{'·'.join(mag.tags[:4])}]`" if mag.tags else ""
        sz_str = f" · {fmt_bytes(mag.size_bytes)}" if mag.size_bytes else ""
        meta = session.search_meta.get(mag.info_hash)
        meta_str = f" · {meta[0]} S:{meta[1]}" if meta and meta[1] > 0 else (f" · {meta[0]}" if meta and meta[0] else "")
        prefix = f"`{idx + 1}.` {mark} " if len(magnets) > 1 else "• "
        lines.append(f"{prefix}{short_text(mag.title, 38)}{sz_str}{meta_str}{tag_str}")
    if len(magnets) > 6:
        lines.append(f"… 共解析 {len(magnets)} 条（已选 {len(session.selected)} 条）")
    if session.status_note:
        lines.append(f"──────────────────\n{session.status_note}")
    if session.offline_note:
        lines.append(session.offline_note)
    if session.organize_note:
        lines.append(session.organize_note)

    if session.last_submit is not None:
        sub_to = session.last_submit.target_key
        sub_code = "a" if sub_to == "adult" else "c"
        alt_code = "a" if sub_to == "cinema" else "c"
        alt_lbl = ("🔀 撤回改投扩展库" if stealth else "🔀 撤回改投长视频") if alt_code == "a" else "🔀 撤回改投影视库"
        buttons: list[list[Any]] = [
            [
                Button.inline("↩️ 撤销（防误入）", f"ui:ol:m:un:{token}".encode()),
                Button.inline(alt_lbl, f"ui:ol:m:mv:{token}:{alt_code}".encode()),
            ]
        ]
        if session.dead_seed and len(magnets) > 1:
            buttons.append([Button.inline("🔄 撤回死种并换下一条", f"ui:ol:m:sw:{token}:{sub_code}".encode())])
        if session.tmdb_token and session.tmdb_candidates:
            for cidx, cand in enumerate(session.tmdb_candidates[:3]):
                ct = short_text(str(cand.get("title") or ""), 20)
                cy = f" ({cand['year']})" if cand.get("year") else ""
                buttons.append([Button.inline(f"🎯 {ct}{cy}", f"ui:ol:tm:s:{session.tmdb_token}:{cidx}".encode())])
        if session.media_path and sub_to == "cinema":
            buttons.append([Button.inline("🔤 搜挂中文字幕", f"ui:ol:sub:m:{token}".encode())])
        bottom_m: list[Any] = []
        if sub_to == "adult" and stealth:
            bottom_m.append(Button.inline("🙈 立即脱敏", f"ui:ol:mask:m:{token}".encode()))
        bottom_m.append(Button.inline("✕ 关闭", f"ui:ol:cls:{token}".encode()))
        buttons.append(bottom_m)
        return ("\n".join(lines), buttons)

    buttons = []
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
    cnt = f" ({sel_cnt})" if len(magnets) > 1 else ""
    adult_go_lbl = f"🗂 离线扩展库{cnt}" if stealth else f"🔞 离线长视频{cnt}"
    buttons.append(
        [
            Button.inline(f"🎬 离线影视库{cnt}", f"ui:ol:m:go:{token}:c".encode()),
            Button.inline(adult_go_lbl, f"ui:ol:m:go:{token}:a".encode()),
        ]
    )
    bottom: list[Any] = []
    if len(magnets) > 1:
        bottom.append(Button.inline(f"☑️ 全选 ({len(magnets)})", f"ui:ol:m:all:{token}".encode()))
    bottom.append(Button.inline("✕ 取消", f"ui:ol:cls:{token}".encode()))
    buttons.append(bottom)
    return ("\n".join(lines), buttons)


def render_search_card(
    token: str,
    session: SearchSession,
    *,
    stealth: bool = False,
) -> tuple[str, list[list[Any]]]:
    """Render paginated & filterable search results with direct library chooser."""

    all_hits = session.hits
    n115 = sum(1 for h in all_hits if h.get("kind") == "115")
    nmag = sum(1 for h in all_hits if h.get("kind") == "magnet")
    if session.kind_filter == "115":
        filtered = [h for h in all_hits if h.get("kind") == "115"]
    elif session.kind_filter == "magnet":
        filtered = [h for h in all_hits if h.get("kind") == "magnet"]
    else:
        filtered = all_hits

    page_size = 6
    pages = max(1, (len(filtered) + page_size - 1) // page_size)
    page = max(0, min(session.page, pages - 1))
    session.page = page
    start = page * page_size
    chunk = filtered[start : start + page_size]

    lines = [
        f"**🔍 站内找资源**：`{short_text(session.query, 28)}`（共 {len(all_hits)} 条 · 第 {page + 1}/{pages} 页）",
        "──────────────────",
    ]
    if session.in_library:
        owned = "、".join(short_text(str(x.get("title") or x.get("name") or ""), 16) for x in session.in_library[:3])
        lines.append(f"📚 **片库已有**：{owned}（避免重复入库）")
    if not chunk:
        lines.append("当前筛选下暂无条目，可切换筛选或换个关键词重试。")
    else:
        orig_index_by_id = {id(hit): i for i, hit in enumerate(all_hits)}
        for offset, hit in enumerate(chunk, start=1):
            icon = "☁️115" if hit.get("kind") == "115" else "🧲"
            sz = hit.get("size_str") or (fmt_bytes(int(hit["size"])) if hit.get("size") else "")
            sd = int(hit.get("seeders") or 0)
            sd_str = f"S:{sd}" if sd > 0 else ""
            tags = hit.get("tags") or []
            tag_str = f" `[{'·'.join(str(t) for t in tags[:3])}]`" if tags else ""
            src = str(hit.get("source") or "")
            meta = " · ".join(part for part in (sz, sd_str, src) if part)
            lines.append(f"`{offset}.` {icon} {short_text(str(hit.get('title') or ''), 34)}\n    {meta}{tag_str}")
        lines.append("──────────────────\n点下方序号预览或选择存入目标库（支持撤销）。")
    if session.status_note:
        lines.append(f"──────────────────\n{session.status_note}")

    buttons: list[list[Any]] = []
    if n115 > 0 and nmag > 0:
        f_k = session.kind_filter
        buttons.append(
            [
                Button.inline(f"{'● ' if f_k == 'all' else ''}全部({len(all_hits)})", f"ui:ol:f:k:{token}:all".encode()),
                Button.inline(f"{'● ' if f_k == '115' else ''}☁️115({n115})", f"ui:ol:f:k:{token}:115".encode()),
                Button.inline(f"{'● ' if f_k == 'magnet' else ''}🧲磁力({nmag})", f"ui:ol:f:k:{token}:mag".encode()),
            ]
        )

    orig_index_by_id = {id(hit): i for i, hit in enumerate(all_hits)}
    row: list[Any] = []
    for offset, hit in enumerate(chunk, start=1):
        act_icon = "☁️" if hit.get("kind") == "115" else "🧲"
        orig_idx = orig_index_by_id.get(id(hit), start + offset - 1)
        row.append(Button.inline(f"{act_icon} 选 #{offset}", f"ui:ol:f:op:{token}:{orig_idx}".encode()))
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    nav: list[Any] = []
    if page > 0:
        nav.append(Button.inline("‹ 上页", f"ui:ol:f:p:{token}:{page - 1}".encode()))
    if page + 1 < pages:
        nav.append(Button.inline("下页 ›", f"ui:ol:f:p:{token}:{page + 1}".encode()))
    if nav:
        buttons.append(nav)

    adult_switch = "🗂 改搜扩展磁力" if stealth else "🔞 改搜私密磁力"
    buttons.append(
        [
            Button.inline("🔍 换个片名", b"ui:ol:f:ask"),
            Button.inline(adult_switch, f"ui:ol:f:ad:{token}".encode()),
            Button.inline("‹ 115", b"ui:ol:home"),
        ]
    )
    return ("\n".join(lines), buttons)


def render_text_intent_card(
    token: str,
    session: TextIntentSession,
    *,
    stealth: bool = False,
) -> tuple[str, list[list[Any]]]:
    """Render zero-command intent prompt when a plain title/actor name arrives."""

    code, _tags = parse_adult_code(session.query)
    lines = [
        f"**🔍 识别关键词**：`{short_text(session.query, 34)}`",
        "──────────────────",
        "请选择检索方向（搜到后再自选目标库）：",
    ]
    if code and not stealth:
        lines[0] = f"**🔞 识别番号**：`{code}`"
    if session.cinema_hints:
        lines.append(f"⚠️ **影视库已有**：{' / '.join(session.cinema_hints[:2])}")
    if session.adult_hints:
        hint_lbl = "扩展库已有" if stealth else "长视频已有"
        lines.append(f"⚠️ **{hint_lbl}**：{' / '.join(session.adult_hints[:2])}")
    second_btn = "🗂 搜扩展磁力" if stealth else "🔞 搜私密磁力 (番号/演员)"
    buttons = [
        [Button.inline("🎬 搜影视资源 (115+BT)", f"ui:ol:q:m:{token}".encode())],
        [Button.inline(second_btn, f"ui:ol:q:a:{token}".encode())],
        [Button.inline("✕ 取消", f"ui:ol:q:x:{token}".encode())],
    ]
    return ("\n".join(lines), buttons)
