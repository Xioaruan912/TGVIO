"""Async REST API client for PPEEopenlist (115List / OpenList v4 + tgvio extensions).

Connects directly to PPEEopenlist using the configured OpenList credentials
(automatically reusing ``TGVIO_ARCHIVE_WEBDAV_*`` when dedicated ``TGVIO_OPENLIST_*``
env vars are omitted). Never logs passwords or session tokens.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
import re
from typing import Any
from urllib.parse import quote

import aiohttp

from tgvio.observability import log_event

_ALIST_SALT = "https://github.com/alist-org/alist"
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)
_NATIVE_OFFLINE_TOOLS = (
    "115 Cloud",
    "115 Open",
    "123Pan",
    "123 Open",
    "PikPak",
    "Thunder",
    "ThunderX",
    "ThunderBrowser",
    "GuangYaPan",
)


class OpenListApiError(RuntimeError):
    """User-facing error returned by PPEEopenlist or 115 Cloud."""

    def __init__(
        self,
        message: str,
        *,
        code: int = 500,
        raw_message: str = "",
        already_exists: bool = False,
        needs_password: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = int(code)
        self.raw_message = raw_message or message
        self.already_exists = bool(already_exists)
        self.needs_password = bool(needs_password)


@dataclass(frozen=True, slots=True)
class Share115Item:
    item_id: str
    name: str
    is_dir: bool
    size_bytes: int


@dataclass(frozen=True, slots=True)
class Share115Peek:
    code: str
    password: str
    title: str
    count: int
    items: tuple[Share115Item, ...]


@dataclass(frozen=True, slots=True)
class OfflineSubmitResult:
    target_path: str
    tool: str
    submitted: int
    shares: int
    folder_created: str
    marked_organize: bool


def hash_openlist_password(password: str) -> str:
    """Compute OpenList ``/api/auth/login/hash`` salted SHA-256 digest."""

    return hashlib.sha256(f"{password}-{_ALIST_SALT}".encode("utf-8")).hexdigest()


def _extract_115_detail(raw: str) -> tuple[str, int | None]:
    """Extract clean ``error`` message and ``errno`` from a wrapped 115 JSON body."""

    match = _JSON_OBJ_RE.search(raw or "")
    if not match:
        return ("", None)
    try:
        obj = json.loads(match.group(0))
    except Exception:  # noqa: BLE001
        return ("", None)
    if not isinstance(obj, dict):
        return ("", None)
    detail = str(obj.get("error") or obj.get("msg") or "").strip()
    errno_val = obj.get("errno")
    try:
        errno = int(errno_val) if errno_val is not None and str(errno_val).strip() else None
    except (TypeError, ValueError):
        errno = None
    return (detail, errno)


def classify_openlist_error(raw: str, *, code: int = 500) -> tuple[str, bool, bool]:
    """Translate raw 115 / OpenList error strings into ``(message, already_exists, needs_password)``."""

    text = (raw or "").strip()
    low = text.lower()
    detail, errno = _extract_115_detail(text)
    already_exists = errno == 10008 or "10008" in low or "任务已存在" in text or "task already exist" in low
    if already_exists:
        return ("115 提示「任务已存在」（历史离线记录残留），可一键清理记录后重试。", True, False)
    if "not a 115 share link" in low:
        return ("这不是有效的 115 分享链接。", False, False)
    if "not on a 115 storage" in low:
        return ("目标目录不在 115 网盘挂载下，请检查路径配置。", False, False)
    if (
        errno in {4100008, 4100012}
        or "4100008" in low
        or "4100012" in low
        or "访问码" in text
        or "密码" in text
        or "receive_code" in low
    ):
        if errno == 4100012 or "请输入访问码" in text:
            return ("该 115 分享需要 4 位访问码，请直接回复 4 位访问码或发送带提取码的完整链接。", False, True)
        return ("115 分享访问码错误，请核对后直接回复正确的 4 位访问码。", False, True)
    if (
        errno in {4100024}
        or "4100024" in low
        or "违规" in text
        or "禁止" in text
    ):
        suffix = f"（{detail}）" if detail else ""
        return (f"该 115 分享因违规或限制无法访问{suffix}。", False, False)
    if (
        errno in {4100009, 4100010, 4100018, 4100026}
        or "4100009" in low
        or "4100010" in low
        or "4100018" in low
        or "4100026" in low
        or "shared link invalid" in low
        or "shared link not found" in low
        or "已取消" in text
        or "已过期" in text
        or "不存在" in text
    ):
        suffix = f"（{detail}）" if detail else ""
        return (f"该 115 分享链接已失效、被取消或已过期{suffix}。", False, False)
    if (
        errno in {99, 990001}
        or "990001" in low
        or "user not login" in low
        or "bad cookie" in low
        or "session exited" in low
        or "kicked out" in low
    ):
        return ("PPEEopenlist 的 115 网盘登录态已失效，请先在 PPEEopenlist 重新登录 115。", False, False)
    if "simplehttp tool does not support" in low:
        return ("目标目录未启用 115 Cloud 离线下载工具。", False, False)
    if "permission" in low or code == 403:
        return ("当前 OpenList 账号没有该目录的写入权限。", False, False)
    if code == 401:
        return ("OpenList 登录凭据校验失败，请检查账号和密码配置。", False, False)
    if detail:
        code_tag = f" (errno={errno})" if errno else ""
        return (f"115 返回错误：{detail}{code_tag}", False, False)
    if text:
        return (text[:180], False, False)
    return (f"PPEEopenlist 请求失败（HTTP {code}）", False, False)


def translate_openlist_error(raw: str, *, code: int = 500) -> tuple[str, bool]:
    """Translate raw 115 / OpenList error strings into ``(message, already_exists)``."""

    msg, already, _needs_pwd = classify_openlist_error(raw, code=code)
    return (msg, already)


class PPEEOpenListClient:
    """Async client for PPEEopenlist 115 share, offline magnet, search, and stats APIs."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        cinema_path: str = "/115/影视库",
        adult_path: str = "/115/Yello/长视频",
        shorts_path: str = "/115/Yello/短视频",
        timeout_seconds: float = 25.0,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._username = username.strip()
        self._password = password
        self._cinema_path = "/" + cinema_path.strip("/")
        self._adult_path = "/" + adult_path.strip("/")
        self._shorts_path = "/" + shorts_path.strip("/")
        self._timeout = max(5.0, float(timeout_seconds))
        self._token: str = ""
        self._login_lock = asyncio.Lock()
        self._log = logging.getLogger("tgvio.openlist")

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def cinema_path(self) -> str:
        return self._cinema_path

    @property
    def adult_path(self) -> str:
        return self._adult_path

    @property
    def shorts_path(self) -> str:
        return self._shorts_path

    def path_for(self, target_key: str) -> str:
        return self._adult_path if target_key == "adult" else self._cinema_path

    def label_for(self, target_key: str) -> str:
        return "🔞 Yello/长视频" if target_key == "adult" else "🎬 影视库"

    # ------------------------------------------------------------ auth & HTTP
    async def _login(self, session: aiohttp.ClientSession, *, force: bool = False) -> str:
        async with self._login_lock:
            if self._token and not force:
                return self._token
            payload = {
                "username": self._username,
                "password": hash_openlist_password(self._password),
                "otp_code": "",
            }
            url = f"{self._base_url}/api/auth/login/hash"
            try:
                async with session.post(url, json=payload) as resp:
                    body = await resp.json(content_type=None)
            except Exception as exc:  # noqa: BLE001
                raise OpenListApiError(f"无法连接 PPEEopenlist（{type(exc).__name__}）", code=502) from exc
            code = int(body.get("code") or 500)
            if code != 200:
                raw_msg = str(body.get("message") or "")
                msg, already, needs_pwd = classify_openlist_error(raw_msg, code=code)
                log_event(self._log, logging.WARNING, "openlist.auth.failed", api_code=code, reason=msg[:120])
                raise OpenListApiError(
                    msg,
                    code=code,
                    raw_message=raw_msg,
                    already_exists=already,
                    needs_password=needs_pwd,
                )
            token = str((body.get("data") or {}).get("token") or "").strip()
            if not token:
                raise OpenListApiError("OpenList 登录成功但未返回令牌", code=502)
            self._token = token
            return token

    async def _request(
        self,
        method: str,
        api_path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
        auth: bool = True,
    ) -> Any:
        timeout = aiohttp.ClientTimeout(total=timeout_seconds or self._timeout)
        url = f"{self._base_url}/api{api_path}"
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for attempt in range(2):
                headers: dict[str, str] = {}
                if auth:
                    token = await self._login(session, force=(attempt > 0))
                    headers["Authorization"] = token
                if json_body is not None:
                    headers["Content-Type"] = "application/json"
                try:
                    async with session.request(method, url, json=json_body, headers=headers) as resp:
                        try:
                            body = await resp.json(content_type=None)
                        except Exception:  # noqa: BLE001
                            log_event(
                                self._log,
                                logging.WARNING,
                                "openlist.api.bad_response",
                                api_path=api_path.split("?", 1)[0],
                                http_status=resp.status,
                            )
                            raise OpenListApiError(f"PPEEopenlist 返回异常响应（HTTP {resp.status}）", code=resp.status) from None
                except OpenListApiError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log_event(
                        self._log,
                        logging.WARNING,
                        "openlist.api.transport_error",
                        api_path=api_path.split("?", 1)[0],
                        exception_type=type(exc).__name__,
                    )
                    raise OpenListApiError(f"请求 PPEEopenlist 失败：{type(exc).__name__}", code=502) from exc

                code = int(body.get("code") or 500)
                if code == 401 and auth and attempt == 0:
                    self._token = ""
                    continue
                if code != 200:
                    raw_msg = str(body.get("message") or "")
                    msg, already, needs_pwd = classify_openlist_error(raw_msg, code=code)
                    detail, errno = _extract_115_detail(raw_msg)
                    log_event(
                        self._log,
                        logging.WARNING,
                        "openlist.api.error",
                        api_path=api_path.split("?", 1)[0],
                        api_code=code,
                        errno=errno,
                        detail=(detail or raw_msg)[:140],
                        already_exists=already,
                        needs_code=needs_pwd,
                    )
                    raise OpenListApiError(
                        msg,
                        code=code,
                        raw_message=raw_msg,
                        already_exists=already,
                        needs_password=needs_pwd,
                    )
                return body.get("data")
        raise OpenListApiError("OpenList 会话认证失败", code=401)

    # -------------------------------------------------------------- 115 share
    async def peek_115_share(
        self,
        link: str,
        *,
        path: str | None = None,
        dir_id: str = "",
    ) -> Share115Peek:
        data = await self._request(
            "POST",
            "/tgvio/115/share/peek",
            json_body={
                "link": link,
                "path": path or self._cinema_path,
                "dir": dir_id,
            },
            timeout_seconds=45.0,
        )
        raw_items = (data or {}).get("items") or []
        items = tuple(
            Share115Item(
                item_id=str(entry.get("id") or ""),
                name=str(entry.get("name") or ""),
                is_dir=bool(entry.get("is_dir")),
                size_bytes=max(0, int(entry.get("size") or 0)),
            )
            for entry in raw_items
            if isinstance(entry, dict) and entry.get("id")
        )
        return Share115Peek(
            code=str((data or {}).get("code") or ""),
            password=str((data or {}).get("password") or ""),
            title=str((data or {}).get("title") or "").strip(),
            count=int((data or {}).get("count") or len(items)),
            items=items,
        )

    async def save_115_share(
        self,
        link: str,
        *,
        path: str,
        ids: list[str],
        dir_id: str = "",
    ) -> int:
        if not ids:
            raise OpenListApiError("请至少选择 1 个文件或文件夹", code=400)
        data = await self._request(
            "POST",
            "/tgvio/115/share/save",
            json_body={
                "link": link,
                "path": path,
                "dir": dir_id,
                "ids": [str(item_id) for item_id in ids[:500]],
            },
            timeout_seconds=45.0,
        )
        return int((data or {}).get("saved") or len(ids))

    # ------------------------------------------------------- offline download
    async def offline_tools(self, path: str) -> list[str]:
        encoded = quote(path, safe="/")
        data = await self._request("GET", f"/public/offline_download_tools?path={encoded}", auth=False)
        if not isinstance(data, list):
            return []
        return [str(tool) for tool in data if str(tool).strip()]

    async def pick_offline_tool(self, path: str) -> str:
        tools = await self.offline_tools(path)
        for preferred in _NATIVE_OFFLINE_TOOLS:
            if preferred in tools:
                return preferred
        if tools:
            return tools[0]
        raise OpenListApiError("目标目录所在存储不支持离线下载（未检测到 115 Cloud）", code=400)

    async def mkdir(self, path: str) -> bool:
        """Create a folder on OpenList; returns False if it already existed."""

        try:
            await self._request("POST", "/fs/mkdir", json_body={"path": path})
            return True
        except OpenListApiError as exc:
            low = exc.raw_message.lower()
            if "exist" in low or "已存在" in exc.raw_message:
                return False
            raise

    async def remove(self, parent_dir: str, names: list[str]) -> None:
        if not names:
            return
        await self._request("POST", "/fs/remove", json_body={"dir": parent_dir, "names": names})

    async def list_names(self, path: str, *, refresh: bool = True) -> list[str]:
        """List entry names directly under ``path`` (used for targeted undo lookup)."""

        data = await self._request(
            "POST",
            "/fs/list",
            json_body={"path": path, "page": 1, "per_page": 500, "refresh": bool(refresh)},
            timeout_seconds=30.0,
        )
        content = (data or {}).get("content") or []
        return [str(entry.get("name") or "") for entry in content if isinstance(entry, dict) and entry.get("name")]

    async def mark_organize(self, paths: list[str], *, pending: bool = True) -> None:
        if not paths:
            return
        await self._request("POST", "/tgvio/organize", json_body={"paths": paths, "pending": pending})

    async def submit_offline(
        self,
        path: str,
        urls: list[str],
        *,
        create_folder_name: str = "",
        mark_organize: bool = False,
    ) -> OfflineSubmitResult:
        clean_urls = [u.strip() for u in urls if u and u.strip()]
        if not clean_urls:
            raise OpenListApiError("没有可提交的离线链接", code=400)

        base_dir = "/" + path.strip("/")
        target = base_dir
        created_folder = ""
        if create_folder_name:
            candidate = f"{base_dir}/{create_folder_name}"
            try:
                created = await self.mkdir(candidate)
                target = candidate
                if created:
                    created_folder = create_folder_name
            except OpenListApiError:
                # Fall back to saving directly into base_dir if folder creation fails
                target = base_dir

        tool = await self.pick_offline_tool(target)
        try:
            data = await self._request(
                "POST",
                "/fs/add_offline_download",
                json_body={
                    "path": target,
                    "urls": clean_urls,
                    "tool": tool,
                    "delete_policy": "delete_on_upload_succeed",
                },
                timeout_seconds=45.0,
            )
        except Exception:
            if created_folder:
                try:
                    await self.remove(base_dir, [created_folder])
                except Exception:  # noqa: BLE001
                    pass
            raise

        marked = False
        if mark_organize and target != base_dir:
            try:
                await self.mark_organize([target], pending=True)
                marked = True
            except Exception:  # noqa: BLE001 - organize mark is best-effort
                marked = False

        shares = int((data or {}).get("shares") or 0) if isinstance(data, dict) else 0
        tasks = (data or {}).get("tasks") if isinstance(data, dict) else None
        submitted = len(tasks) if isinstance(tasks, list) and tasks else len(clean_urls)
        return OfflineSubmitResult(
            target_path=target,
            tool=tool,
            submitted=submitted,
            shares=shares,
            folder_created=created_folder,
            marked_organize=marked,
        )

    # --------------------------------------------- PPEEopenlist companion ops
    async def clean_115_offline(self, *, all_tasks: bool = False) -> dict[str, Any]:
        data = await self._request(
            "POST",
            "/admin/tgvio/offline/clean",
            json_body={"all": bool(all_tasks)},
            timeout_seconds=45.0,
        )
        return dict(data or {})

    async def stats(self) -> dict[str, Any]:
        data = await self._request("GET", "/tgvio/stats", timeout_seconds=12.0)
        return dict(data or {})

    async def organize_recent(self) -> dict[str, Any]:
        data = await self._request("GET", "/tgvio/organize/recent", timeout_seconds=12.0)
        return dict(data or {})

    async def library_scope(self) -> dict[str, Any]:
        data = await self._request("GET", "/tgvio/library/scope", timeout_seconds=12.0)
        return dict(data or {})

    async def search_resources(self, query: str) -> dict[str, Any]:
        clean = (query or "").strip()
        if not clean:
            raise OpenListApiError("请输入要搜索的片名或关键词", code=400)
        data = await self._request(
            "POST",
            "/tgvio/resources/search",
            json_body={"q": clean},
            timeout_seconds=35.0,
        )
        return dict(data or {})

    async def site_search(self, query: str, *, limit: int = 20) -> dict[str, Any]:
        encoded = quote((query or "").strip())
        data = await self._request("GET", f"/tgvio/search?q={encoded}&limit={int(limit)}", timeout_seconds=15.0)
        return dict(data or {})
