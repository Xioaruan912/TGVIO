"""Watermark-free Douyin video/image analyzer and downloader.

Primary path: resolves ``v.douyin.com`` short links and parses mobile
``iesdouyin.com/share/video/<id>/`` ``window._ROUTER_DATA``, rewriting
``playwm`` → ``play`` and verifying the final CDN stream with mobile Safari
headers. Falls back to ``yt-dlp`` metadata extraction when needed.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
from pathlib import Path
import re
from typing import Any

import aiohttp

from tgvio.application.ports import TransferProgressCallback
from tgvio.domain.douyin import (
    DouyinAnalysis,
    extract_aweme_id,
    extract_douyin_url,
    parse_router_data,
    strip_watermark_url,
)
from tgvio.domain.job import MediaItem

_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
_SHARE_HEADERS = {
    "User-Agent": _MOBILE_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
_MEDIA_HEADERS = {
    "User-Agent": _MOBILE_UA,
    "Referer": "https://www.iesdouyin.com/",
}
_CONTENT_RANGE_RE = re.compile(r"/(\d+)$")
_CHUNK_BYTES = 256 * 1024
_DEFAULT_MAX_BYTES = 1900 * 1024 * 1024


class DouyinResolveError(RuntimeError):
    """User-facing error when a Douyin link cannot be analyzed or fetched."""


class DouyinResolver:
    """Analyze Douyin links into watermark-free streams and download them safely."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 25.0,
        download_timeout_seconds: float = 600.0,
        cookies_file: str | None = None,
    ) -> None:
        self._timeout = float(timeout_seconds)
        self._download_timeout = float(download_timeout_seconds)
        self._cookies_file = (cookies_file or "").strip() or None
        self._log = logging.getLogger("tgvio.douyin")

    async def analyze(self, text_or_url: str) -> DouyinAnalysis:
        url = extract_douyin_url(text_or_url)
        if not url:
            raise DouyinResolveError("未识别到有效的抖音链接")

        timeout = aiohttp.ClientTimeout(total=self._timeout)
        async with aiohttp.ClientSession(timeout=timeout, headers=_SHARE_HEADERS) as session:
            canonical_url, aweme_id = await self._resolve_aweme_id(session, url)
            analysis = await self._fetch_router_analysis(session, aweme_id, canonical_url)
            if analysis is None:
                analysis = await self._fallback_ytdlp(canonical_url, aweme_id)
            if analysis is None:
                raise DouyinResolveError("无法解析该抖音作品（可能已设为私密、删除或需要登录）")
            if analysis.kind == "video" and analysis.video_url:
                final_url, probed_size = await self._probe_video_stream(session, analysis.video_url)
                analysis = replace(
                    analysis,
                    video_url=final_url or analysis.video_url,
                    size_bytes=probed_size or analysis.size_bytes,
                )
            return analysis

    async def _resolve_aweme_id(
        self,
        session: aiohttp.ClientSession,
        url: str,
    ) -> tuple[str, str]:
        direct = extract_aweme_id(url)
        if direct:
            return (url, direct)
        try:
            async with session.get(url, allow_redirects=True) as resp:
                final_url = str(resp.url)
        except Exception as exc:  # noqa: BLE001
            raise DouyinResolveError(f"解析抖音短链失败：{type(exc).__name__}") from exc
        aweme_id = extract_aweme_id(final_url)
        if not aweme_id:
            raise DouyinResolveError("未能从该抖音链接提取作品 ID（仅支持单条视频或图文链接）")
        return (final_url, aweme_id)

    async def _fetch_router_analysis(
        self,
        session: aiohttp.ClientSession,
        aweme_id: str,
        source_url: str,
    ) -> DouyinAnalysis | None:
        share_urls = (
            f"https://www.iesdouyin.com/share/video/{aweme_id}/",
            f"https://www.iesdouyin.com/share/note/{aweme_id}/",
        )
        for share_url in share_urls:
            try:
                async with session.get(share_url, allow_redirects=True) as resp:
                    if resp.status != 200:
                        continue
                    html = await resp.text(errors="ignore")
            except Exception as exc:  # noqa: BLE001
                self._log.warning("douyin.share_fetch_failed id=%s type=%s", aweme_id, type(exc).__name__)
                continue
            parsed = parse_router_data(html, fallback_id=aweme_id, source_url=source_url)
            if parsed is not None:
                return parsed
        return None

    async def _probe_video_stream(
        self,
        session: aiohttp.ClientSession,
        video_url: str,
    ) -> tuple[str, int | None]:
        """Resolve redirects on the watermark-free URL and inspect Content-Length."""

        headers = {**_MEDIA_HEADERS, "Range": "bytes=0-0"}
        try:
            async with session.get(video_url, headers=headers, allow_redirects=True) as resp:
                if resp.status not in {200, 206}:
                    return (video_url, None)
                final_url = str(resp.url)
                content_range = resp.headers.get("Content-Range", "")
                match = _CONTENT_RANGE_RE.search(content_range)
                if match:
                    return (final_url, int(match.group(1)))
                length = resp.headers.get("Content-Length")
                if length and length.isdigit() and int(length) > 1:
                    return (final_url, int(length))
                return (final_url, None)
        except Exception:  # noqa: BLE001
            return (video_url, None)

    async def _fallback_ytdlp(self, url: str, aweme_id: str) -> DouyinAnalysis | None:
        """Best-effort yt-dlp fallback when mobile share HTML omits _ROUTER_DATA."""

        def _extract() -> dict[str, Any] | None:
            try:
                from yt_dlp import YoutubeDL
            except Exception:
                return None
            opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "noplaylist": True,
                "http_headers": _MEDIA_HEADERS,
            }
            if self._cookies_file and Path(self._cookies_file).is_file():
                opts["cookiefile"] = self._cookies_file
            try:
                with YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                return info if isinstance(info, dict) else None
            except Exception:
                return None

        info = await asyncio.to_thread(_extract)
        if not info:
            return None
        direct_url = strip_watermark_url(str(info.get("url") or ""))
        if not direct_url:
            for fmt in reversed(info.get("formats") or ()):
                cand = str((fmt or {}).get("url") or "")
                if cand.startswith(("http://", "https://")) and (fmt or {}).get("vcodec") != "none":
                    direct_url = strip_watermark_url(cand)
                    break
        if not direct_url:
            return None
        return DouyinAnalysis(
            aweme_id=str(info.get("id") or aweme_id),
            source_url=url,
            kind="video",
            title=str(info.get("title") or info.get("description") or "").strip(),
            author=str(info.get("uploader") or info.get("creator") or "").strip(),
            duration_seconds=float(info["duration"]) if info.get("duration") else None,
            width=int(info["width"]) if info.get("width") else None,
            height=int(info["height"]) if info.get("height") else None,
            size_bytes=int(info["filesize"]) if info.get("filesize") else None,
            video_url=direct_url,
            cover_url=str(info.get("thumbnail") or ""),
        )

    async def download_video(
        self,
        analysis: DouyinAnalysis,
        target_dir: Path,
        *,
        max_bytes: int = _DEFAULT_MAX_BYTES,
        progress_callback: TransferProgressCallback | None = None,
    ) -> Path:
        if not analysis.video_url:
            raise DouyinResolveError("该作品不包含可下载的无水印视频流")
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / analysis.safe_filename()
        await self._stream_to_file(
            analysis.video_url,
            dest,
            max_bytes=max_bytes,
            progress_callback=progress_callback,
        )
        return dest

    async def download_images(
        self,
        analysis: DouyinAnalysis,
        target_dir: Path,
        *,
        max_images: int = 20,
    ) -> list[Path]:
        if not analysis.image_urls:
            raise DouyinResolveError("该作品不包含可下载的图片")
        target_dir.mkdir(parents=True, exist_ok=True)
        saved: list[Path] = []
        for idx, img_url in enumerate(analysis.image_urls[:max_images], start=1):
            dest = target_dir / f"douyin_{analysis.aweme_id}_{idx:02d}.jpg"
            await self._stream_to_file(img_url, dest, max_bytes=30 * 1024 * 1024)
            saved.append(dest)
        return saved

    async def _stream_to_file(
        self,
        url: str,
        dest: Path,
        *,
        max_bytes: int,
        progress_callback: TransferProgressCallback | None = None,
    ) -> None:
        timeout = aiohttp.ClientTimeout(total=self._download_timeout, sock_read=60.0)
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                async with aiohttp.ClientSession(timeout=timeout, headers=_MEDIA_HEADERS) as session:
                    async with session.get(url, allow_redirects=True) as resp:
                        if resp.status not in {200, 206}:
                            raise DouyinResolveError(f"下载无水印媒体失败（HTTP {resp.status}）")
                        total_hdr = resp.headers.get("Content-Length")
                        total = int(total_hdr) if total_hdr and total_hdr.isdigit() else None
                        if total is not None and total > max_bytes:
                            raise DouyinResolveError("视频体积超出上限，已取消下载")
                        written = 0
                        with dest.open("wb") as handle:
                            async for chunk in resp.content.iter_chunked(_CHUNK_BYTES):
                                if not chunk:
                                    continue
                                written += len(chunk)
                                if written > max_bytes:
                                    raise DouyinResolveError("视频体积超出上限，已取消下载")
                                handle.write(chunk)
                                if progress_callback is not None:
                                    progress_callback(written, total)
                        if written <= 0:
                            raise DouyinResolveError("下载结果为空文件")
                        return
            except DouyinResolveError:
                dest.unlink(missing_ok=True)
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                dest.unlink(missing_ok=True)
                if attempt < 3:
                    await asyncio.sleep(1.5 * attempt)
        raise DouyinResolveError(f"下载抖音无水印媒体失败：{type(last_error).__name__ if last_error else 'unknown'}")


class DouyinMediaDownloader:
    """``MediaDownloader`` route for durable TGVIO Jobs submitted from Douyin analysis."""

    def __init__(self, resolver: DouyinResolver) -> None:
        self._resolver = resolver

    async def download(
        self,
        item: MediaItem,
        target_dir: Path,
        progress_callback: TransferProgressCallback | None = None,
    ) -> MediaItem:
        meta = dict(item.metadata)
        source_url = str(meta.get("douyin_source_url") or "")
        image_index = meta.get("douyin_image_index")
        if not source_url and item.source.startswith("douyin:"):
            parts = item.source.split(":")
            if len(parts) >= 2 and parts[1].isdigit():
                source_url = f"https://www.douyin.com/video/{parts[1]}"
        # Always re-analyze fresh if needed so short-lived Douyin CDN tokens never expire on retries!
        analysis = await self._resolver.analyze(source_url)
        target_dir.mkdir(parents=True, exist_ok=True)
        if image_index is not None and analysis.image_urls:
            idx = int(image_index)
            if not 0 <= idx < len(analysis.image_urls):
                raise DouyinResolveError("抖音图集图片索引越界")
            dest = target_dir / f"douyin_{analysis.aweme_id}_{idx + 1:02d}.jpg"
            await self._resolver._stream_to_file(
                analysis.image_urls[idx], dest, max_bytes=30 * 1024 * 1024, progress_callback=progress_callback
            )
            path = dest
        else:
            path = await self._resolver.download_video(
                analysis, target_dir, progress_callback=progress_callback
            )
        meta.update(
            {
                "download_complete": True,
                "download_reused_local": False,
                "douyin_aweme_id": analysis.aweme_id,
                "douyin_author": analysis.author,
            }
        )
        return replace(
            item,
            local_path=str(path),
            name=path.name,
            size_bytes=path.stat().st_size,
            width=analysis.width or item.width,
            height=analysis.height or item.height,
            duration_seconds=analysis.duration_seconds or item.duration_seconds,
            metadata=meta,
        )
