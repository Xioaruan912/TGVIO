"""Proactive monitor for PPEEopenlist 115 Cloud health, circuit breaker, and free space."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import time
from typing import Any, Protocol

from tgvio.application.runtime_flags import RuntimeFlags
from tgvio.observability import log_event


class OpenListStatsPort(Protocol):
    async def stats(self) -> dict[str, Any]: ...


class OpenListHealthMonitor:
    """Periodically checks 115 Cloud status and sends deduplicated owner alerts."""

    def __init__(
        self,
        openlist: OpenListStatsPort,
        notify_fn: Callable[[str], Awaitable[None]],
        runtime_flags: RuntimeFlags,
        *,
        interval_seconds: float = 900.0,
        low_space_gb: int = 50,
        cooldown_seconds: float = 21600.0,
    ) -> None:
        self._ol = openlist
        self._notify = notify_fn
        self._flags = runtime_flags
        self._interval = max(10.0, float(interval_seconds))
        self._low_space_bytes = max(1, int(low_space_gb)) * (1024**3)
        self._cooldown = max(60.0, float(cooldown_seconds))
        self._last_alert_at: dict[str, float] = {}
        self._active_issues: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._log = logging.getLogger("tgvio.openlist.monitor")

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="tgvio-openlist-monitor")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _run(self) -> None:
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log_event(self._log, logging.WARNING, "openlist.monitor.check_failed", exception_type=type(exc).__name__)
            await asyncio.sleep(self._interval)

    async def check_once(self) -> list[str]:
        if not self._flags.bool("alerts_enabled", True):
            return []
        st = await self._ol.stats()
        space = st.get("space") if isinstance(st.get("space"), dict) else {}
        state = st.get("state") if isinstance(st.get("state"), dict) else {}

        triggered: dict[str, str] = {}
        err_msg = str(space.get("error") or "").strip()
        if err_msg:
            triggered["storage_error"] = f"⚠️ **115 存储状态异常**：{err_msg[:120]}"

        if bool(state.get("circuit_open") or state.get("tripped")):
            triggered["circuit_open"] = "⚠️ **115 风控熔断已触发**：PPEEopenlist 正在冷却保护中，请避免高频刷新。"

        free_b = space.get("free_bytes")
        if isinstance(free_b, (int, float)) and 0 < int(free_b) < self._low_space_bytes:
            gib = int(free_b) / (1024**3)
            triggered["low_space"] = f"⚠️ **115 空间预警**：当前仅剩 {gib:.1f} GB。"

        now = time.monotonic()
        sent_keys: list[str] = []
        recovered = [k for k in ("storage_error", "circuit_open") if k in self._active_issues and k not in triggered]
        if recovered:
            for k in recovered:
                self._active_issues.discard(k)
            await self._notify("✅ **PPEEopenlist 115 状态已恢复正常**")

        for key, text in triggered.items():
            last = self._last_alert_at.get(key)
            if last is None or (now - last) >= self._cooldown:
                self._last_alert_at[key] = now
                self._active_issues.add(key)
                sent_keys.append(key)
                await self._notify(text)
        return sent_keys
