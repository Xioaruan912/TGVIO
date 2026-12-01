"""Pure Douyin (抖音) share-text extraction, aweme ID parsing, and watermark removal.

Standard library only — zero network I/O so parsing is fast, deterministic,
and completely unit-testable offline.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

_DOUYIN_URL_RE = re.compile(
    r"https?://(?:v\.douyin\.com|(?:www\.|m\.)?douyin\.com|(?:www\.)?iesdouyin\.com)/[^\s<>\"'，。！？、）】\]]+",
    re.IGNORECASE,
)
_AWEME_PATH_RE = re.compile(r"/(?:video|note|slides|share/video|share/note)/(\d{10,24})", re.IGNORECASE)
_ROUTER_DATA_RE = re.compile(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", re.DOTALL)
_UNSAFE_FILE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')


@dataclass(frozen=True, slots=True)
class DouyinAnalysis:
    """Structured result of analyzing one Douyin video or image-note post."""

    aweme_id: str
    source_url: str
    kind: str  # "video" | "images"
    title: str
    author: str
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

    def safe_filename(self) -> str:
        raw = (self.title or f"douyin_{self.aweme_id}").splitlines()[0].strip()
        cleaned = _UNSAFE_FILE_RE.sub("_", raw)
        cleaned = re.sub(r"\s+", "_", cleaned).strip("._ ")
        if not cleaned or cleaned in {".", ".."}:
            cleaned = f"douyin_{self.aweme_id}"
        return f"{cleaned[:64]}.mp4"


def extract_douyin_url(text: str | None) -> str | None:
    """Extract the first Douyin URL from bare URLs or full app share copy."""

    raw = (text or "").strip()
    if not raw:
        return None
    match = _DOUYIN_URL_RE.search(raw)
    if not match:
        return None
    return match.group(0).rstrip(".,;:!?)]}>\"'")


def is_douyin_text(text: str | None) -> bool:
    return extract_douyin_url(text) is not None


def extract_aweme_id(url: str | None) -> str | None:
    """Extract numeric ``aweme_id`` from canonical Douyin URLs or query params."""

    raw = (url or "").strip()
    if not raw:
        return None
    match = _AWEME_PATH_RE.search(raw)
    if match:
        return match.group(1)
    parts = urlsplit(raw)
    query = parse_qs(parts.query)
    for key in ("modal_id", "vid", "aweme_id", "item_ids"):
        candidate = (query.get(key) or [""])[0].strip()
        if candidate.isdigit() and 10 <= len(candidate) <= 24:
            return candidate
    return None


def strip_watermark_url(url: str | None) -> str:
    """Rewrite Douyin ``playwm`` playback endpoints into watermark-free ``play`` URLs."""

    raw = (url or "").strip()
    if not raw:
        return ""
    cleaned = raw.replace("/playwm/", "/play/").replace("playwm", "play")
    if cleaned.startswith("http://"):
        cleaned = "https://" + cleaned[len("http://") :]
    return cleaned


def _first_http_url(urls: Any) -> str:
    if not isinstance(urls, list):
        return ""
    for candidate in urls:
        text = str(candidate or "").strip()
        if text.startswith(("http://", "https://")):
            return text
    return ""


def _find_item_dict(loader_data: dict[str, Any]) -> dict[str, Any] | None:
    for value in loader_data.values():
        if not isinstance(value, dict):
            continue
        res = value.get("videoInfoRes")
        if isinstance(res, dict):
            items = res.get("item_list")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                return items[0]
    return None


def _opt_int(value: Any) -> int | None:
    try:
        num = int(value)
        return num if num >= 0 else None
    except (TypeError, ValueError):
        return None


def parse_router_data(
    html: str,
    *,
    fallback_id: str = "",
    source_url: str = "",
) -> DouyinAnalysis | None:
    """Parse ``window._ROUTER_DATA`` from mobile ``iesdouyin.com`` share HTML."""

    match = _ROUTER_DATA_RE.search(html or "")
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except (ValueError, TypeError):
        return None
    loader_data = payload.get("loaderData")
    if not isinstance(loader_data, dict):
        return None
    item = _find_item_dict(loader_data)
    if item is None:
        return None

    aweme_id = str(item.get("aweme_id") or fallback_id or "").strip()
    if not aweme_id:
        return None
    desc = str(item.get("desc") or "").strip()
    author_obj = item.get("author") if isinstance(item.get("author"), dict) else {}
    author = str(author_obj.get("nickname") or "").strip()
    stats = item.get("statistics") if isinstance(item.get("statistics"), dict) else {}
    likes = _opt_int(stats.get("digg_count"))
    comments = _opt_int(stats.get("comment_count"))
    shares = _opt_int(stats.get("share_count"))

    # Check multi-image note (图文) first
    raw_images = item.get("images")
    image_urls: list[str] = []
    if isinstance(raw_images, list) and raw_images:
        for img in raw_images:
            if not isinstance(img, dict):
                continue
            url_list = img.get("url_list") or img.get("download_url_list") or []
            chosen = ""
            if isinstance(url_list, list):
                for candidate in url_list:
                    text = str(candidate or "").strip()
                    if text.startswith(("http://", "https://")) and ".webp" not in text.lower():
                        chosen = text
                        break
                if not chosen:
                    chosen = _first_http_url(url_list)
            if chosen:
                image_urls.append(chosen)

    video = item.get("video") if isinstance(item.get("video"), dict) else {}
    play_addr = video.get("play_addr") if isinstance(video.get("play_addr"), dict) else {}
    raw_video_url = _first_http_url(play_addr.get("url_list"))
    video_url = strip_watermark_url(raw_video_url)
    cover = video.get("cover") if isinstance(video.get("cover"), dict) else {}
    cover_url = _first_http_url(cover.get("url_list")) or (image_urls[0] if image_urls else "")

    raw_duration = video.get("duration") or item.get("duration")
    duration_seconds: float | None = None
    try:
        if raw_duration is not None and float(raw_duration) > 0:
            val = float(raw_duration)
            duration_seconds = val / 1000.0 if val > 600 else val
    except (TypeError, ValueError):
        duration_seconds = None

    width = _opt_int(video.get("width")) or None
    height = _opt_int(video.get("height")) or None
    size_bytes = _opt_int(play_addr.get("data_size")) or None

    if image_urls and not video_url:
        kind = "images"
    elif image_urls and (item.get("aweme_type") in {2, 68} or not duration_seconds):
        kind = "images"
    elif video_url:
        kind = "video"
    else:
        return None

    return DouyinAnalysis(
        aweme_id=aweme_id,
        source_url=source_url or f"https://www.douyin.com/video/{aweme_id}",
        kind=kind,
        title=desc,
        author=author,
        duration_seconds=duration_seconds,
        width=width,
        height=height,
        size_bytes=size_bytes,
        video_url=video_url,
        cover_url=cover_url,
        image_urls=tuple(image_urls),
        likes=likes,
        comments=comments,
        shares=shares,
    )
