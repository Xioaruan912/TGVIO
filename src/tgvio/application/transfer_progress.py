"""Task-scoped byte progress propagation for transfer adapters.

Uses a ``ContextVar`` so ``PublishExecutionEngine`` and ``ArchiveExecutor`` can
receive live byte progress from Telegram and WebDAV upload transports without
breaking existing transport Protocol signatures or test doubles.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

from tgvio.application.ports import TransferProgressCallback
from tgvio.domain.progress import JobProgress

_CURRENT_PROGRESS: ContextVar[TransferProgressCallback | None] = ContextVar(
    "tgvio_transfer_progress",
    default=None,
)
_ARCHIVE_PROGRESS: dict[str, JobProgress] = {}


def set_live_archive_progress(job_id: str, progress: JobProgress) -> None:
    """Record live in-process byte/phase progress for one archive upload."""

    _ARCHIVE_PROGRESS[str(job_id)] = progress


def get_live_archive_progress(job_id: str) -> JobProgress | None:
    """Return the latest live archive progress for ``job_id``, if active."""

    return _ARCHIVE_PROGRESS.get(str(job_id))


def clear_live_archive_progress(job_id: str) -> None:
    """Clear live archive progress once an archive package terminates."""

    _ARCHIVE_PROGRESS.pop(str(job_id), None)


def get_transfer_progress_callback() -> TransferProgressCallback | None:
    """Return the active transfer progress callback for the current task, if any."""

    return _CURRENT_PROGRESS.get()


def emit_transfer_progress(current: int, total: int | None) -> None:
    """Best-effort report of byte progress to the active task callback."""

    callback = _CURRENT_PROGRESS.get()
    if callback is None:
        return
    try:
        callback(max(0, int(current or 0)), None if total is None else max(0, int(total)))
    except Exception:  # noqa: BLE001 - progress telemetry must never abort a transfer
        return


@contextmanager
def transfer_progress_scope(
    callback: TransferProgressCallback | None,
) -> Iterator[None]:
    """Bind ``callback`` for the current async task and its spawned subtasks."""

    token = _CURRENT_PROGRESS.set(callback)
    try:
        yield
    finally:
        _CURRENT_PROGRESS.reset(token)
