"""Unified flood-safe live progress cards for all TGVIO Telegram Bot transfers.

Provides:
- ``SpeedEstimator``: rolling throughput calculation that resets cleanly on
  phase switches or retries.
- ``ThrottledStatusEditor``: single-flight, rate-limited message editor used by
  Douyin direct downloads/uploads and interactive long operations.
- ``LiveJobTracker``: per-chat live progress card that tracks active TGVIO
  pipeline jobs through download → analysis → channel upload → WebDAV upload →
  verification → instant cache cleanup, settling into a clean final receipt.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import time
from typing import Any, Awaitable, Callable

from telethon import Button

from tgvio.domain.progress import (
    describe_progress_phase,
    format_compact_progress,
    format_progress_bar,
    format_transfer_bytes,
    format_transfer_line,
    progress_percent,
)

_ACTIVE_ARCHIVE_STATES = frozenset({"planned", "staging", "uploading", "verifying"})
_TERMINAL_JOB_STATES = frozenset({"succeeded", "failed", "cancelled"})


class SpeedEstimator:
    """Compute smoothed transfer throughput (bytes/sec) without wild spikes."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._phase_key: str = ""
        self._anchor_bytes: int = 0
        self._anchor_time: float = 0.0
        self._last_bytes: int = 0
        self._last_time: float = 0.0
        self._ema_bps: float | None = None

    def update(self, phase_key: str, current_bytes: int) -> float | None:
        now = self._clock()
        cur = max(0, int(current_bytes or 0))
        if phase_key != self._phase_key or cur < self._last_bytes:
            self._phase_key = phase_key
            self._anchor_bytes = cur
            self._anchor_time = now
            self._last_bytes = cur
            self._last_time = now
            self._ema_bps = None
            return None
        dt = now - self._last_time
        db = cur - self._last_bytes
        if dt >= 0.4 and db > 0:
            instant = db / dt
            self._ema_bps = instant if self._ema_bps is None else (0.45 * instant + 0.55 * self._ema_bps)
            self._last_bytes = cur
            self._last_time = now
        elif self._ema_bps is None and now - self._anchor_time >= 0.5 and cur > self._anchor_bytes:
            self._ema_bps = (cur - self._anchor_bytes) / (now - self._anchor_time)
        return self._ema_bps


class ThrottledStatusEditor:
    """Single-flight, flood-safe message editor for live inline progress ticks."""

    def __init__(
        self,
        edit_fn: Callable[[str, Any], Awaitable[None]],
        *,
        min_interval: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._edit_fn = edit_fn
        self._min_interval = max(0.2, float(min_interval))
        self._clock = clock
        self._last_text: str = ""
        self._last_edit_at: float = 0.0
        self._backoff_until: float = 0.0
        self._inflight: asyncio.Task | None = None
        self._log = logging.getLogger("tgvio.telegram.live_progress")

    def schedule(self, text: str, buttons: Any = None, *, force: bool = False) -> None:
        """Schedule an in-place edit if interval allows and no edit is in flight."""

        if text == self._last_text:
            return
        now = self._clock()
        if now < self._backoff_until:
            return
        if not force and self._last_edit_at > 0 and now - self._last_edit_at < self._min_interval:
            return
        if self._inflight is not None and not self._inflight.done():
            return
        self._last_text = text
        self._last_edit_at = now
        self._inflight = asyncio.create_task(
            self._apply(text, buttons),
            name="tgvio-live-progress-edit",
        )

    async def flush(self, text: str, buttons: Any = None) -> None:
        """Await any pending edit and apply a final state update immediately."""

        if self._inflight is not None and not self._inflight.done():
            await asyncio.gather(self._inflight, return_exceptions=True)
        if text == self._last_text:
            return
        now = self._clock()
        if now < self._backoff_until:
            return
        self._last_text = text
        self._last_edit_at = now
        await self._apply(text, buttons)

    async def wait(self) -> None:
        if self._inflight is not None and not self._inflight.done():
            await asyncio.gather(self._inflight, return_exceptions=True)

    async def _apply(self, text: str, buttons: Any) -> None:
        try:
            await self._edit_fn(text, buttons)
        except Exception as exc:  # noqa: BLE001 - UI progress must never break transfer
            name = type(exc).__name__
            if name == "MessageNotModifiedError":
                return
            seconds = getattr(exc, "seconds", None)
            if seconds is not None:
                self._backoff_until = self._clock() + max(1.0, float(seconds)) + 1.0
                return
            self._log.debug("live_progress.edit.skipped type=%s", name)


@dataclass
class _ChatLiveSession:
    chat_id: int
    message_id: int | None = None
    job_ids: list[str] = field(default_factory=list)
    speeds: dict[str, SpeedEstimator] = field(default_factory=dict)
    last_text: str = ""
    last_edit_at: float = 0.0
    backoff_until: float = 0.0
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None


class LiveJobTracker:
    """Render and live-update one clean Apple-style progress card per chat."""

    def __init__(
        self,
        client,
        control,
        *,
        poll_interval: float = 2.0,
        min_edit_interval: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._control = control
        self._poll_interval = max(0.05, float(poll_interval))
        self._min_edit_interval = max(0.05, float(min_edit_interval))
        self._clock = clock
        self._sessions: dict[int, _ChatLiveSession] = {}
        self._log = logging.getLogger("tgvio.telegram.live_progress")

    async def track_jobs(
        self,
        chat_id: int,
        job_ids: list[str] | tuple[str, ...],
        *,
        existing_message: Any = None,
    ) -> None:
        """Start or extend a live progress card for ``job_ids`` in ``chat_id``."""

        clean_ids = [str(jid) for jid in job_ids if str(jid).strip()]
        if not clean_ids:
            return
        cid = int(chat_id)
        session = self._sessions.get(cid)
        if session is not None and session.task is not None and not session.task.done():
            for jid in clean_ids:
                if jid not in session.job_ids:
                    session.job_ids.append(jid)
            if existing_message is not None and session.message_id is None:
                session.message_id = int(getattr(existing_message, "id", existing_message))
            session.wake.set()
            return

        msg_id = (
            int(getattr(existing_message, "id", existing_message))
            if existing_message is not None
            else None
        )
        session = _ChatLiveSession(chat_id=cid, message_id=msg_id, job_ids=list(dict.fromkeys(clean_ids)))
        self._sessions[cid] = session
        done = await self._refresh_once(session, force=True)
        if not done:
            session.task = asyncio.create_task(
                self._poll_loop(session),
                name=f"tgvio-live-jobs-{cid}",
            )
        else:
            self._sessions.pop(cid, None)

    async def stop(self) -> None:
        tasks = [
            session.task
            for session in self._sessions.values()
            if session.task is not None and not session.task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._sessions.clear()

    async def _poll_loop(self, session: _ChatLiveSession) -> None:
        try:
            while True:
                session.wake.clear()
                try:
                    await asyncio.wait_for(session.wake.wait(), timeout=self._poll_interval)
                except TimeoutError:
                    pass
                done = await self._refresh_once(session, force=False)
                if done:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._log.warning("live_progress.poll.failed type=%s", type(exc).__name__)
        finally:
            if self._sessions.get(session.chat_id) is session:
                self._sessions.pop(session.chat_id, None)

    async def _load_snapshots(self, job_ids: list[str]) -> list[dict[str, Any]]:
        snapshots: list[dict[str, Any]] = []
        for jid in job_ids:
            try:
                snapshots.append(await self._control.job(jid))
            except Exception:  # noqa: BLE001
                continue
        return snapshots

    async def _refresh_once(self, session: _ChatLiveSession, *, force: bool) -> bool:
        snapshots = await self._load_snapshots(session.job_ids)
        if not snapshots:
            return True
        all_done = all(is_job_fully_terminal(snap) for snap in snapshots)
        text, buttons = self._render_session(session, snapshots, all_done=all_done)
        await self._deliver(session, text, buttons, force=(force or all_done))
        return all_done

    async def _deliver(
        self,
        session: _ChatLiveSession,
        text: str,
        buttons: list[list[Any]],
        *,
        force: bool,
    ) -> None:
        if text == session.last_text and session.message_id is not None:
            return
        now = self._clock()
        if now < session.backoff_until:
            return
        if not force and session.last_edit_at > 0 and now - session.last_edit_at < self._min_edit_interval:
            return
        try:
            if session.message_id is None:
                sent = await self._client.send_message(
                    session.chat_id,
                    text,
                    buttons=buttons,
                    link_preview=False,
                )
                session.message_id = int(getattr(sent, "id", 0) or 0) or None
            else:
                await self._client.edit_message(
                    session.chat_id,
                    session.message_id,
                    text,
                    buttons=buttons,
                    link_preview=False,
                )
            session.last_text = text
            session.last_edit_at = now
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            if name == "MessageNotModifiedError":
                session.last_text = text
                return
            seconds = getattr(exc, "seconds", None)
            if seconds is not None:
                session.backoff_until = now + max(1.0, float(seconds)) + 1.0
                return
            self._log.debug("live_progress.deliver.skipped type=%s", name)

    def _speed_for(self, session: _ChatLiveSession, key: str, phase_key: str, current: int) -> float | None:
        est = session.speeds.get(key)
        if est is None:
            est = SpeedEstimator(clock=self._clock)
            session.speeds[key] = est
        return est.update(phase_key, current)

    def _render_session(
        self,
        session: _ChatLiveSession,
        snapshots: list[dict[str, Any]],
        *,
        all_done: bool,
    ) -> tuple[str, list[list[Any]]]:
        if len(snapshots) == 1:
            return self._render_single(session, snapshots[0], done=all_done)
        return self._render_batch(session, snapshots, all_done=all_done)

    def _render_single(
        self,
        session: _ChatLiveSession,
        job: dict[str, Any],
        *,
        done: bool,
    ) -> tuple[str, list[list[Any]]]:
        no = job.get("number") or "?"
        jid = str(job["id"])
        archive_only = bool(job.get("archive_only"))
        arc = job.get("archive")
        title = (job.get("title") or "").strip()[:32]
        media = job.get("media") or {}
        media_cnt = int(media.get("video", 0)) + int(media.get("photo", 0)) + int(media.get("document", 0))
        size_text = format_transfer_bytes(job.get("size_bytes")) if job.get("size_bytes") else ""

        if done:
            failed = job["state"] == "failed" or (arc is not None and arc["state"] == "failed")
            cancelled = job["state"] == "cancelled"
            if cancelled:
                badge = "✕ 已取消"
            elif failed:
                badge = "⚠️ 出现异常"
            elif archive_only:
                badge = "✅ 已存入网盘"
            else:
                badge = "✅ 全部完成"
            lines = [f"**任务 #{no}** · {badge}", "──────────────────"]
            if title:
                lines.append(f"内容：{title}")
            if not archive_only and job["state"] == "succeeded":
                lines.append(f"📤 频道：已发布（{job.get('confirmed_messages', 0)} 条）")
            if arc is not None:
                if arc["state"] == "committed":
                    lines.append(f"☁️ 网盘：已上传并校验（{arc['stored']}/{arc['objects']}）")
                elif arc["state"] == "failed":
                    err_title = (arc.get("error") or {}).get("title") or "网盘上传失败"
                    lines.append(f"⚠️ 网盘：{err_title}")
            if job["state"] == "failed":
                err = job.get("error") or {}
                lines.append(f"⚠️ 原因：{err.get('title') or '任务执行失败'}")
            if not failed and not cancelled:
                lines.append("🧹 缓存：服务器本地缓存已清空")

            action_row: list[Any] = []
            if job.get("retryable"):
                action_row.append(Button.inline("🔄 重试任务", f"ui:ja:r:{jid}".encode()))
            if arc and arc.get("retryable"):
                action_row.append(Button.inline("☁️ 重存网盘", f"ui:ja:a:{jid}".encode()))
            buttons: list[list[Any]] = []
            if action_row:
                buttons.append(action_row)
            buttons.append(
                [
                    Button.inline("📄 查看详情", f"ui:jd:{jid}".encode()),
                    Button.inline("📋 任务队列", b"ui:jb:running:0"),
                ]
            )
            return ("\n".join(lines), buttons)

        header = f"**任务 #{no}**" + (" · 仅存网盘" if archive_only else "")
        if media_cnt:
            meta = f"{media_cnt} 项" + (f" · {size_text}" if size_text else "")
            header += f" · {meta}"
        lines = [header, "──────────────────"]
        if title:
            lines.append(f"内容：{title}")

        # Primary pipeline progress (download / analyze / channel publish)
        if job.get("held"):
            lines.append("⏸ **已暂停**")
        elif job["state"] == "succeeded":
            if not archive_only:
                lines.append("📤 频道：已发布完成")
        else:
            prog = job.get("progress")
            lines.append(self._format_job_phase_block(session, f"job:{jid}", job, prog))

        # Active WebDAV archive progress (rendered cleanly alongside or after publish)
        if arc is not None:
            arc_state = arc["state"]
            if arc_state == "committed":
                lines.append(f"☁️ 网盘：已备份到位（{arc['stored']}/{arc['objects']}）")
            elif arc_state == "failed":
                lines.append("⚠️ 网盘：备份失败")
            elif arc_state in _ACTIVE_ARCHIVE_STATES:
                arc_prog = arc.get("progress")
                if arc_prog and arc_prog.get("detail_code") == "uploading":
                    cur = int(arc_prog.get("current") or 0)
                    tot = int(arc_prog.get("total") or 0)
                    idx = arc_prog.get("item_index")
                    itot = arc_prog.get("item_total")
                    spd = self._speed_for(session, f"arc:{jid}", f"arc:{idx}:{tot}", cur)
                    lines.append(
                        format_transfer_line(
                            "☁️",
                            "上传网盘中",
                            cur,
                            tot,
                            speed_bps=spd,
                            item_index=idx,
                            item_total=itot,
                        )
                    )
                elif arc_state == "verifying" or (arc_prog and arc_prog.get("detail_code") == "verifying"):
                    lines.append("☁️ **校验网盘完整性中…**")
                elif job["state"] in {"planned", "publishing", "succeeded"}:
                    lines.append(f"☁️ **准备上传网盘**（{arc['stored']}/{arc['objects']}）")

        buttons = [
            [
                Button.inline("📄 详情", f"ui:jd:{jid}".encode()),
                Button.inline("📋 任务队列", b"ui:jb:running:0"),
            ]
        ]
        return ("\n".join(lines), buttons)

    def _format_job_phase_block(
        self,
        session: _ChatLiveSession,
        speed_key: str,
        job: dict[str, Any],
        prog: dict[str, Any] | None,
    ) -> str:
        if not prog:
            return f"⏳ **{job.get('state_label') or '排队中'}…**"
        phase = str(prog.get("phase") or "")
        detail = prog.get("detail_code")
        cur = int(prog.get("current") or 0)
        tot = int(prog.get("total") or 0)
        idx = prog.get("item_index")
        itot = prog.get("item_total")
        if phase == "downloading":
            spd = self._speed_for(session, speed_key, f"dl:{idx}:{tot}", cur)
            return format_transfer_line(
                "⬇️",
                "下载中",
                cur,
                tot,
                speed_bps=spd,
                item_index=idx,
                item_total=itot,
            )
        if phase == "publishing" and detail == "uploading":
            spd = self._speed_for(session, speed_key, f"up:{idx}:{tot}", cur)
            return format_transfer_line(
                "⬆️",
                "上传频道中",
                cur,
                tot,
                speed_bps=spd,
                item_index=idx,
                item_total=itot,
            )
        icon, verb = describe_progress_phase(phase, detail_code=detail)
        if phase == "publishing" and tot > 1:
            pct = progress_percent(cur, tot)
            bar = format_progress_bar(pct)
            return f"{icon} **{verb} {pct or 0}%**\n`{bar}` · 步骤 {cur}/{tot}"
        item_tag = f" ({int(idx) + 1}/{int(itot)})" if itot and int(itot) > 1 and idx is not None else ""
        return f"{icon} **{verb}{item_tag}…**"

    def _render_batch(
        self,
        session: _ChatLiveSession,
        snapshots: list[dict[str, Any]],
        *,
        all_done: bool,
    ) -> tuple[str, list[list[Any]]]:
        total = len(snapshots)
        completed = sum(1 for snap in snapshots if is_job_fully_succeeded(snap))
        failed = sum(1 for snap in snapshots if is_job_failed(snap))
        if all_done:
            badge = f"✅ 全部完成（{completed}/{total}）" if failed == 0 else f"⚠️ 完成 {completed}/{total} · 异常 {failed}"
            lines = [f"**TGVIO · 批量任务结算**", badge, "──────────────────"]
            if failed == 0:
                lines.append("🧹 已确认送达并清空服务器本地缓存。")
            else:
                lines.append("部分任务出现异常，可点下方「异常队列」一键重试。")
            buttons = [
                [
                    Button.inline("📋 查看异常" if failed else "📋 已完成", b"ui:jb:failed:0" if failed else b"ui:jb:completed:0"),
                    Button.inline("⌂ 控制台", b"ui:home"),
                ]
            ]
            return ("\n".join(lines), buttons)

        lines = [
            f"**TGVIO · 实时进度**（已完成 {completed}/{total}" + (f" · ⚠️ 异常 {failed}" if failed else "") + "）",
            "──────────────────",
        ]
        active_snaps = [snap for snap in snapshots if not is_job_fully_terminal(snap)]
        queued_count = 0
        shown = 0
        for snap in active_snaps:
            no = snap.get("number") or "?"
            jid = str(snap["id"])
            prog = snap.get("progress")
            arc = snap.get("archive")
            arc_prog = arc.get("progress") if arc else None
            is_active_transfer = (
                (prog is not None and prog.get("phase") in {"downloading", "analyzing", "publishing"})
                or (arc is not None and arc["state"] in {"staging", "uploading", "verifying"})
            )
            if not is_active_transfer and shown >= 2:
                queued_count += 1
                continue
            if shown >= 4:
                queued_count += 1
                continue
            shown += 1
            if shown == 1 and is_active_transfer:
                # Primary active job gets the full sleek bar + speed
                if snap["state"] == "succeeded" and arc_prog and arc_prog.get("detail_code") == "uploading":
                    cur = int(arc_prog.get("current") or 0)
                    tot = int(arc_prog.get("total") or 0)
                    spd = self._speed_for(session, f"arc:{jid}", f"arc:{arc_prog.get('item_index')}:{tot}", cur)
                    block = format_transfer_line(
                        "☁️", "上传网盘中", cur, tot,
                        speed_bps=spd, item_index=arc_prog.get("item_index"), item_total=arc_prog.get("item_total"),
                    )
                else:
                    block = self._format_job_phase_block(session, f"job:{jid}", snap, prog)
                lines.append(f"`#{no}` {block}")
            else:
                badge = compact_job_status(snap)
                lines.append(f"`#{no}` {badge}")
        if queued_count > 0:
            lines.append(f"⏳ 另有 {queued_count} 个任务排队等待中…")
        buttons = [[Button.inline("📋 任务队列", b"ui:jb:running:0"), Button.inline("⌂ 控制台", b"ui:home")]]
        return ("\n".join(lines), buttons)


def is_job_fully_terminal(job: dict[str, Any]) -> bool:
    if job.get("state") not in _TERMINAL_JOB_STATES:
        return False
    arc = job.get("archive")
    if arc is not None and arc.get("state") in _ACTIVE_ARCHIVE_STATES:
        return False
    return True


def is_job_fully_succeeded(job: dict[str, Any]) -> bool:
    if job.get("state") != "succeeded":
        return False
    arc = job.get("archive")
    if arc is not None and arc.get("state") != "committed":
        return False
    return True


def is_job_failed(job: dict[str, Any]) -> bool:
    if job.get("state") == "failed":
        return True
    arc = job.get("archive")
    return arc is not None and arc.get("state") == "failed"


def compact_job_status(job: dict[str, Any]) -> str:
    """One-line compact live badge combining pipeline & active WebDAV progress."""

    parts: list[str] = []
    prog = job.get("progress")
    arc = job.get("archive")
    if job.get("held"):
        parts.append("⏸ 已暂停")
    elif job.get("state") in _TERMINAL_JOB_STATES:
        if job.get("state") != "succeeded" or arc is None or arc.get("state") not in _ACTIVE_ARCHIVE_STATES:
            parts.append(str(job.get("state_label") or job.get("state")))
    elif prog:
        parts.append(
            format_compact_progress(
                str(prog.get("phase") or ""),
                prog.get("current"),
                prog.get("total"),
                detail_code=prog.get("detail_code"),
                item_index=prog.get("item_index"),
                item_total=prog.get("item_total"),
            )
        )
    else:
        parts.append(str(job.get("state_label") or "排队中"))

    if arc is not None:
        arc_prog = arc.get("progress")
        if arc.get("state") in _ACTIVE_ARCHIVE_STATES and arc_prog:
            parts.append(
                format_compact_progress(
                    str(arc_prog.get("phase") or "archiving"),
                    arc_prog.get("current"),
                    arc_prog.get("total"),
                    detail_code=arc_prog.get("detail_code"),
                    item_index=arc_prog.get("item_index"),
                    item_total=arc_prog.get("item_total"),
                )
            )
        elif arc.get("state") in _ACTIVE_ARCHIVE_STATES:
            parts.append(f"☁️ {arc['state_label']}")
        elif arc.get("state") == "failed":
            parts.append("⚠️ 网盘失败")
    return " · ".join(parts)
