from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class JobProgress:
    job_id: str
    phase: str
    current: int = 0
    total: int = 0
    item_index: int | None = None
    item_total: int = 0
    detail_code: str | None = None
    updated_at: str | None = None

    def __post_init__(self) -> None:
        if self.current < 0 or self.total < 0 or self.item_total < 0:
            raise ValueError("progress values must be non-negative")
        if self.item_index is not None and self.item_index < 0:
            raise ValueError("progress item index must be non-negative")


def progress_percent(current: int | None, total: int | None) -> int | None:
    """Return an integer percentage in ``0..100`` when ``total > 0``."""

    if total is None or int(total) <= 0:
        return None
    cur = max(0, int(current or 0))
    return max(0, min(100, int(cur * 100 / int(total))))


def format_progress_bar(percent: int | None, *, width: int = 10) -> str:
    """Render a compact uniform-width Unicode progress track."""

    slots = max(4, int(width))
    if percent is None:
        return "▱" * slots
    clamped = max(0, min(100, int(percent)))
    filled = int(round(clamped * slots / 100))
    return "▰" * filled + "▱" * (slots - filled)


def format_transfer_bytes(size: int | None) -> str:
    """Format byte counts concisely for live Telegram progress lines."""

    value = max(0, int(size or 0))
    if value < 1024:
        return f"{value} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.0f} KB"
    if value < 1024 * 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    return f"{value / (1024 * 1024 * 1024):.2f} GB"


def format_speed(bytes_per_second: float | None) -> str:
    """Format transfer throughput concisely, or empty string when unknown."""

    if bytes_per_second is None or bytes_per_second <= 0:
        return ""
    if bytes_per_second < 1024:
        return f"{bytes_per_second:.0f} B/s"
    if bytes_per_second < 1024 * 1024:
        return f"{bytes_per_second / 1024:.0f} KB/s"
    return f"{bytes_per_second / (1024 * 1024):.1f} MB/s"


def format_transfer_line(
    icon: str,
    verb: str,
    current: int | None,
    total: int | None,
    *,
    speed_bps: float | None = None,
    item_index: int | None = None,
    item_total: int | None = None,
    bar_width: int = 10,
) -> str:
    """Render a crisp single-line or two-part live transfer progress readout."""

    cur = max(0, int(current or 0))
    tot = max(0, int(total or 0))
    item_tag = ""
    if item_total is not None and int(item_total) > 1 and item_index is not None:
        item_tag = f" ({min(int(item_index) + 1, int(item_total))}/{int(item_total)})"
    pct = progress_percent(cur, tot)
    spd = format_speed(speed_bps)
    if pct is not None:
        bar = format_progress_bar(pct, width=bar_width)
        parts = [f"`{bar}`", f"{format_transfer_bytes(cur)} / {format_transfer_bytes(tot)}"]
        if spd:
            parts.append(spd)
        return f"{icon} **{verb}{item_tag} {pct}%**\n" + " · ".join(parts)
    if cur > 0:
        parts = [f"已传输 {format_transfer_bytes(cur)}"]
        if spd:
            parts.append(spd)
        return f"{icon} **{verb}{item_tag}…**\n" + " · ".join(parts)
    return f"{icon} **{verb}{item_tag}…**"


def format_compact_progress(
    phase: str,
    current: int | None,
    total: int | None,
    *,
    detail_code: str | None = None,
    item_index: int | None = None,
    item_total: int | None = None,
) -> str:
    """Render a compact one-line progress badge for job lists and Home status."""

    is_byte_phase = (
        phase == "downloading"
        or (phase == "publishing" and detail_code == "uploading")
        or (phase == "archiving" and detail_code == "uploading")
    )
    icon, verb = describe_progress_phase(phase, detail_code=detail_code)
    item_tag = ""
    if item_total is not None and int(item_total) > 1 and item_index is not None:
        item_tag = f"({min(int(item_index) + 1, int(item_total))}/{int(item_total)})"
    if is_byte_phase:
        pct = progress_percent(current, total)
        if pct is not None:
            return f"{icon} {verb}{item_tag} {pct}%"
        if current and int(current) > 0:
            return f"{icon} {verb}{item_tag} {format_transfer_bytes(current)}"
        return f"{icon} {verb}{item_tag}"
    if phase == "publishing" and total and int(total) > 1:
        pct = progress_percent(current, total)
        if pct is not None:
            return f"{icon} {verb} {pct}%"
    return f"{icon} {verb}{item_tag}"


def describe_progress_phase(phase: str, *, detail_code: str | None = None) -> tuple[str, str]:
    """Map ``JobProgress.phase`` + ``detail_code`` to a consistent icon + Chinese verb."""

    if phase == "downloading":
        return ("⬇️", "下载中")
    if phase == "analyzing":
        return ("🔍", "检查媒体")
    if phase == "publishing":
        if detail_code == "uploading":
            return ("⬆️", "上传频道")
        return ("📤", "发布频道")
    if phase == "archiving":
        if detail_code == "verifying":
            return ("☁️", "校验网盘")
        return ("☁️", "上传网盘")
    if phase == "archived":
        return ("✅", "已存网盘")
    if phase == "succeeded":
        return ("✅", "已完成")
    if phase == "failed":
        return ("⚠️", "异常")
    if phase == "cancelled":
        return ("✕", "已取消")
    return ("⏳", "排队中")
