from __future__ import annotations

from tgvio.application.archive_executor_support import *  # noqa: F401,F403
from tgvio.application.archive_planner import ARCHIVE_LAYOUT_VERSION_CLEAN


def is_clean_archive_layout(package: ArchivePackage) -> bool:
    return package.layout_version == ARCHIVE_LAYOUT_VERSION_CLEAN


class ArchiveCommitMixin:
    async def _stat_archive(self, path: str) -> ArchiveRemoteStat:
        try:
            return await self._transport.stat(path)
        except Exception as exc:
            raise ArchiveEvidenceError("archive remote object state could not be verified") from exc

    async def _write_manifest(
        self,
        package: ArchivePackage,
        work_root: str,
        capabilities: ArchiveCapabilities,
    ) -> None:
        payload = archive_json_bytes(package.manifest)
        expected_hash = package.manifest_sha256 or archive_json_sha256(package.manifest)
        if hashlib.sha256(payload).hexdigest() != expected_hash:
            raise ArchiveExecutionError("archive manifest hash changed after planning")
        path = f"{work_root}/manifest.json"
        if (await self._stat_archive(path)).exists:
            await self._verify_exact_metadata(path, payload, capabilities, require_content=True)
            return
        await self._transport.put_bytes(
            payload,
            path,
            content_type="application/json; charset=utf-8",
        )
        await self._verify_exact_metadata(
            f"{work_root}/manifest.json",
            payload,
            capabilities,
        )

    async def _write_complete_marker(
        self,
        package: ArchivePackage,
        capabilities: ArchiveCapabilities,
    ) -> None:
        payload = archive_json_bytes(archive_complete_marker(package))
        path = f"{package.remote_path}/_COMPLETE.json"
        if (await self._stat_archive(path)).exists:
            await self._verify_exact_metadata(path, payload, capabilities, require_content=True)
            return
        await self._transport.put_bytes(
            payload,
            path,
            content_type="application/json; charset=utf-8",
        )
        await self._verify_exact_metadata(path, payload, capabilities)

    async def _verify_final_package(
        self,
        package: ArchivePackage,
        capabilities: ArchiveCapabilities,
    ) -> None:
        if not await self._verify_objects(package, package.remote_path):
            raise ArchiveEvidenceError("archive final object is absent after commit operation")
        if is_clean_archive_layout(package):
            return
        manifest = archive_json_bytes(package.manifest)
        await self._verify_exact_metadata(
            f"{package.remote_path}/manifest.json",
            manifest,
            capabilities,
        )

    async def _committed_remote_is_valid(
        self,
        package: ArchivePackage,
        capabilities: ArchiveCapabilities,
    ) -> bool:
        if is_clean_archive_layout(package):
            return await self._verify_objects(package, package.remote_path, require_content=True, reconcile=True)
        marker = archive_json_bytes(archive_complete_marker(package))
        marker_path = f"{package.remote_path}/_COMPLETE.json"
        if not (await self._stat_archive(marker_path)).exists:
            return False
        await self._verify_exact_metadata(marker_path, marker, capabilities, require_content=True)
        if not await self._verify_objects(package, package.remote_path, require_content=True, reconcile=True):
            raise ArchiveEvidenceError("archive commit marker refers to a missing media object")
        await self._verify_exact_metadata(
            f"{package.remote_path}/manifest.json",
            archive_json_bytes(package.manifest),
            capabilities,
            require_content=True,
        )
        return True

    async def _verify_objects(
        self, package: ArchivePackage, root: str, *, require_content: bool = False, reconcile: bool = False,
    ) -> bool:
        objects = []
        for obj in package.objects:
            path = f"{root}/{obj.remote_relpath}"
            stat = await self._stat_archive(path)
            if not stat.exists:
                return False
            if stat.is_collection or stat.size_bytes != obj.size_bytes:
                raise ArchiveEvidenceError(f"archive remote object metadata conflicts at index {obj.object_index}")
            objects.append((obj, path, stat))
        if require_content:
            for obj, path, _ in objects:
                await self._verify_existing_object(obj, path)
            if reconcile:
                for obj, _, stat in objects:
                    await self._record_verified_object(obj, stat)
        return bool(objects)

    async def _record_verified_object(self, obj: ArchiveObject, stat: ArchiveRemoteStat) -> None:
        if obj.id is None or obj.state == ArchiveObjectState.CANCELLED:
            raise ArchiveEvidenceError("archive object has no writable durable checkpoint")
        if obj.state == ArchiveObjectState.STORED and obj.verification_method == "sha256" and obj.remote_etag == stat.etag:
            return
        if obj.state in {ArchiveObjectState.PENDING, ArchiveObjectState.FAILED}:
            await self._repository.update_archive_object_state(
                obj.id, ArchiveObjectState.UPLOADING, event_type="archive_object_reconciled",
                detail={"object_index": obj.object_index},
            )
        await self._repository.update_archive_object_state(
            obj.id, ArchiveObjectState.STORED, event_type="archive_object_stored",
            verification_method="sha256", remote_etag=stat.etag,
            detail={"object_index": obj.object_index, "reused_remote": True, "verification_method": "sha256"},
        )

    async def _verify_existing_object(self, obj: ArchiveObject, remote_path: str) -> None:
        try:
            digest = await self._transport.remote_sha256(remote_path, expected_size=obj.size_bytes)
        except Exception as exc:
            raise ArchiveEvidenceError(
                f"archive remote content could not be read at index {obj.object_index}"
            ) from exc
        if not digest or digest != obj.sha256:
            raise ArchiveEvidenceError(
                f"archive remote SHA-256 could not confirm content at index {obj.object_index}"
            )

    async def _verify_exact_metadata(
        self,
        remote_path: str,
        payload: bytes,
        capabilities: ArchiveCapabilities,
        *,
        require_content: bool = False,
    ) -> None:
        stat = await self._stat_archive(remote_path)
        if not stat.exists or stat.is_collection or stat.size_bytes != len(payload):
            raise ArchiveEvidenceError("archive metadata size verification failed")
        if capabilities.supports_get or require_content:
            try:
                remote = await self._transport.get_bytes(
                    remote_path,
                    max_bytes=max(4096, len(payload) * 2),
                )
            except Exception as exc:
                raise ArchiveEvidenceError("archive metadata content could not be read") from exc
            if remote != payload:
                raise ArchiveEvidenceError("archive metadata content verification failed")
