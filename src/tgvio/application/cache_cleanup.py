from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import logging
from pathlib import Path
import shutil
import time

from tgvio.application.auto_recovery import archive_failure_waits_for_recovery
from tgvio.application.ports import JobRepository
from tgvio.domain.archive import (
    ARCHIVE_CONTENT_UNVERIFIED, ArchiveObjectState, ArchivePackageState, ArchivePolicy,
)
from tgvio.domain.job import Job, JobState
from tgvio.observability import log_event


_ARCHIVE_ACTIVE = {
    ArchivePackageState.PLANNED,
    ArchivePackageState.STAGING,
    ArchivePackageState.UPLOADING,
    ArchivePackageState.VERIFYING,
}
_AUTO_CLEAN_STATES = (JobState.SUCCEEDED, JobState.CANCELLED)


@dataclass(frozen=True, slots=True)
class CacheStats:
    bytes_used: int
    managed_dirs: int
    eligible_jobs: int
    blocked_by_archive: int
    retention_hours: int


@dataclass(frozen=True, slots=True)
class CacheCleanupResult:
    removed_jobs: int
    removed_bytes: int
    blocked_by_archive: int


class CacheCleanupService:
    """Safely remove managed local cache only after a job is terminal."""

    def __init__(
        self,
        repository: JobRepository,
        download_root: Path,
        *,
        retention_hours: int,
    ) -> None:
        self._repository = repository
        self._download_root = download_root.resolve()
        self._retention_hours = max(1, int(retention_hours))
        self._cleanup_lock = asyncio.Lock()

    async def stats(self) -> CacheStats:
        jobs = await self._repository.list_by_states(_AUTO_CLEAN_STATES)
        eligible = 0
        blocked = 0
        for job in jobs:
            if not await asyncio.to_thread(self._has_cache, job):
                continue
            if not self._age_due(job):
                continue
            if await self._archive_blocks(job):
                blocked += 1
            else:
                eligible += 1
        bytes_used, managed_dirs = await asyncio.to_thread(self._disk_usage)
        return CacheStats(
            bytes_used=bytes_used,
            managed_dirs=managed_dirs,
            eligible_jobs=eligible,
            blocked_by_archive=blocked,
            retention_hours=self._retention_hours,
        )

    async def cleanup_candidates(self, *, force: bool = False) -> tuple[str, ...]:
        """Return the exact safe Job set a cleanup would currently consider."""
        jobs = await self._repository.list_by_states(_AUTO_CLEAN_STATES)
        candidates: list[str] = []
        for job in jobs:
            if not await asyncio.to_thread(self._has_cache, job):
                continue
            if not force and not self._age_due(job):
                continue
            if await self._archive_blocks(job):
                continue
            candidates.append(job.id)
        return tuple(sorted(candidates))

    async def cleanup(
        self,
        *,
        force: bool = False,
        job_ids: tuple[str, ...] | None = None,
    ) -> CacheCleanupResult:
        # Completion hooks and the periodic worker share this service. Re-read
        # eligible Jobs under one lock so they cannot remove/save the same cache.
        async with self._cleanup_lock:
            return await self._cleanup(force=force, job_ids=job_ids)

    async def _cleanup(
        self,
        *,
        force: bool,
        job_ids: tuple[str, ...] | None,
    ) -> CacheCleanupResult:
        jobs = await self._repository.list_by_states(_AUTO_CLEAN_STATES)
        requested = None if job_ids is None else frozenset(str(value) for value in job_ids)
        removed_jobs = 0
        removed_bytes = 0
        blocked = 0
        for job in jobs:
            if requested is not None and job.id not in requested:
                continue
            if not await asyncio.to_thread(self._has_cache, job):
                continue
            if not force and not self._age_due(job):
                continue
            if await self._archive_blocks(job):
                blocked += 1
                if job.state == JobState.SUCCEEDED:
                    removed_bytes += await self._reclaim_publish_scratch(job)
                continue
            path = self._job_dir(job.id)
            size = await asyncio.to_thread(self._path_size, path)
            await asyncio.to_thread(self._remove_tree, path)
            cleaned_items = []
            for item in job.items:
                metadata = dict(item.metadata)
                metadata["cache_cleaned"] = True
                cleaned_items.append(replace(item, local_path=None, metadata=metadata))
            job.items = cleaned_items
            await self._repository.save(job)
            removed_jobs += 1
            removed_bytes += size
        if job_ids is None:
            orphan_jobs, orphan_bytes = await self._sweep_orphan_dirs(force=force)
            removed_jobs += orphan_jobs
            removed_bytes += orphan_bytes
        return CacheCleanupResult(
            removed_jobs=removed_jobs,
            removed_bytes=removed_bytes,
            blocked_by_archive=blocked,
        )

    async def _sweep_orphan_dirs(self, *, force: bool) -> tuple[int, int]:
        if not self._download_root.is_dir():
            return 0, 0
        removed = 0
        freed = 0
        now_ts = time.time()
        min_orphan_hours = min(float(self._retention_hours), 6.0)
        for path in list(self._download_root.glob("job-*")):
            if not path.is_dir() or path.is_symlink():
                continue
            try:
                if path.resolve().parent != self._download_root:
                    continue
            except OSError:
                continue
            cand_id = path.name[4:]
            if not cand_id:
                continue
            job = await self._repository.get(cand_id)
            if job is not None:
                continue
            try:
                age_hours = max(0.0, (now_ts - path.stat().st_mtime) / 3600.0)
            except OSError:
                continue
            if not force and age_hours < min_orphan_hours:
                continue
            size = await asyncio.to_thread(self._path_size, path)
            await asyncio.to_thread(self._remove_tree, path)
            removed += 1
            freed += size
            log_event(
                logging.getLogger("tgvio.cache_cleanup"),
                logging.INFO,
                "cache.orphan_dir.removed",
                orphan_job_id=cand_id,
                freed_bytes=size,
            )
        return removed, freed

    async def _archive_blocks(self, job: Job) -> bool:
        package = await self._repository.get_archive_package_for_job(job.id)
        if package is None:
            return False
        if package.state in _ARCHIVE_ACTIVE:
            return True
        if package.state != ArchivePackageState.FAILED:
            return False
        if package.archive_policy == ArchivePolicy.REQUIRED:
            return True
        if package.error_code == ARCHIVE_CONTENT_UNVERIFIED or any(
            obj.state in {
                ArchiveObjectState.UPLOADING, ArchiveObjectState.VERIFYING,
                ArchiveObjectState.STORED, ArchiveObjectState.FAILED,
            }
            for obj in package.objects
        ):
            return True
        # Retry transitions replace the package error; a subsequent probe
        # failure still does not resolve the earlier ambiguity.
        if any(
            event.detail.get("error_code") == ARCHIVE_CONTENT_UNVERIFIED
            for event in await self._repository.list_archive_events(package.id)
        ):
            return True
        return archive_failure_waits_for_recovery(job, package)

    async def _reclaim_publish_scratch(self, job: Job) -> int:
        """Drop temporary Telegram split/transcode files once channel publish succeeds,
        even while WebDAV is still uploading the canonical media."""

        publish_dir = self._job_dir(job.id) / "publish"
        if not publish_dir.is_dir() or publish_dir.is_symlink():
            return 0
        package = await self._repository.get_archive_package_for_job(job.id)
        if package is not None:
            resolved_publish = publish_dir.resolve()
            for obj in package.objects:
                try:
                    if Path(obj.local_path).resolve().is_relative_to(resolved_publish):
                        return 0
                except OSError:
                    return 0
        size = await asyncio.to_thread(self._path_size, publish_dir)
        await asyncio.to_thread(self._remove_tree, publish_dir)
        return size

    def _age_due(self, job: Job) -> bool:
        if job.state == JobState.SUCCEEDED:
            return True
        value = job.updated_at or job.created_at
        if not value:
            return False
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return False
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age_hours = (datetime.now(timezone.utc) - stamp).total_seconds() / 3600.0
        return age_hours >= self._retention_hours

    def _job_dir(self, job_id: str) -> Path:
        path = self._download_root / f"job-{job_id}"
        if path.is_symlink() or path.resolve().parent != self._download_root:
            raise ValueError("managed cache path escaped download root")
        return path

    def _has_cache(self, job: Job) -> bool:
        if any(item.local_path for item in job.items):
            return True
        path = self._job_dir(job.id)
        return path.is_dir() and not path.is_symlink()

    def _disk_usage(self) -> tuple[int, int]:
        if not self._download_root.is_dir():
            return 0, 0
        total = 0
        count = 0
        for path in self._download_root.glob("job-*"):
            if not path.is_dir():
                continue
            count += 1
            total += self._path_size(path)
        return total, count

    @staticmethod
    def _path_size(path: Path) -> int:
        if not path.is_dir():
            return 0
        total = 0
        for child in path.rglob("*"):
            try:
                if child.is_file() and not child.is_symlink():
                    total += child.stat().st_size
            except OSError:
                continue
        return total

    @staticmethod
    def _remove_tree(path: Path) -> None:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)


class CacheCleanupRuntime:
    def __init__(
        self,
        service: CacheCleanupService,
        *,
        interval_minutes: int,
    ) -> None:
        self._service = service
        self._interval_seconds = max(60, int(interval_minutes) * 60)
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="tgvio-cache-cleanup")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def stats(self) -> CacheStats:
        return await self._service.stats()

    async def cleanup_candidates(self, *, force: bool = False) -> tuple[str, ...]:
        return await self._service.cleanup_candidates(force=force)

    async def cleanup(
        self,
        *,
        force: bool = False,
        job_ids: tuple[str, ...] | None = None,
    ) -> CacheCleanupResult:
        return await self._service.cleanup(force=force, job_ids=job_ids)

    async def _run(self) -> None:
        while True:
            try:
                await self._service.cleanup(force=False)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(self._interval_seconds)
