"""Unified Telegram media classification optimized for restricted channels.

Restricted (no-forward) channels frequently distribute original videos as raw
documents (``.mkv``, ``.mp4``, ``.mov``, ``application/octet-stream`` with
``DocumentAttributeVideo``) while also posting promotional stickers and looping
GIFs. This module provides one consistent classifier and metadata extractor for
both the personal source reader and direct Bot intake.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from tgvio.domain.job import MediaKind

VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".mp4",
        ".mkv",
        ".mov",
        ".webm",
        ".m4v",
        ".avi",
        ".flv",
        ".ts",
        ".m2ts",
        ".wmv",
        ".3gp",
        ".mpg",
        ".mpeg",
        ".rmvb",
    }
)
_STICKER_MIMES: frozenset[str] = frozenset({"application/x-tgsticker"})


def _document_attributes(document) -> tuple[object, ...]:
    attrs = getattr(document, "attributes", None)
    if not attrs:
        return ()
    return tuple(attrs)


def _attr_name(attr: object) -> str:
    return type(attr).__name__


def extract_filename(message) -> str | None:
    """Return the best filename from ``file.name`` or ``DocumentAttributeFilename``."""

    file_info = getattr(message, "file", None)
    name = getattr(file_info, "name", None)
    if name:
        return str(name)
    document = getattr(message, "document", None)
    for attr in _document_attributes(document):
        if _attr_name(attr) == "DocumentAttributeFilename":
            candidate = getattr(attr, "file_name", None)
            if candidate:
                return str(candidate)
    return None


def _file_extension(message, filename: str | None) -> str:
    if filename:
        suffix = Path(filename).suffix.lower()
        if suffix:
            return suffix
    file_info = getattr(message, "file", None)
    ext = str(getattr(file_info, "ext", "") or "").strip().lower()
    if ext and not ext.startswith("."):
        ext = f".{ext}"
    return ext


def _mime_type(message) -> str:
    document = getattr(message, "document", None)
    mime = getattr(document, "mime_type", None)
    if not mime:
        mime = getattr(getattr(message, "file", None), "mime_type", None)
    return str(mime or "").strip().lower()


def is_sticker_or_gif(message) -> bool:
    """True when the message is a sticker or an animated GIF loop, not a real video."""

    if getattr(message, "sticker", None) is not None:
        return True
    if getattr(message, "gif", None) is not None:
        return True
    document = getattr(message, "document", None)
    if document is None:
        return False
    mime = _mime_type(message)
    if mime in _STICKER_MIMES:
        return True
    for attr in _document_attributes(document):
        name = _attr_name(attr)
        if name in {"DocumentAttributeSticker", "DocumentAttributeAnimated"}:
            return True
    return False


def is_video_message(message) -> bool:
    """True when a message carries a real video (native or document-disguised)."""

    if is_sticker_or_gif(message):
        return False
    if getattr(message, "video", None) is not None:
        return True
    if getattr(message, "video_note", None) is not None:
        return True
    document = getattr(message, "document", None)
    if document is None:
        return False
    for attr in _document_attributes(document):
        if _attr_name(attr) == "DocumentAttributeVideo":
            return True
    if _mime_type(message).startswith("video/"):
        return True
    filename = extract_filename(message)
    if _file_extension(message, filename) in VIDEO_EXTENSIONS:
        return True
    return False


def classify_message_media(message) -> MediaKind | None:
    """Classify one Telethon message into ``MediaKind`` (ignoring stickers/GIFs)."""

    if is_sticker_or_gif(message):
        return None
    if getattr(message, "photo", None) is not None:
        return MediaKind.PHOTO
    if is_video_message(message):
        return MediaKind.VIDEO
    if (
        getattr(message, "audio", None) is not None
        or getattr(message, "voice", None) is not None
        or _mime_type(message).startswith("audio/")
    ):
        return MediaKind.AUDIO
    if getattr(message, "document", None) is not None:
        return MediaKind.DOCUMENT
    return None


def extract_dimensions(message) -> tuple[int | None, int | None]:
    """Extract ``(width, height)`` from media objects or ``DocumentAttributeVideo``."""

    for attribute in ("video", "photo", "document"):
        media = getattr(message, attribute, None)
        width = getattr(media, "w", None) or getattr(media, "width", None)
        height = getattr(media, "h", None) or getattr(media, "height", None)
        if width and height:
            try:
                return int(width), int(height)
            except (TypeError, ValueError):
                continue
    document = getattr(message, "document", None)
    for attr in _document_attributes(document):
        if _attr_name(attr) in {"DocumentAttributeVideo", "DocumentAttributeImageSize"}:
            width = getattr(attr, "w", None)
            height = getattr(attr, "h", None)
            if width and height:
                try:
                    return int(width), int(height)
                except (TypeError, ValueError):
                    continue
    return None, None


def extract_duration(message) -> float | None:
    """Extract media duration in seconds from native fields or document attributes."""

    for attribute in ("video", "video_note", "audio", "voice"):
        media = getattr(message, attribute, None)
        duration = getattr(media, "duration", None)
        if duration:
            try:
                return float(duration)
            except (TypeError, ValueError):
                continue
    document = getattr(message, "document", None)
    for attr in _document_attributes(document):
        if _attr_name(attr) in {"DocumentAttributeVideo", "DocumentAttributeAudio"}:
            duration = getattr(attr, "duration", None)
            if duration:
                try:
                    return float(duration)
                except (TypeError, ValueError):
                    continue
    return None


def has_video_extension(names: Iterable[str | None]) -> bool:
    for name in names:
        if name and Path(str(name)).suffix.lower() in VIDEO_EXTENSIONS:
            return True
    return False
