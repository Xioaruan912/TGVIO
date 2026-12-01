"""Multi-platform watermark-free video/image analyzer and downloader.

Supports Douyin (via specialized ``DouyinResolver``), Xiaohongshu (mobile share
HTML + yt-dlp), and Bilibili / X / TikTok / Instagram / YouTube / Kuaishou
(via SSRF-checked ``yt-dlp`` + FFmpeg MP4 remux).
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

import aiohttp

from tgvio.adapters.douyin_resolver import (
    DouyinResolveError,
    DouyinResolver,
    _DEFAULT_MAX_BYTES,
    _MOBILE_UA,
)
from tgvio.application.ports import TransferProgressCallback
from tgvio.domain.direct_media import (
    DirectMediaAnalysis,
    detect_direct_media_url,
    parse_xhs_initial_state,
)
from tgvio.infrastructure.url_security import validate_download_url

_XHS_HEADERS = {
    "User-Agent": _MOBILE_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://www.xiaohongshu.com/",
}
_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class DirectMediaResolveError(DouyinResolveError):
    """User-facing error when a direct-media link cannot be analyzed or fetched."""


class DirectMediaResolver:
    """Analyze & download watermark-free videos/images directly for chat return."""

    def __init__(
        self,
        douyin: DouyinResolver,
        *,
        timeout_seconds: float = 30.0,
        download_timeout_seconds: float = 600.0,
        private_network_policy: str = "block",
        cookies_file: str | None = None,
    ) -> None:
        self._douyin = douyin
        self._timeout = float(timeout_seconds)
        self._download_timeout = float(download_timeout_seconds)
        self._private_network_policy = private_network_policy
        self._cookies_file = (cookies_file or "").strip() or None
        self._log = logging.getLogger("tgvio.direct_media")

    async def analyze(self, text_or_url: str) -> DirectMediaAnalysis:
        detected = detect_direct_media_url(text_or_url)
        if detected is None:
            raise DirectMediaResolveError("未识别到支持的视频或图文链接（支持抖音/小红书/B站/X/TikTok/IG/YouTube/快手）")
        platform, url = detected
        if platform == "douyin":
            dy = await self._douyin.analyze(url)
            return DirectMediaAnalysis.from_douyin(dy)
        self._validate_url_safe(url)
        if platform == "xiaohongshu":
            xhs = await self._analyze_xhs(url)
            if xhs is not None:
                return xhs
        return await self._analyze_ytdlp(platform, url)

    async def download_video(
        self,
        analysis: DirectMediaAnalysis,
        target_dir: Path,
        *,
        max_bytes: int = _DEFAULT_MAX_BYTES,
        progress_callback: TransferProgressCallback | None = None,
    ) -> Path:
        if analysis.download_mode == "douyin":
            return await self._douyin.download_video(
                analysis.to_douyin(),
                target_dir,
                max_bytes=max_bytes,
                progress_callback=progress_callback,
            )
        if analysis.download_mode == "direct_http" and analysis.video_url:
            self._validate_url_safe(analysis.video_url)
            target_dir.mkdir(parents=True, exist_ok=True)
            dest = target_dir / analysis.safe_filename()
            await self._douyin._stream_to_file(
                analysis.video_url,
                dest,
                max_bytes=max_bytes,
                progress_callback=progress_callback,
            )
            return dest
        return await self._download_ytdlp(
            analysis,
            target_dir,
            max_bytes=max_bytes,
            progress_callback=progress_callback,
        )

    async def download_images(
        self,
        analysis: DirectMediaAnalysis,
        target_dir: Path,
        *,
        max_images: int = 20,
        progress_callback: TransferProgressCallback | None = None,
    ) -> list[Path]:
        if analysis.download_mode == "douyin":
            return await self._douyin.download_images(
                analysis.to_douyin(),
                target_dir,
                max_images=max_images,
                progress_callback=progress_callback,
            )
        if not analysis.image_urls:
            raise DirectMediaResolveError("该作品不包含可下载的图片")
        target_dir.mkdir(parents=True, exist_ok=True)
        urls = analysis.image_urls[:max_images]
        total = len(urls)
        saved: list[Path] = []
        if progress_callback is not None:
            progress_callback(0, total)
        for idx, img_url in enumerate(urls, start=1):
            self._validate_url_safe(img_url)
            dest = target_dir / f"{analysis.platform}_{analysis.media_id}_{idx:02d}.jpg"
            await self._douyin._stream_to_file(img_url, dest, max_bytes=30 * 1024 * 1024)
            saved.append(dest)
            if progress_callback is not None:
                progress_callback(idx, total)
        return saved

    def _validate_url_safe(self, url: str) -> None:
        try:
            validate_download_url(url, private_network_policy=self._private_network_policy)
        except ValueError as exc:
            raise DirectMediaResolveError("该链接不符合安全访问策略，已拒绝") from exc

    async def _analyze_xhs(self, url: str) -> DirectMediaAnalysis | None:
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=_XHS_HEADERS) as session:
                async with session.get(url, allow_redirects=True) as resp:
                    final_url = str(resp.url)
                    self._validate_url_safe(final_url)
                    if resp.status != 200:
                        return None
                    html = await resp.text(errors="ignore")
        except DirectMediaResolveError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._log.warning("direct_media.xhs_fetch_failed type=%s", type(exc).__name__)
            return None
        return parse_xhs_initial_state(html, source_url=final_url)

    async def _analyze_ytdlp(self, platform: str, url: str) -> DirectMediaAnalysis:
        def _extract() -> dict[str, Any]:
            from yt_dlp import YoutubeDL

            opts = self._ytdlp_base_opts(platform)
            opts["skip_download"] = True
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if not isinstance(info, dict):
                raise DirectMediaResolveError("未能解析该链接的视频信息")
            if info.get("_type") == "playlist" and info.get("entries"):
                first = next((e for e in info["entries"] if isinstance(e, dict)), None)
                if first is not None:
                    info = first
            return info

        try:
            info = await asyncio.to_thread(_extract)
        except DirectMediaResolveError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._log.warning("direct_media.ytdlp_analyze_failed platform=%s type=%s", platform, type(exc).__name__)
            raise DirectMediaResolveError("解析该链接失败（可能已删除、设为私密或需要登录态）") from exc

        media_id = str(info.get("id") or "video").strip()
        title = str(info.get("title") or info.get("description") or "").strip()
        author = str(info.get("uploader") or info.get("channel") or info.get("creator") or "").strip()
        duration = float(info["duration"]) if info.get("duration") else None
        width = int(info["width"]) if info.get("width") else None
        height = int(info["height"]) if info.get("height") else None
        size_raw = info.get("filesize") or info.get("filesize_approx")
        size_bytes = int(size_raw) if size_raw else None
        # Only expose a direct HTTP link when yt-dlp selected a single combined progressive stream
        direct_url = ""
        if (
            isinstance(info.get("url"), str)
            and info["url"].startswith(("http://", "https://"))
            and info.get("vcodec") not in {None, "none"}
            and info.get("acodec") not in {None, "none"}
            and not info.get("requested_formats")
        ):
            direct_url = info["url"]

        return DirectMediaAnalysis(
            platform=platform,
            media_id=media_id,
            source_url=str(info.get("webpage_url") or url),
            kind="video",
            title=title,
            author=author,
            duration_seconds=duration,
            width=width,
            height=height,
            size_bytes=size_bytes,
            video_url=direct_url,
            cover_url=str(info.get("thumbnail") or ""),
            likes=int(info["like_count"]) if info.get("like_count") is not None else None,
            comments=int(info["comment_count"]) if info.get("comment_count") is not None else None,
            shares=int(info["repost_count"]) if info.get("repost_count") is not None else None,
            download_mode="ytdlp",
        )

    async def _download_ytdlp(
        self,
        analysis: DirectMediaAnalysis,
        target_dir: Path,
        *,
        max_bytes: int,
        progress_callback: TransferProgressCallback | None,
    ) -> Path:
        self._validate_url_safe(analysis.source_url)
        target_dir.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()

        def _hook(data: dict[str, Any]) -> None:
            if progress_callback is None:
                return
            downloaded = int(data.get("downloaded_bytes") or 0)
            total_raw = data.get("total_bytes") or data.get("total_bytes_estimate")
            total = int(total_raw) if total_raw else None
            if total is not None and total > max_bytes:
                raise DirectMediaResolveError("视频体积超出上限，已取消下载")
            if downloaded > max_bytes:
                raise DirectMediaResolveError("视频体积超出上限，已取消下载")
            try:
                loop.call_soon_threadsafe(progress_callback, downloaded, total)
            except RuntimeError:
                pass

        def _run() -> Path:
            from yt_dlp import YoutubeDL

            opts = self._ytdlp_base_opts(analysis.platform)
            opts.update(
                {
                    "outtmpl": str(target_dir / "%(id).64s.%(ext)s"),
                    "merge_output_format": "mp4",
                    "max_filesize": max_bytes,
                    "progress_hooks": [_hook],
                    "postprocessor_args": {"merger": ["-movflags", "+faststart"]},
                }
            )
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(analysis.source_url, download=True)
                if not isinstance(info, dict):
                    raise DirectMediaResolveError("下载失败：未获得媒体文件")
                if info.get("_type") == "playlist" and info.get("entries"):
                    first = next((e for e in info["entries"] if isinstance(e, dict)), None)
                    if first is not None:
                        info = first
                path = self._resolve_downloaded_path(ydl, info, target_dir)
                if path is None or not path.is_file():
                    raise DirectMediaResolveError("下载完成但未找到输出视频文件")
                if path.stat().st_size > max_bytes:
                    raise DirectMediaResolveError("视频体积超出上限，已取消下载")
                return path

        try:
            return await asyncio.to_thread(_run)
        except DirectMediaResolveError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._log.warning(
                "direct_media.ytdlp_download_failed platform=%s type=%s",
                analysis.platform,
                type(exc).__name__,
            )
            raise DirectMediaResolveError("下载该视频失败，请稍后重试") from exc

    def _ytdlp_base_opts(self, platform: str) -> dict[str, Any]:
        # Prefer <=1080p MP4/H.264 streams so Telegram mobile players stream natively
        fmt = (
            "bestvideo[ext=mp4][vcodec^=avc1][height<=1080]+bestaudio[ext=m4a]/"
            "bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]/"
            "best[ext=mp4][height<=1080]/best[ext=mp4]/best"
        )
        opts: dict[str, Any] = {
            "format": fmt,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "retries": 3,
            "socket_timeout": 30,
            "http_headers": {"User-Agent": _DESKTOP_UA},
        }
        if platform == "bilibili":
            opts["http_headers"]["Referer"] = "https://www.bilibili.com/"
        elif platform == "xiaohongshu":
            opts["http_headers"]["Referer"] = "https://www.xiaohongshu.com/"
        if self._cookies_file and Path(self._cookies_file).is_file():
            opts["cookiefile"] = self._cookies_file
        return opts

    @staticmethod
    def _resolve_downloaded_path(ydl, info: dict[str, Any], root: Path) -> Path | None:
        candidates: list[str] = []
        for key in ("filepath", "_filename"):
            val = info.get(key)
            if val:
                candidates.append(str(val))
        for item in info.get("requested_downloads") or ():
            if isinstance(item, dict):
                for key in ("filepath", "filename"):
                    if item.get(key):
                        candidates.append(str(item[key]))
        try:
            prepared = ydl.prepare_filename(info)
            if prepared:
                candidates.append(str(prepared))
        except Exception:
            pass
        for cand in candidates:
            p = Path(cand)
            if p.is_file():
                return p
            stem, _ext = os.path.splitext(cand)
            for ext in (".mp4", ".mkv", ".webm", ".mov"):
                alt = Path(stem + ext)
                if alt.is_file():
                    return alt
        files = sorted(
            (p for p in root.iterdir() if p.is_file() and not p.name.endswith(".part")),
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        return files[0] if files else None
