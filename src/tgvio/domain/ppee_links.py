"""Pure parsers for PPEEopenlist (115List) cloud links: 115 shares & magnets.

Mirrors the proven parsing & classification rules of 115List:
- ``server/handles/tgvio_share115.go`` (115 share codes & access passwords)
- ``tgvio-web/src/lib/magnets.ts`` (magnet extraction, tags, size, ranking)
- ``internal/tgvio/adult.go`` (JAV/FC2 code & adult tag recognition)

Standard library only — zero network I/O, deterministic, and offline testable.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import parse_qs, unquote_plus, urlsplit

_INVISIBLE_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u2060]+")

_SHARE_URL_RE = re.compile(
    r"(?<![a-z0-9.-])((?:https?://)?(?:(?:www|m|v)\.)?(?:115(?:cdn|an|vod)?\.com|anxia\.com)/s/([a-z0-9]+)([^\s<>\"'，。！？、）】\]]*)?)",
    re.IGNORECASE,
)
_SHARE_QUERY_PASS_RE = re.compile(
    r"(?<![a-z0-9_])(?:password|pwd|pass|receive_code|code)=([a-z0-9]{4})(?![a-z0-9])",
    re.IGNORECASE,
)
_SHARE_LABEL_PASS_RE = re.compile(
    r"(?:提取码|访问码|取码|密码|口令)[\s:：=为是`\"'*「『【\[(\u3000]*([a-z0-9]{4})(?![a-z0-9])",
    re.IGNORECASE,
)
_SHARE_TAIL_RE = re.compile(r"(?:^[#?]|#)([a-zA-Z0-9]{4})(?:[&#?]|$)")

_MAGNET_RE = re.compile(
    r"magnet:\?[^\s\"'<>]*xt=urn:btih:([a-z0-9]{32,40})[^\s\"'<>]*",
    re.IGNORECASE,
)
_SIZE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:([TGM])i?B?|(K)i?B)(?![a-z])",
    re.IGNORECASE,
)

# Video quality & Chinese edition tags (matching 115List magnets.ts)
_SUBS_RE = re.compile(
    r"中字|中文字幕|简中|繁中|简繁|繁简|简体|繁體|繁体|中英|中日|中韩|内封|内嵌|外挂字幕|官中|\bchs\b|\bcht\b|\bzh[-_.]?(?:cn|tw|hans|hant)\b|\bgb\b|\bbig5\b",
    re.IGNORECASE,
)
_BILINGUAL_RE = re.compile(r"双语|雙語|中英|中日|中韩|双字", re.IGNORECASE)
_MANDARIN_RE = re.compile(r"国语|國語|普通话|国配|國配|\bmandarin\b", re.IGNORECASE)
_CANTONESE_RE = re.compile(r"粤语|粵語|国粤|國粵|\bcantonese\b", re.IGNORECASE)
_COLLECTION_RE = re.compile(
    r"合集|\bE[Pp]?\d{1,3}\s*[-~]\s*E?[Pp]?\d{1,3}\b|全\s*[\d一二三四五六七八九十两]+\s*[集话話季期]|[\d一二三四五六七八九十两]+\s*季全|全集|\bcomplete\b|\bS\d{1,2}\s*[-~至到]\s*S?\d{1,2}\b",
    re.IGNORECASE,
)
_SINGLE_EP_RE = re.compile(r"\bS\d{1,2}\s*E\d{1,4}\b(?!\s*[-~]\s*E?\d)|第\s*\d+\s*[集话話](?!\s*[-~])", re.IGNORECASE)

# Adult JAV / FC2 / uncensored recognition (matching 115List internal/tgvio/adult.go)
_FC2_CODE_RE = re.compile(r"\bFC2[-_\s]*(?:PPV[-_\s]*)?(\d{5,8})\b", re.IGNORECASE)
_CODE_NOISE_RE = re.compile(
    r"(?:https?://)?(?:[\w-]+\.)+(?:com|net|org|cc|me|tv|xyz|top|vip|la|io|pw|info)@?",
    re.IGNORECASE,
)
_STD_ADULT_CODE_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:\d{1,2})?(\d{3}[a-z]{2,5}|[a-z]{2,6})-(\d{3,5})(?:uc|ch|[cu])?(?:[^a-z0-9]|$)",
    re.IGNORECASE,
)
_NON_ADULT_PREFIXES = frozenset(
    {
        "h264", "h265", "x264", "x265", "hevc", "avc", "aac", "dts", "ac3",
        "web", "hd", "fhd", "uhd", "hdr", "sdr", "dv", "iso", "mp4", "mkv",
        "avi", "wmv", "bd", "dvd", "cd", "ep", "sp", "ova", "oad", "vol",
        "part", "disc", "season", "year", "utf", "sha", "md5", "tcp", "udp",
        "http", "https", "av1", "vp9", "mpeg", "flac", "opus", "pcm", "ddp",
        "atmos", "truehd", "remux", "bluray", "bdrip", "webrip", "webdl",
        "hdtv", "nf", "amzn", "dsnp", "hmax", "atvp", "baha", "bglobal",
    }
)
_ADULT_TAG_UNCENS_RE = re.compile(r"(?:无码|無碼|uncensored|[-_.\s\[]u(?:[-_.\s\]]|$))", re.IGNORECASE)
_ADULT_TAG_CRACK_RE = re.compile(r"(?:破解|流出|leak|[-_.\s\[]uc(?:[-_.\s\]]|$))", re.IGNORECASE)
_ADULT_TAG_VR_RE = re.compile(r"(?:\bvr\b|\b8k\b)", re.IGNORECASE)
_ADULT_SUB_SUFFIX_RE = re.compile(r"(?:[-_.\s\[]c(?:h)?(?:[-_.\s\]]|$))", re.IGNORECASE)
_ADULT_KEYWORDS_RE = re.compile(
    r"(?:无码|無碼|破解版|无码破解|步兵|骑兵|中出|素人|人妻|痴女|巨乳|一本道|加勒比|麻豆|糖心|果冻传媒|91制片|"
    r"uncensored|jav\b|fc2|heyzo|caribbeancom|1pondo|tokyo[-_\s]?hot|pondo|pacopacomama|10musume|onlyfans|pornhub|xvideos|sukebei)",
    re.IGNORECASE,
)
_UNSAFE_FOLDER_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')


@dataclass(frozen=True, slots=True)
class Share115Link:
    """One parsed 115 share link with optional access password."""

    code: str
    password: str
    url: str
    raw_hint: str = ""
    password_from_tail: bool = False

    @property
    def canonical_url(self) -> str:
        base = f"https://115cdn.com/s/{self.code}"
        return f"{base}?password={self.password}" if self.password else base


@dataclass(frozen=True, slots=True)
class ParsedMagnet:
    """One parsed magnet link with title, size, quality tags, and adult classification."""

    url: str
    info_hash: str
    title: str
    size_bytes: int | None
    tags: tuple[str, ...]
    adult_code: str
    is_adult: bool
    score: int


def parse_size_bytes(text: str | None) -> int | None:
    match = _SIZE_RE.search(text or "")
    if not match:
        return None
    unit = (match.group(2) or match.group(3) or "").upper()
    mult = {"T": 1 << 40, "G": 1 << 30, "M": 1 << 20, "K": 1 << 10}.get(unit)
    if not mult:
        return None
    try:
        return int(round(float(match.group(1)) * mult))
    except ValueError:
        return None


def extract_share_password_reply(text: str | None) -> str:
    """Extract a 4-char 115 access code from a user's standalone reply message.

    115 receive codes are case-sensitive (e.g. ``ra50`` != ``RA50``), so exact case is preserved.
    """

    raw = _INVISIBLE_RE.sub("", text or "").strip()
    if not raw:
        return ""
    stripped = raw.strip("`\"'*「」『』【】[]()（） \t\r\n")
    if re.fullmatch(r"[a-z0-9]{4}", stripped, re.IGNORECASE):
        return stripped
    pm = _SHARE_QUERY_PASS_RE.search(raw) or _SHARE_LABEL_PASS_RE.search(raw)
    return pm.group(1) if pm else ""


def parse_115_share_links(text: str | None) -> list[Share115Link]:
    """Extract all 115 share links and their access codes from pasted text."""

    raw = _INVISIBLE_RE.sub("", text or "").strip()
    if not raw:
        return []
    matches = list(_SHARE_URL_RE.finditer(raw))
    if not matches:
        return []
    by_code: dict[str, int] = {}
    results: list[Share115Link] = []
    for idx, match in enumerate(matches):
        code = match.group(2)
        code_key = code.lower()
        full_url = match.group(1).rstrip(".,;:!?)]}>\"'")
        if not full_url.lower().startswith(("http://", "https://")):
            full_url = f"https://{full_url}"
        tail = match.group(3) or ""
        # Bound password lookahead/lookbehind to avoid cross-talk between adjacent share links
        line_start = raw.rfind("\n", 0, match.start()) + 1
        prev_end = matches[idx - 1].end() if idx > 0 else 0
        next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
        after_seg = raw[match.start() : min(next_start, match.end() + 300)]
        before_start = max(0, match.start() - 120) if idx == 0 else max(prev_end, line_start)
        before_seg = raw[before_start : match.start()]

        password = ""
        from_tail = False
        pm = (
            _SHARE_QUERY_PASS_RE.search(full_url)
            or _SHARE_LABEL_PASS_RE.search(after_seg)
            or _SHARE_QUERY_PASS_RE.search(after_seg)
            or _SHARE_LABEL_PASS_RE.search(before_seg)
        )
        if pm:
            password = pm.group(1)
        else:
            tm = _SHARE_TAIL_RE.search(tail)
            if tm:
                password = tm.group(1)
                from_tail = True

        # Extract surrounding text on the same line or preceding line as title hint
        hint = raw[line_start : match.start()].strip(" ：:|-–—")
        if not hint and line_start > 1:
            prev_start = raw.rfind("\n", 0, line_start - 1) + 1
            prev_line = raw[prev_start : line_start - 1].strip()
            if not _SHARE_URL_RE.search(prev_line):
                hint = prev_line[:120]
        candidate = Share115Link(
            code=code,
            password=password,
            url=full_url,
            raw_hint=hint[:120],
            password_from_tail=from_tail,
        )
        existing_idx = by_code.get(code_key)
        if existing_idx is not None:
            prev = results[existing_idx]
            # Upgrade an earlier passwordless/tail-only entry if a later duplicate (e.g. TG hyperlink entity) has an explicit password
            use_new_pwd = bool(candidate.password) and (
                not prev.password or (prev.password_from_tail and not candidate.password_from_tail)
            )
            results[existing_idx] = Share115Link(
                code=prev.code,
                password=candidate.password if use_new_pwd else prev.password,
                url=candidate.url if use_new_pwd else prev.url,
                raw_hint=prev.raw_hint or candidate.raw_hint,
                password_from_tail=candidate.password_from_tail if use_new_pwd else prev.password_from_tail,
            )
            continue
        by_code[code_key] = len(results)
        results.append(candidate)
    return results


def parse_adult_code(text: str | None) -> tuple[str, tuple[str, ...]]:
    """Detect a JAV/FC2 code and adult release tags using 115List's rules."""

    raw = (text or "").strip()
    if not raw:
        return ("", ())
    cleaned = _CODE_NOISE_RE.sub(" ", raw)
    code = ""
    fc2 = _FC2_CODE_RE.search(cleaned)
    if fc2:
        code = f"FC2-PPV-{fc2.group(1)}"
    else:
        for match in _STD_ADULT_CODE_RE.finditer(cleaned):
            prefix = match.group(1).lower()
            digits = match.group(2)
            if prefix in _NON_ADULT_PREFIXES:
                continue
            # Avoid matching calendar years like 2024-012 / 1998-001
            if prefix.isdigit():
                continue
            if len(digits) == 4 and digits.startswith(("19", "20")) and len(prefix) <= 2:
                continue
            code = f"{prefix.upper()}-{digits}"
            break

    tags: list[str] = []
    if _SUBS_RE.search(raw) or (code and _ADULT_SUB_SUFFIX_RE.search(cleaned)):
        tags.append("中字")
    if _ADULT_TAG_CRACK_RE.search(raw):
        tags.append("破解")
    if _ADULT_TAG_UNCENS_RE.search(raw):
        tags.append("无码")
    if re.search(r"\b4k\b|2160p|\buhd\b", raw, re.IGNORECASE):
        tags.append("4K")
    if _ADULT_TAG_VR_RE.search(raw):
        tags.append("VR")
    return (code, tuple(dict.fromkeys(tags)))


def is_adult_content(text: str | None) -> bool:
    """Return True if title/filename/copy strongly indicates adult video content."""

    if not text:
        return False
    code, _tags = parse_adult_code(text)
    if code:
        return True
    return bool(_ADULT_KEYWORDS_RE.search(text))


def _describe_tags_and_score(title: str, extra: str, *, is_adult: bool) -> tuple[tuple[str, ...], int]:
    combined = f"{title} {extra}"
    tags: list[str] = []
    has_sub = bool(_SUBS_RE.search(combined)) or (is_adult and bool(_ADULT_SUB_SUFFIX_RE.search(title)))
    if has_sub:
        tags.append("中字")
    if _BILINGUAL_RE.search(combined):
        tags.append("双语")
    if _MANDARIN_RE.search(combined):
        tags.append("国语")
    if _CANTONESE_RE.search(combined):
        tags.append("粤语")

    height = 0
    if re.search(r"2160p|\b4k\b|\buhd\b", combined, re.IGNORECASE):
        height = 2160
        tags.append("4K")
    elif re.search(r"1080[pi]|\bfhd\b", combined, re.IGNORECASE):
        height = 1080
        tags.append("1080P")
    elif re.search(r"720p", combined, re.IGNORECASE):
        height = 720
        tags.append("720P")

    if is_adult:
        if _ADULT_TAG_CRACK_RE.search(combined):
            tags.append("破解")
        if _ADULT_TAG_UNCENS_RE.search(combined):
            tags.append("无码")
        if _ADULT_TAG_VR_RE.search(combined):
            tags.append("VR")
    else:
        if re.search(r"\bhdr(?:10\+?)?\b", combined, re.IGNORECASE):
            tags.append("HDR")
        if re.search(r"\bdv\b|dolby\s*vision|杜比视界", combined, re.IGNORECASE):
            tags.append("杜比视界")
        if re.search(r"remux", combined, re.IGNORECASE):
            tags.append("REMUX")
        elif re.search(r"blu-?ray|蓝光|\bbd(?:rip)?\b", combined, re.IGNORECASE):
            tags.append("蓝光")
        if not _SINGLE_EP_RE.search(combined) and _COLLECTION_RE.search(combined):
            tags.append("合集")

    score = 0
    if has_sub:
        score += 100
    if "破解" in tags or "无码" in tags:
        score += 25
    if "双语" in tags:
        score += 10
    if "国语" in tags or "粤语" in tags:
        score += 20
    score += 30 if height == 2160 else (25 if height == 1080 else (10 if height == 720 else 0))
    if "REMUX" in tags or "蓝光" in tags:
        score += 5
    if "合集" in tags:
        score += 8
    return (tuple(dict.fromkeys(tags)), score)


def parse_magnets(text: str | None, *, adult_hint: bool = False) -> list[ParsedMagnet]:
    """Extract, classify, deduplicate, and rank all magnet links in pasted text."""

    raw = (text or "").strip()
    if not raw:
        return []
    seen: dict[str, ParsedMagnet] = {}
    for match in _MAGNET_RE.finditer(raw):
        url = match.group(0).rstrip(".,;:!?)]}>\"'")
        info_hash = match.group(1).lower()
        if info_hash in seen:
            continue
        start = match.start()
        line_start = raw.rfind("\n", 0, start) + 1
        before = raw[line_start:start].strip()
        if not before and line_start > 1:
            prev_start = raw.rfind("\n", 0, line_start - 1) + 1
            prev_line = raw[prev_start : line_start - 1].strip()
            if not _MAGNET_RE.search(prev_line):
                before = prev_line
        before = before.rstrip("：:|-–— \t")
        after_end = raw.find("\n", match.end())
        after = raw[match.end() : (len(raw) if after_end == -1 else after_end)].strip()

        query_part = url.split("?", 1)[1] if "?" in url else ""
        params = parse_qs(query_part)
        dn = unquote_plus((params.get("dn") or [""])[0]).strip()
        title = (dn or before or info_hash).replace("\n", " ")
        title = re.sub(r"\s+", " ", title).strip()[:200]
        extra = f"{before} {after}".strip()

        xl_raw = (params.get("xl") or [""])[0]
        size_bytes: int | None = None
        if xl_raw.isdigit() and int(xl_raw) > 0:
            size_bytes = int(xl_raw)
        else:
            size_bytes = parse_size_bytes(extra) or parse_size_bytes(title)

        code, _adult_tags = parse_adult_code(f"{title} {extra}")
        adult = bool(adult_hint or code or is_adult_content(f"{title} {extra}"))
        tags, score = _describe_tags_and_score(title, extra, is_adult=adult)
        seen[info_hash] = ParsedMagnet(
            url=url,
            info_hash=info_hash,
            title=title,
            size_bytes=size_bytes,
            tags=tags,
            adult_code=code,
            is_adult=adult,
            score=score,
        )
    ranked = sorted(
        seen.values(),
        key=lambda item: (-item.score, item.size_bytes if item.size_bytes is not None else 1 << 62),
    )
    return ranked


def recommend_target_library(texts: list[str] | tuple[str, ...]) -> str:
    """Recommend ``'adult'`` (Yello/长视频) or ``'cinema'`` (影视库)."""

    joined = "\n".join(str(t or "") for t in texts)
    return "adult" if is_adult_content(joined) else "cinema"


def suggest_cinema_folder(title: str | None) -> str:
    """Clean a title into a safe 115 folder name for PPEEopenlist auto-organize."""

    raw = (title or "").strip()
    if not raw:
        return ""
    cleaned = _CODE_NOISE_RE.sub(" ", raw)
    cleaned = _UNSAFE_FOLDER_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-")
    if len(cleaned) > 80:
        cleaned = cleaned[:80].strip(" ._-")
    if not cleaned or cleaned in {".", ".."}:
        return ""
    # Do not create a folder named purely after a 40-char info hash
    if re.fullmatch(r"[0-9a-f]{32,40}", cleaned, re.IGNORECASE):
        return ""
    return cleaned


def has_ppee_cloud_links(text: str | None) -> bool:
    """Return True if ``text`` contains any 115 share link or magnet link."""

    return bool(parse_115_share_links(text) or parse_magnets(text))


_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_VIDEO_EXT_RE = re.compile(r"\.(?:mp4|mkv|avi|mov|wmv|flv|ts|m2ts|iso|rmvb|webm|m4v)$", re.IGNORECASE)
_QUERY_NOISE_RE = re.compile(
    r"\[[^\]]*\]|\([^)]*\)|"
    r"\b(?:2160p|1080[pi]|720p|480p|4k|uhd|hdr10\+?|hdr|dv|x264|x265|h\.?264|h\.?265|hevc|avc|web-?dl|webrip|bluray|blu-?ray|remux|aac|dts(?:-hd)?|ac3|ddp\d*(?:\.\d)?|atmos|flac)\b|"
    r"中字|中文字幕|简中|繁中|简繁|双语|国语|粤语|破解|无码|有码|流出",
    re.IGNORECASE,
)


def is_standalone_adult_query(text: str | None) -> tuple[str, tuple[str, ...]]:
    """Detect whether a short message is a standalone JAV/FC2 code lookup query.

    Returns ``(code, tags)`` when the text has no links, is reasonably short
    (<= 48 chars, <= 5 whitespace tokens), and consists essentially of one
    recognized adult code plus optional release/quality tags.
    """

    raw = _INVISIBLE_RE.sub("", text or "").strip()
    if not raw or len(raw) > 48 or "\n" in raw:
        return ("", ())
    if _URL_RE.search(raw) or has_ppee_cloud_links(raw):
        return ("", ())
    if len(raw.split()) > 5:
        return ("", ())
    code, tags = parse_adult_code(raw)
    if not code:
        return ("", ())
    residual = _CODE_NOISE_RE.sub(" ", raw)
    # Strip matched standard or FC2 code from residual check.
    residual = re.sub(re.escape(code), " ", residual, count=1, flags=re.IGNORECASE)
    if code.startswith("FC2-PPV-"):
        num = code.rsplit("-", 1)[-1]
        residual = re.sub(rf"fc2(?:\s*[-_ ]?\s*ppv)?\s*[-_ ]?\s*{re.escape(num)}", " ", residual, flags=re.IGNORECASE)
    elif "-" in code:
        prefix, digits = code.split("-", 1)
        residual = re.sub(rf"{re.escape(prefix)}\s*[-_ ]?\s*0*{re.escape(digits.lstrip('0') or digits)}", " ", residual, flags=re.IGNORECASE)
    residual = _QUERY_NOISE_RE.sub(" ", residual)
    residual = re.sub(r"[\s\-_.,:：|/\\!！?？~`]+", "", residual)
    if len(residual) > 8:
        return ("", ())
    return (code, tags)


def extract_title_query_hint(texts: list[str] | tuple[str, ...]) -> str:
    """Extract a concise search hint (adult code or cleaned title) for duplicate checks."""

    clean_texts = [str(t or "").strip() for t in texts if str(t or "").strip()]
    if not clean_texts:
        return ""
    for item in clean_texts:
        code, _tags = parse_adult_code(item)
        if code:
            return code
    sample = clean_texts[0].splitlines()[0].strip()
    sample = _VIDEO_EXT_RE.sub("", sample)
    sample = _QUERY_NOISE_RE.sub(" ", sample)
    sample = re.sub(r"[\s._-]+(?:19\d{2}|20\d{2})(?=[\s._-]|$)", " ", sample)
    cleaned = suggest_cinema_folder(sample)
    if len(cleaned) < 2:
        return ""
    if len(cleaned) > 36:
        cleaned = cleaned[:36].strip(" ._-")
    return cleaned
