#!/usr/bin/env python3
"""Safely prune old TGVIO release directories and old TGVIO Docker images.

Safety guarantees:
1. Never deletes the active release, the immediate rollback target recorded in
   ``previous.json``, or the newest ``--keep`` releases (default 3).
2. Never touches Docker repositories outside TGVIO's own managed tags
   (``tgvio-release``, ``tgvio-test``, ``tgvio-rollback-pre``,
   ``tgvio-rollback-target``).
3. Keeps the running container's image ID and active rollback image tag intact
   so ``remote_release.sh rollback`` and ``rollback-check`` always stay valid.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

RELEASE_ID_RE = re.compile(
    r"^r2-[0-9]{2}(?:[a-z][0-9]*)?-[0-9a-f]{7}-([0-9]{8}T[0-9]{6}Z)$"
)
MANAGED_REPOS = frozenset(
    {
        "tgvio-release",
        "tgvio-test",
        "tgvio-rollback-pre",
        "tgvio-rollback-target",
    }
)


@dataclass(frozen=True, slots=True)
class DockerImageRow:
    repository: str
    tag: str
    image_id: str

    @property
    def ref(self) -> str:
        return f"{self.repository}:{self.tag}"


@dataclass(frozen=True, slots=True)
class PrunePlan:
    kept_releases: tuple[str, ...]
    remove_releases: tuple[str, ...]
    remove_image_refs: tuple[str, ...]


def _release_sort_key(release_id: str) -> tuple[str, str]:
    match = RELEASE_ID_RE.match(release_id)
    timestamp = match.group(1) if match else ""
    return (timestamp, release_id)


def _read_json(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _detect_protected_context(
    app_root: Path,
    release_root: Path,
) -> tuple[set[str], set[str]]:
    """Return ``(protected_release_ids, protected_image_refs)`` from live metadata."""

    protected_ids: set[str] = set()
    protected_refs: set[str] = set()
    release_id_file = app_root / ".release-id"
    if release_id_file.is_file():
        current_id = release_id_file.read_text(encoding="utf-8").strip()
        if current_id:
            protected_ids.add(current_id)
            protected_refs.add(f"tgvio-release:{current_id}")
            protected_refs.add(f"tgvio-rollback-pre:{current_id}")
            evidence = release_root / current_id / "evidence"
            previous = _read_json(evidence / "previous.json")
            prev_id = str(previous.get("release_id") or "").strip()
            if prev_id:
                protected_ids.add(prev_id)
                protected_refs.add(f"tgvio-release:{prev_id}")
            prev_source = str(previous.get("source_root") or "").strip()
            if prev_source:
                parent_name = Path(prev_source).parent.name
                if RELEASE_ID_RE.match(parent_name):
                    protected_ids.add(parent_name)
                    protected_refs.add(f"tgvio-release:{parent_name}")
            backup = _read_json(evidence / "backup.json")
            rollback_tag = str(backup.get("rollback_image_tag") or "").strip()
            if rollback_tag:
                protected_refs.add(rollback_tag)
    return protected_ids, protected_refs


def plan_prune(
    release_ids: list[str],
    images: list[DockerImageRow],
    *,
    keep: int = 3,
    protected_releases: set[str] | None = None,
    protected_image_refs: set[str] | None = None,
    running_image_id: str | None = None,
) -> PrunePlan:
    """Compute a deterministic, rollback-safe cleanup plan."""

    keep_count = max(1, int(keep))
    valid_releases = sorted(
        {rid for rid in release_ids if RELEASE_ID_RE.match(rid)},
        key=_release_sort_key,
        reverse=True,
    )
    kept_set: set[str] = set(valid_releases[:keep_count])
    if protected_releases:
        kept_set.update(protected_releases)

    remove_releases = tuple(rid for rid in valid_releases if rid not in kept_set)
    kept_releases = tuple(rid for rid in valid_releases if rid in kept_set)

    protected_refs = set(protected_image_refs or set())
    for rid in kept_set:
        protected_refs.add(f"tgvio-release:{rid}")
    live_id = (running_image_id or "").strip()

    remove_refs: list[str] = []
    for row in images:
        if row.repository not in MANAGED_REPOS:
            continue
        if not row.tag or row.tag == "<none>":
            continue
        if row.ref in protected_refs:
            continue
        if row.repository == "tgvio-test":
            remove_refs.append(row.ref)
            continue
        if row.repository == "tgvio-release":
            if row.tag in kept_set:
                continue
            if live_id and row.image_id == live_id:
                continue
            remove_refs.append(row.ref)
            continue
        if row.repository in {"tgvio-rollback-pre", "tgvio-rollback-target"}:
            # Keep rollback tag only when explicitly protected by live metadata
            remove_refs.append(row.ref)

    return PrunePlan(
        kept_releases=kept_releases,
        remove_releases=remove_releases,
        remove_image_refs=tuple(dict.fromkeys(remove_refs)),
    )


def _list_docker_images() -> list[DockerImageRow]:
    proc = subprocess.run(
        [
            "docker",
            "images",
            "--no-trunc",
            "--format",
            "{{.Repository}}\t{{.Tag}}\t{{.ID}}",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    rows: list[DockerImageRow] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        rows.append(DockerImageRow(repository=parts[0].strip(), tag=parts[1].strip(), image_id=parts[2].strip()))
    return rows


def _running_container_image_id(service: str = "tgvio") -> str:
    proc = subprocess.run(
        ["docker", "inspect", "--format", "{{.Image}}", service],
        check=False,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def execute_prune(
    *,
    app_root: Path,
    release_root: Path,
    keep: int = 3,
    cache_until: str = "24h",
    apply: bool = False,
) -> dict[str, object]:
    protected_ids, protected_refs = _detect_protected_context(app_root, release_root)
    release_ids = (
        [entry.name for entry in release_root.iterdir() if entry.is_dir()]
        if release_root.is_dir()
        else []
    )
    images = _list_docker_images()
    running_image_id = _running_container_image_id("tgvio")
    plan = plan_prune(
        release_ids,
        images,
        keep=keep,
        protected_releases=protected_ids,
        protected_image_refs=protected_refs,
        running_image_id=running_image_id,
    )

    removed_dirs: list[str] = []
    removed_images: list[str] = []
    errors: list[str] = []
    if apply:
        for rid in plan.remove_releases:
            target = (release_root / rid).resolve()
            if target.parent != release_root.resolve():
                continue
            try:
                shutil.rmtree(target)
                removed_dirs.append(rid)
            except OSError as exc:
                errors.append(f"dir:{rid}:{type(exc).__name__}")
        for ref in plan.remove_image_refs:
            proc = subprocess.run(
                ["docker", "image", "rm", ref],
                check=False,
                capture_output=True,
                text=True,
            )
            if proc.returncode == 0:
                removed_images.append(ref)
            else:
                errors.append(f"img:{ref}")
        if cache_until:
            subprocess.run(
                ["docker", "builder", "prune", "-f", "--filter", f"until={cache_until}"],
                check=False,
                capture_output=True,
                text=True,
            )

    return {
        "apply": apply,
        "keep": keep,
        "kept_releases": list(plan.kept_releases),
        "planned_remove_releases": list(plan.remove_releases),
        "planned_remove_images": list(plan.remove_image_refs),
        "removed_releases": removed_dirs,
        "removed_images": removed_images,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-root", type=Path, default=Path("/root/TGVIO"))
    parser.add_argument("--release-root", type=Path, default=Path("/root/TGVIO-releases"))
    parser.add_argument("--keep", type=int, default=3, help="number of latest releases to retain")
    parser.add_argument("--cache-until", default="24h", help="prune Docker build cache older than duration")
    parser.add_argument("--apply", action="store_true", help="execute deletions (default is dry-run)")
    args = parser.parse_args(argv)
    report = execute_prune(
        app_root=args.app_root,
        release_root=args.release_root,
        keep=args.keep,
        cache_until=args.cache_until,
        apply=args.apply,
    )
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
