"""Pure multi-platform direct-media detection and share-page parsing.

Supports direct-to-user watermark-free analysis & download across:
Douyin, Xiaohongshu, Bilibili, X/Twitter, TikTok, Instagram, YouTube, Kuaishou.

Standard library only — zero network I/O so detection and parsing stay fast,
deterministic, and unit-testable offline.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any
from urllib.parse import urlsplit

from tgvio.domain.douyin import DouyinAnalysis

PLATFORM_LABELS: dict[str, str] = {
    "douyin": "🎵 抖音",
    "xiaohongshu": "📕 小红书",
    "bilibili": "📺 B站",
    "x": "𝕏 X / Twitter",
    "tiktok": "🎬 TikTok",
    "instagram": "📸 Instagram",
    "youtube": "▶️ YouTube",
    "kuaishou": "⚡ 快手",
}

_URL_RE = re.compile(r"https?://[^\s<>\"'，。！？、）】\]]+", re.IGNORECASE)
_UNSAFE_FILE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')
_XHS_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", re.DOTALL)

_HOST_PLATFORMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("douyin", ("v.douyin.com", "douyin.com", "iesdouyin.com")),
    ("xiaohongshu", ("xhslink.com", "xiaohongshu.com")),
    ("bilibili", ("b23.tv", "bilibili.com")),
    ("x", ("x.com", "twitter.com", "vxtwitter.com", "fxtwitter.com")),
    ("tiktok", ("tiktok.com", "vm.tiktok.com", "vt.tiktok.com")),
    ("instagram", ("instagram.com", "instagr.am")),
    ("youtube", ("youtube.com", "youtu.be")),
    ("kuaishou", ("kuaishou.com", "v.kuaishou.com")),
)


@dataclass(frozen=True, slots=True)
class DirectMediaAnalysis:
    """Unified analysis result for direct-to-user watermark-free downloads."""

    platform: str
    media_id: str
    source_url: str
    kind: str  # "video" | "images"
    title: str
    author: str = ""
    duration_seconds: float | None = None
    width: int | None = None
    height: int | None = None
    size_bytes: int | None = None
    video_url: str = ""
    cover_url: str = ""
    image_urls: tuple[str, ...] = ()
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    download_mode: str = "ytdlp"  # "douyin" | "direct_http" | "ytdlp"

    @property
    def platform_label(self) -> str:
        return PLATFORM_LABELS.get(self.platform, "🎬 视频直下")

    @property
    def aweme_id(self) -> str:
        """Backward-compatible alias used by Douyin callers/tests."""
        return self.media_id

    def safe_filename(self) -> str:
        raw = (self.title or f"{self.platform}_{self.media_id}").splitlines()[0].strip()
        cleaned = _UNSAFE_FILE_RE.sub("_", raw)
        cleaned = re.sub(r"\s+", "_", cleaned).strip("._ ")
        if not cleaned or cleaned in {".", ".."}:
            cleaned = f"{self.platform}_{self.media_id}"
        return f"{cleaned[:64]}.mp4"

    @classmethod
    def from_douyin(cls, analysis: DouyinAnalysis) -> DirectMediaAnalysis:
        return cls(
            platform="douyin",
            media_id=analysis.aweme_id,
            source_url=analysis.source_url,
            kind=analysis.kind,
            title=analysis.title,
            author=analysis.author,
            duration_seconds=analysis.duration_seconds,
            width=analysis.width,
            height=analysis.height,
            size_bytes=analysis.size_bytes,
            video_url=analysis.video_url,
            cover_url=analysis.cover_url,
            image_urls=analysis.image_urls,
            likes=analysis.likes,
            comments=analysis.comments,
            shares=analysis.shares,
            download_mode="douyin",
        )

    def to_douyin(self) -> DouyinAnalysis:
        return DouyinAnalysis(
            aweme_id=self.media_id,
            source_url=self.source_url,
            kind=self.kind,
            title=self.title,
            author=self.author,
            duration_seconds=self.duration_seconds,
            width=self.width,
            height=self.height,
            size_bytes=self.size_bytes,
            video_url=self.video_url,
            cover_url=self.cover_url,
            image_urls=self.image_urls,
            likes=self.likes,
            comments=self.comments,
            shares=self.shares,
        )


def classify_media_host(hostname: str | None) -> str | None:
    """Return platform key if ``hostname`` belongs to a supported media platform."""

    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    for platform, suffixes in _HOST_PLATFORMS:
        for suffix in suffixes:
            if host == suffix or host.endswith("." + suffix):
                return platform
    return None


def detect_direct_media_url(text: str | None) -> tuple[str, str] | None:
    """Extract the first supported media platform ``(platform, url)`` from share text."""

    raw = (text or "").strip()
    if not raw:
        return None
    for match in _URL_RE.finditer(raw):
        candidate = match.group(0).rstrip(".,;:!?)]}>\"'")
        try:
            parsed = urlsplit(candidate)
        except ValueError:
            continue
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            continue
        platform = classify_media_host(parsed.hostname)
        if platform is not None:
            return (platform, candidate)
    return None


def is_direct_media_text(text: str | None) -> bool:
    return detect_direct_media_url(text) is not None


def _opt_int(value: Any) -> int | None:
    try:
        if isinstance(value, str):
            clean = value.strip().replace(",", "")
            if clean.endswith(("万", "w", "W")):
                return int(float(clean[:-1]) * 10_000)
            num = int(float(clean))
        else:
            num = int(value)
        return num if num >= 0 else None
    except (TypeError, ValueError):
        return None


def _https_url(url: Any) -> str:
    raw = str(url or "").strip()
    if raw.startswith("//"):
        return "https:" + raw
    if raw.startswith("http://"):
        return "https://" + raw[len("http://") :]
    return raw if raw.startswith("https://") else ""


def parse_xhs_initial_state(
    html: str,
    *,
    source_url: str = "",
) -> DirectMediaAnalysis | None:
    """Parse Xiaohongshu ``window.__INITIAL_STATE__`` for watermark-free video/images."""

    match = _XHS_STATE_RE.search(html or "")
    if not match:
        return None
    raw_json = match.group(1).strip().rstrip(";")
    # Xiaohongshu SSR embeds bare JS `undefined` values inside the JSON literal.
    cleaned = re.sub(r":\s*undefined\b", ":null", raw_json)
    try:
        payload = json.loads(cleaned)
    except (ValueError, TypeError):
        return None

    note = _extract_xhs_note(payload)
    if not isinstance(note, dict):
        return None
    note_id = str(note.get("noteId") or note.get("id") or "").strip() or "xhs"
    title = str(note.get("title") or "").strip()
    desc = str(note.get("desc") or "").strip()
    full_title = f"{title} {desc}".strip() if title and desc and title not in desc else (title or desc)
    user = note.get("user") if isinstance(note.get("user"), dict) else {}
    author = str(user.get("nickname") or "").strip()
    interact = note.get("interactInfo") if isinstance(note.get("interactInfo"), dict) else {}
    likes = _opt_int(interact.get("likedCount"))
    comments = _opt_int(interact.get("commentCount"))
    shares = _opt_int(interact.get("shareCount"))

    # Video stream (watermark-free CDN masterUrl)
    video_url = ""
    duration_seconds: float | None = None
    width: int | None = None
    height: int | None = None
    video_obj = note.get("video") if isinstance(note.get("video"), dict) else {}
    media_obj = video_obj.get("media") if isinstance(video_obj.get("media"), dict) else {}
    stream_obj = media_obj.get("stream") if isinstance(media_obj.get("stream"), dict) else {}
    for codec in ("h264", "av1", "h265"):
        entries = stream_obj.get(codec)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            cand = _https_url(entry.get("masterUrl"))
            if not cand:
                backups = entry.get("backupUrls")
                if isinstance(backups, list) and backups:
                    cand = _https_url(backups[0])
            if cand:
                video_url = cand
                width = _opt_int(entry.get("width")) or None
                height = _opt_int(entry.get("height")) or None
                dur = entry.get("duration")
                if dur is not None:
                    try:
                        val = float(dur)
                        duration_seconds = val / 1000.0 if val > 600 else val
                    except (TypeError, ValueError):
                        pass
                break
        if video_url:
            break
    if not video_url:
        consumer = video_obj.get("consumer") if isinstance(video_obj.get("consumer"), dict) else {}
        origin_key = str(consumer.get("originVideoKey") or "").strip()
        if origin_key:
            video_url = f"https://sns-video-bd.xhscdn.com/{origin_key.lstrip('/')}"

    # Multi-image notes
    image_urls: list[str] = []
    raw_images = note.get("imageList")
    if isinstance(raw_images, list):
        for img in raw_images:
            if not isinstance(img, dict):
                continue
            cand = _https_url(img.get("urlDefault") or img.get("urlPre") or img.get("url"))
            if not cand and isinstance(img.get("infoList"), list):
                for info in img["infoList"]:
                    if isinstance(info, dict):
                        cand = _https_url(info.get("url"))
                        if cand:
                            break
            if cand and cand not in image_urls:
                image_urls.append(cand)

    if video_url:
        return DirectMediaAnalysis(
            platform="xiaohongshu",
            media_id=note_id,
            source_url=source_url or f"https://www.xiaohongshu.com/explore/{note_id}",
            kind="video",
            title=full_title,
            author=author,
            duration_seconds=duration_seconds,
            width=width,
            height=height,
            video_url=video_url,
            cover_url=image_urls[0] if image_urls else "",
            likes=likes,
            comments=comments,
            shares=shares,
            download_mode="direct_http",
        )
    if image_urls:
        return DirectMediaAnalysis(
            platform="xiaohongshu",
            media_id=note_id,
            source_url=source_url or f"https://www.xiaohongshu.com/explore/{note_id}",
            kind="images",
            title=full_title,
            author=author,
            cover_url=image_urls[0],
            image_urls=tuple(image_urls),
            likes=likes,
            comments=comments,
            shares=shares,
            download_mode="direct_http",
        )
    return None


def _extract_xhs_note(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    note_section = payload.get("note")
    if isinstance(note_section, dict):
        detail_map = note_section.get("noteDetailMap")
        if isinstance(detail_map, dict):
            for entry in detail_map.values():
                if isinstance(entry, dict) and isinstance(entry.get("note"), dict):
                    return entry["note"]
        if isinstance(note_section.get("note"), dict):
            return note_section["note"]
    note_data = payload.get("noteData")
    if isinstance(note_data, dict):
        data = note_data.get("data")
        if isinstance(data, dict) and isinstance(data.get("noteData"), dict):
            return data["noteData"]
    return None
