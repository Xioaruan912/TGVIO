"""Concurrent adult magnet resource search across Sukebei RSS and Knaben API."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
import re
from urllib.parse import quote, unquote_plus
import xml.etree.ElementTree as ET

import aiohttp

from tgvio.domain.ppee_links import ParsedMagnet, parse_adult_code, parse_magnets

_DTD_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_INFO_HASH_HEX_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
_ZH_TO_JP_MAP = str.maketrans({
    "亚": "亜", "枫": "楓", "结": "結", "樱": "桜", "纱": "紗",
    "仓": "倉", "桥": "橋", "泽": "沢", "咲": "咲", "爱": "愛",
    "铃": "鈴", "菜": "菜", "遥": "遥", "丽": "麗", "奈": "奈",
    "绮": "綺", "罗": "羅", "优": "優", "绘": "絵", "华": "華",
    "梦": "夢", "叶": "葉", "蓝": "藍", "凪": "凪", "凉": "涼",
    "真": "真", "希": "希", "彩": "彩", "咲": "咲", "实": "実",
    "凛": "凛", "渚": "渚", "葵": "葵", "雏": "雛", "音": "音",
    "羽": "羽", "美": "美", "咲": "咲", "圣": "聖", "莉": "莉",
})
_ZH_PHRASE_REPLACEMENTS = (
    ("咏美", "えいみ"),
    ("三上悠亚", "三上悠亜"),
    ("枫可怜", "楓カレン"),
    ("明里䌷", "明里つむぎ"),
    ("明里紬", "明里つむぎ"),
    ("桥本有菜", "橋本ありな"),
    ("新有菜", "新ありな"),
    ("相泽南", "相沢みなみ"),
    ("桃乃木香奈", "桃乃木かな"),
    ("深田咏美", "深田えいみ"),
    ("河北彩花", "河北彩伽"),
)
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass(frozen=True, slots=True)
class AdultMagnetResult:
    """One ranked adult magnet candidate merged from external indexers."""

    magnet: ParsedMagnet
    source: str
    seeders: int


@dataclass(frozen=True, slots=True)
class AdultSearchReport:
    """Combined result set and per-source diagnostics for an adult query."""

    query: str
    code: str
    items: tuple[AdultMagnetResult, ...]
    source_counts: dict[str, int]
    errors: tuple[str, ...]


def _parse_int(value: object) -> int:
    try:
        return max(0, int(str(value or "").strip()))
    except (TypeError, ValueError):
        return 0


def _format_bytes(size_bytes: int) -> str:
    if size_bytes <= 0:
        return ""
    gib = size_bytes / (1024**3)
    if gib >= 1.0:
        return f"{gib:.2f} GB"
    mib = size_bytes / (1024**2)
    return f"{mib:.1f} MB"


def _build_magnet(info_hash: str, title: str) -> str:
    cleaned = (info_hash or "").strip().lower()
    if not _INFO_HASH_HEX_RE.fullmatch(cleaned):
        return ""
    dn = quote((title or "").strip()[:120], safe="")
    return f"magnet:?xt=urn:btih:{cleaned}&dn={dn}" if dn else f"magnet:?xt=urn:btih:{cleaned}"


def _extract_raw_rows_from_nyaa_rss(body: bytes, *, source: str = "Sukebei") -> list[dict[str, object]]:
    if not body or _DTD_RE.search(body.decode("utf-8", errors="ignore")):
        return []
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return []
    rows: list[dict[str, object]] = []
    for item in root.findall("./channel/item"):
        title = ""
        info_hash = ""
        size_text = ""
        seeders = 0
        for child in item:
            tag = child.tag.rsplit("}", 1)[-1].lower()
            text = (child.text or "").strip()
            if tag == "title":
                title = text
            elif tag == "infohash":
                info_hash = text
            elif tag == "size":
                size_text = text
            elif tag == "seeders":
                seeders = _parse_int(text)
        magnet_url = _build_magnet(info_hash, title)
        if not magnet_url:
            continue
        rows.append(
            {
                "title": title or unquote_plus(info_hash),
                "url": magnet_url,
                "size_text": size_text,
                "seeders": seeders,
                "source": source,
            }
        )
        if len(rows) >= 25:
            break
    return rows


def _extract_raw_rows_from_knaben(body: bytes, *, source: str = "Knaben") -> list[dict[str, object]]:
    if not body:
        return []
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return []
    hits = payload.get("hits") if isinstance(payload, dict) else None
    if not isinstance(hits, list):
        return []
    rows: list[dict[str, object]] = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        title = str(hit.get("title") or "").strip()
        magnet_url = str(hit.get("magnetUrl") or "").strip()
        if not magnet_url.lower().startswith("magnet:?"):
            magnet_url = _build_magnet(str(hit.get("hash") or ""), title)
        if not magnet_url:
            continue
        size_bytes = _parse_int(hit.get("bytes"))
        seeders = max(_parse_int(hit.get("liveSeeders")), _parse_int(hit.get("seeders")))
        rows.append(
            {
                "title": title,
                "url": magnet_url,
                "size_text": _format_bytes(size_bytes),
                "seeders": seeders,
                "source": source,
            }
        )
        if len(rows) >= 25:
            break
    return rows


def merge_and_rank_adult_rows(raw_rows: list[dict[str, object]], *, limit: int = 20) -> list[AdultMagnetResult]:
    """Deduplicate raw indexer rows by info_hash and rank by ``parse_magnets`` + seeders."""

    if not raw_rows:
        return []
    lines: list[str] = []
    meta_by_hash: dict[str, tuple[str, int]] = {}
    for row in raw_rows:
        title = str(row.get("title") or "").strip()
        url = str(row.get("url") or "").strip()
        size_text = str(row.get("size_text") or "").strip()
        source = str(row.get("source") or "").strip()
        seeders = _parse_int(row.get("seeders"))
        parsed_one = parse_magnets(url)
        if not parsed_one:
            continue
        info_hash = parsed_one[0].info_hash
        prev = meta_by_hash.get(info_hash)
        if prev is None or seeders > prev[1]:
            meta_by_hash[info_hash] = (source, seeders)
        parts = [part for part in (title, size_text, url) if part]
        lines.append(" — ".join(parts))

    ranked_magnets = parse_magnets("\n".join(lines), adult_hint=True)
    # Refine ordering when scores tie by favoring healthier seeders first.
    ranked_magnets.sort(
        key=lambda item: (
            -item.score,
            -meta_by_hash.get(item.info_hash, ("", 0))[1],
            item.size_bytes if item.size_bytes is not None else 1 << 62,
        )
    )
    out: list[AdultMagnetResult] = []
    for mag in ranked_magnets[: max(1, int(limit))]:
        source, seeders = meta_by_hash.get(mag.info_hash, ("", 0))
        out.append(AdultMagnetResult(magnet=mag, source=source, seeders=seeders))
    return out


class AdultResourceSearcher:
    """Searches Sukebei RSS and Knaben API concurrently for JAV/FC2 magnets."""

    def __init__(self, *, timeout_seconds: float = 9.0) -> None:
        self._timeout = max(3.0, float(timeout_seconds))
        self._log = logging.getLogger("tgvio.adult_search")

    async def search(self, query: str, *, limit: int = 20) -> AdultSearchReport:
        clean_query = (query or "").strip()
        code, _tags = parse_adult_code(clean_query)
        search_term = code or clean_query
        if not search_term:
            return AdultSearchReport(query="", code="", items=(), source_counts={}, errors=())

        alt_term = ""
        if not code:
            for zh, jp in _ZH_PHRASE_REPLACEMENTS:
                if zh in search_term:
                    alt_term = search_term.replace(zh, jp)
                    break
            if not alt_term:
                translated = search_term.translate(_ZH_TO_JP_MAP)
                if translated != search_term:
                    alt_term = translated

        timeout = aiohttp.ClientTimeout(total=self._timeout)
        headers = {"User-Agent": _USER_AGENT}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            coros = [
                self._fetch_sukebei(session, search_term),
                self._fetch_knaben(session, search_term),
            ]
            labels = ["Sukebei", "Knaben"]
            if alt_term and alt_term != search_term:
                coros.append(self._fetch_sukebei(session, alt_term))
                labels.append("Sukebei-JP")
            results = await asyncio.gather(*coros, return_exceptions=True)

        raw_rows: list[dict[str, object]] = []
        counts: dict[str, int] = {}
        errors: list[str] = []
        for label, result in zip(labels, results):
            if isinstance(result, Exception):
                errors.append(f"{label}: {result}")
                self._log.warning("adult search %s failed: %s", label, result)
            elif isinstance(result, list):
                key = "Sukebei" if label.startswith("Sukebei") else label
                counts[key] = counts.get(key, 0) + len(result)
                raw_rows.extend(result)

        ranked = merge_and_rank_adult_rows(raw_rows, limit=limit)
        return AdultSearchReport(
            query=clean_query,
            code=code,
            items=tuple(ranked),
            source_counts=counts,
            errors=tuple(errors),
        )

    async def _fetch_sukebei(self, session: aiohttp.ClientSession, query: str) -> list[dict[str, object]]:
        url = f"https://sukebei.nyaa.si/?page=rss&q={quote(query)}"
        async with session.get(url) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            body = await resp.content.read(1 << 20)
        return _extract_raw_rows_from_nyaa_rss(body, source="Sukebei")

    async def _fetch_knaben(self, session: aiohttp.ClientSession, query: str) -> list[dict[str, object]]:
        payload = {
            "search_type": "100%",
            "query": query,
            "size": 20,
            "order_by": "seeders",
            "order_direction": "desc",
        }
        async with session.post("https://api.knaben.org/v1", json=payload) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            body = await resp.content.read(1 << 20)
        return _extract_raw_rows_from_knaben(body, source="Knaben")
