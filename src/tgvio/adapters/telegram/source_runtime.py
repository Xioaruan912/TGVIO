"""In-Bot source setup: personal-account login, whitelist and reader lifecycle.

Everything the operator needs is driven from the TGVIO chat so no VPS shell is
required. The personal session, its whitelist and the reader are owned here;
the intake runtime only receives the ready reader through a callback.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import time
from typing import Awaitable, Callable

from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)

from tgvio.config import Settings
from tgvio.application.runtime_flags import RuntimeFlags
from tgvio.adapters.telegram.user_source import (
    InspectableMediaItem,
    LinkInspectionResult,
    SourceMediaSummary,
    UserSourceReader,
)
from tgvio.domain.telegram_links import TelegramLink, normalize_chat_input

_WHITELIST_FLAG = "source_chats"
_AD_FLAG = "pick_ads"
_AD_RELEASED_FLAG = "pick_ads_released"
_DONE_FLAG = "pick_done"
_DONE_MAX_FINGERPRINTS = 200
_AD_MAX_FINGERPRINTS = 200
_AD_CACHE_SECONDS = 60.0
_SCAN_CACHE_SECONDS = 300.0
_SCAN_CACHE_ENTRIES = 20
_SUBMITTED_CACHE_SECONDS = 60.0
_MAX_CHATS = 50
_MERGE_READ_CONCURRENCY = 3
_MERGE_ROW_TIMEOUT = 20.0

ReaderReadyHook = Callable[[object, UserSourceReader, int], None]
ReaderStoppedHook = Callable[[], None]
SourceMediaHook = Callable[[int, list, str, bool], Awaitable[object]]


def _accepted_counts(result: object, submitted: int) -> tuple[int, int]:
    """Normalise the intake hook result into ``(accepted, skipped)``."""

    if isinstance(result, tuple) and len(result) == 2:
        try:
            return (int(result[0]), int(result[1]))
        except (TypeError, ValueError):
            pass
    return (int(submitted), 0)
NoticeHook = Callable[[str], Awaitable[None]]


class SourceLoginError(RuntimeError):
    pass


class SourceCoordinator:
    def __init__(
        self,
        settings: Settings,
        repository,
        flags: RuntimeFlags,
        session_path: Path,
        *,
        on_reader_ready: ReaderReadyHook | None = None,
        on_reader_stopped: ReaderStoppedHook | None = None,
    ) -> None:
        self._settings = settings
        self._repository = repository
        self._flags = flags
        self._session_path = Path(session_path)
        self._on_reader_ready = on_reader_ready
        self._on_reader_stopped = on_reader_stopped
        self._client: TelegramClient | None = None
        self._phone: str | None = None
        self._phone_code_hash: str | None = None
        self._user_id: int | None = None
        self._awaiting: str | None = None  # none | phone | code | password | add_chat
        self._reader: UserSourceReader | None = None
        self._on_source_media: SourceMediaHook | None = None
        self._on_notice: NoticeHook | None = None
        self._ad_cache: dict[int, tuple[float, frozenset[str], frozenset[str]]] = {}
        self._scan_cache: dict[tuple, tuple[float, list, bool]] = {}
        self._submitted_cache: dict[int, tuple[float, frozenset[int]]] = {}
        self._done_cache: dict[int, tuple[float, frozenset[str]]] = {}
        self._log = logging.getLogger("tgvio.telegram.source")

    # ---------------------------------------------------------------- status
    @property
    def awaiting(self) -> str | None:
        return self._awaiting

    @property
    def user_id(self) -> int | None:
        return self._user_id

    @property
    def active(self) -> bool:
        return self._reader is not None and self._client is not None

    @property
    def client(self) -> TelegramClient | None:
        return self._client

    def set_awaiting(self, phase: str | None) -> None:
        self._awaiting = phase

    def set_hooks(
        self,
        *,
        on_reader_ready: ReaderReadyHook | None = None,
        on_reader_stopped: ReaderStoppedHook | None = None,
        on_source_media: SourceMediaHook | None = None,
        on_notice: NoticeHook | None = None,
    ) -> None:
        if on_reader_ready is not None:
            self._on_reader_ready = on_reader_ready
        if on_reader_stopped is not None:
            self._on_reader_stopped = on_reader_stopped
        if on_source_media is not None:
            self._on_source_media = on_source_media
        if on_notice is not None:
            self._on_notice = on_notice

    # -------------------------------------------------------------- selection
    def source_count(self) -> int:
        if self._reader is None:
            return len(self.effective_chats())
        return len(self._reader.ordered_chats())

    def source_label(self, index: int = 0) -> str:
        reader = self._reader
        if reader is None:
            entries = self.effective_chats()
            return entries[index] if 0 <= index < len(entries) else ""
        chats = reader.ordered_chats()
        if not chats:
            return ""
        if not 0 <= int(index) < len(chats):
            index = 0
        return reader.label_for(chats[int(index)])

    def _chat_for(self, index: int) -> tuple[int, str] | None:
        reader = self._reader
        if reader is None or self._client is None:
            return None
        chats = reader.ordered_chats()
        if not chats:
            return None
        if not 0 <= int(index) < len(chats):
            index = 0
        chat_id = chats[int(index)]
        return (chat_id, reader.label_for(chat_id))

    def source_key(self, index: int = 0) -> str:
        """Stable cache key for one source (its chat id), independent of order."""

        target = self._chat_for(index)
        return "" if target is None else str(int(target[0]))

    async def list_media(
        self,
        source_index: int = 0,
        *,
        page: int = 0,
        page_size: int = 10,
        since=None,
        refresh: bool = False,
        videos_only: bool = False,
    ) -> tuple[list[SourceMediaSummary], bool, str]:
        """Recent media groups of one source (newest first, albums collapsed).

        One scan is a metadata-only walk of the window, so the result is cached
        for a few minutes; the picker's "refresh" button and a release bypass it.
        """

        target = self._chat_for(source_index)
        if target is None or self._reader is None:
            return ([], False, "")
        chat_id, label = target
        offset = max(0, int(page)) * int(page_size)
        key = (int(chat_id), str(since), int(page_size), offset, bool(videos_only))
        if not refresh:
            cached = self._scan_cache.get(key)
            if cached is not None and time.monotonic() - cached[0] < _SCAN_CACHE_SECONDS:
                return (list(cached[1]), cached[2], label)
        learned, released = await self._ad_fingerprints(chat_id)
        submitted = await self._submitted_ids(chat_id)
        done = await self._done_fingerprints(chat_id)
        extra = {"videos_only": True} if videos_only else {}
        summaries, has_more = await self._reader.list_recent_media(
            chat_id,
            limit=page_size,
            offset=offset,
            since=since,
            learned=learned,
            released=released,
            submitted=submitted,
            done=done,
            **extra,
        )
        self._scan_cache[key] = (time.monotonic(), list(summaries), bool(has_more))
        if len(self._scan_cache) > _SCAN_CACHE_ENTRIES:
            oldest = min(self._scan_cache, key=lambda item: self._scan_cache[item][0])
            self._scan_cache.pop(oldest, None)
        return (summaries, has_more, label)

    async def _submitted_ids(self, chat_id: int) -> frozenset[int]:
        """Source messages of one chat that already belong to a live job."""

        cached = self._submitted_cache.get(int(chat_id))
        now = time.monotonic()
        if cached is not None and now - cached[0] < _SUBMITTED_CACHE_SECONDS:
            return cached[1]
        loader = getattr(self._repository, "list_intake_source_ids", None)
        ids: frozenset[int] = frozenset()
        if loader is not None:
            try:
                ids = frozenset(int(value) for value in await loader(int(chat_id)))
            except Exception as exc:  # noqa: BLE001 - the picker must still work
                self._log.warning(
                    "source.submitted.failed type=%s", type(exc).__name__
                )
                ids = frozenset()
        self._submitted_cache[int(chat_id)] = (now, ids)
        return ids

    def _drop_submitted_cache(self, chat_id: int) -> None:
        self._submitted_cache.pop(int(chat_id), None)

    def _drop_scan_cache(self, chat_id: int) -> None:
        self._scan_cache = {
            key: value for key, value in self._scan_cache.items() if int(key[0]) != int(chat_id)
        }

    async def group_message_ids(
        self,
        source_index: int,
        message_id: int,
    ) -> list[int]:
        """Every message id of one picked album (or just the message)."""

        target = self._chat_for(source_index)
        if target is None or self._reader is None:
            return []
        chat_id, _label = target
        return await self._reader.group_message_ids(chat_id, int(message_id))

    async def thumbnail(
        self,
        source_index: int,
        message_id: int,
        target_dir: Path,
    ):
        """Fetch a cheap preview source for one picked message."""

        target = self._chat_for(source_index)
        if target is None or self._reader is None:
            return None
        chat_id, _label = target
        return await self._reader.fetch_thumbnail(chat_id, int(message_id), target_dir)

    # ------------------------------------------------------ done fingerprints
    async def _done_fingerprints(self, chat_id: int) -> frozenset[str]:
        """Content fingerprints already submitted from one chat.

        Source bots re-upload the same file under a new message id, so the
        message-id check alone would let those show up again.
        """

        cached = self._done_cache.get(int(chat_id))
        now = time.monotonic()
        if cached is not None and now - cached[0] < _AD_CACHE_SECONDS:
            return cached[1]
        done = await self._load_fingerprints(_DONE_FLAG, int(chat_id))
        self._done_cache[int(chat_id)] = (now, done)
        return done

    async def _remember_done(self, chat_id: int, fingerprints) -> int:
        values = [str(value).strip() for value in fingerprints if str(value or "").strip()]
        if not values:
            return 0
        current = await self._done_fingerprints(int(chat_id))
        updated = list(dict.fromkeys((*sorted(current), *values)))[-_DONE_MAX_FINGERPRINTS:]
        await self._flags.set(
            self._repository,
            f"{_DONE_FLAG}_{int(chat_id)}",
            json.dumps(updated),
        )
        self._done_cache.pop(int(chat_id), None)
        self._log.info("source.done.remembered chat=%s total=%s", int(chat_id), len(updated))
        return len(updated)

    async def forget_done_fingerprint(self, source_index: int, fingerprint: str) -> bool:
        """Allow one content fingerprint to be grabbed again."""

        target = self._chat_for(source_index)
        value = str(fingerprint or "").strip()
        if target is None or not value:
            return False
        chat_id = int(target[0])
        current = await self._done_fingerprints(chat_id)
        if value not in current:
            return False
        updated = [entry for entry in sorted(current) if entry != value]
        await self._flags.set(
            self._repository,
            f"{_DONE_FLAG}_{chat_id}",
            json.dumps(updated),
        )
        self._done_cache.pop(chat_id, None)
        self._drop_scan_cache(chat_id)
        self._log.info("source.done.forgotten chat=%s total=%s", chat_id, len(updated))
        return True

    # --------------------------------------------------------- ad fingerprints
    async def _ad_fingerprints(self, chat_id: int) -> tuple[frozenset[str], frozenset[str]]:
        """Learned ad fingerprints and the owner's released ones for one chat."""

        cached = self._ad_cache.get(int(chat_id))
        now = time.monotonic()
        if cached is not None and now - cached[0] < _AD_CACHE_SECONDS:
            return (cached[1], cached[2])
        learned = await self._load_fingerprints(_AD_FLAG, int(chat_id))
        released = await self._load_fingerprints(_AD_RELEASED_FLAG, int(chat_id))
        self._ad_cache[int(chat_id)] = (now, learned, released)
        return (learned, released)

    async def _load_fingerprints(self, flag: str, chat_id: int) -> frozenset[str]:
        raw = self._flags.get(f"{flag}_{int(chat_id)}")
        if not raw:
            return frozenset()
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return frozenset()
        if not isinstance(parsed, list):
            return frozenset()
        return frozenset(str(entry) for entry in parsed if str(entry).strip())

    async def release_fingerprint(self, source_index: int, fingerprint: str) -> bool:
        """Remember that the owner accepted one suspected ad."""

        target = self._chat_for(source_index)
        value = str(fingerprint or "").strip()
        if target is None or not value:
            return False
        chat_id = int(target[0])
        _learned, released = await self._ad_fingerprints(chat_id)
        updated = list(dict.fromkeys((*released, value)))[-_AD_MAX_FINGERPRINTS:]
        await self._flags.set(
            self._repository,
            f"{_AD_RELEASED_FLAG}_{chat_id}",
            json.dumps(updated),
        )
        self._ad_cache.pop(chat_id, None)
        self._drop_scan_cache(chat_id)
        self._log.info(
            "source.ads.released chat=%s total=%s", chat_id, len(updated)
        )
        return True

    async def remember_ad(self, source_index: int, fingerprint: str) -> None:
        """Learn an ad fingerprint so it is recognised immediately next time."""

        target = self._chat_for(source_index)
        value = str(fingerprint or "").strip()
        if target is None or not value:
            return
        chat_id = int(target[0])
        learned, _released = await self._ad_fingerprints(chat_id)
        updated = list(dict.fromkeys((*learned, value)))[-_AD_MAX_FINGERPRINTS:]
        await self._flags.set(
            self._repository,
            f"{_AD_FLAG}_{chat_id}",
            json.dumps(updated),
        )
        self._ad_cache.pop(chat_id, None)
        self._drop_scan_cache(chat_id)

    async def grab_message(
        self,
        source_index: int,
        message_id: int,
        *,
        fingerprint: str = "",
        options: dict | None = None,
    ) -> tuple[int, str, int, int]:
        """Publish one specific message/album selected by the operator."""

        target = self._chat_for(source_index)
        if target is None or self._reader is None or self._user_id is None:
            return (0, "", 0, 0)
        chat_id, label = target
        self._log.info("source.grab.message chat=%s message_id=%s label=%s", chat_id, int(message_id), label)
        media = await self._reader.capture_at(chat_id, int(message_id))
        if not media:
            return (0, label, 0, 0)
        accepted = await self._dispatch(media, label, options=options)
        accepted_count, skipped = _accepted_counts(accepted, len(media))
        if accepted_count == len(media) and not skipped:
            await self._remember_done(chat_id, [fingerprint])
        self._forget_scan(chat_id)
        return (len(media), label, accepted_count, skipped)

    def _forget_scan(self, chat_id: int) -> None:
        """A submitted row must disappear from the picker immediately."""

        self._drop_submitted_cache(int(chat_id))
        self._drop_scan_cache(int(chat_id))

    async def grab_selection(
        self,
        selections: list[tuple[int, int]],
        *,
        fingerprints=(),
        options: dict | None = None,
    ) -> tuple[int, str, int, int, int]:
        """Publish several picked rows as ONE job (merged album).

        Returns ``(item_count, label, failed_rows, accepted, skipped)``. Rows are
        read with bounded concurrency and a per-row timeout; a row that cannot be
        read is skipped instead of failing the whole merge.
        """

        if self._reader is None or self._user_id is None or not selections:
            return (0, "", 0, 0, 0)
        merged: list = []
        seen: set[tuple[int, int]] = set()
        labels: list[str] = []
        failed = 0
        semaphore = asyncio.Semaphore(_MERGE_READ_CONCURRENCY)

        async def read(selection_ordinal: int, source_index: int, message_id: int):
            target = self._chat_for(source_index)
            if target is None:
                return None
            chat_id, label = target
            async with semaphore:
                try:
                    media = await asyncio.wait_for(
                        self._reader.capture_many(chat_id, [message_id]),
                        timeout=_MERGE_ROW_TIMEOUT,
                    )
                except Exception as exc:  # noqa: BLE001 - one bad row must not sink the merge
                    self._log.warning(
                        "source.merge.row_failed chat=%s type=%s",
                        chat_id,
                        type(exc).__name__,
                    )
                    return None
            return (selection_ordinal, int(chat_id), label, media)

        results = await asyncio.gather(
            *(read(ordinal, index, message_id) for ordinal, (index, message_id) in enumerate(selections))
        )
        failed = sum(result is None for result in results)
        completed_rows: list[tuple[int, int]] = []
        for result in sorted((item for item in results if item is not None), key=lambda item: item[0]):
            _ordinal, chat_id, label, media = result
            completed_rows.append((_ordinal, chat_id))
            if label and label not in labels:
                labels.append(label)
            for item in media:
                key = (int(item.source_chat_id or 0), int(item.source_message_id or 0))
                if key in seen:
                    continue
                seen.add(key)
                merged.append(item)
        if not merged:
            return (0, labels[0] if labels else "", failed, 0, 0)
        label = labels[0] if len(labels) == 1 else "多个来源"
        self._log.info(
            "source.grab.selection rows=%s items=%s failed=%s label=%s",
            len(selections),
            len(merged),
            failed,
            label,
        )
        accepted = await self._dispatch(merged, label, merge=True, options=options)
        accepted_count, skipped = _accepted_counts(accepted, len(merged))
        touched = {chat_id for _ordinal, chat_id in completed_rows}
        # Intake only reports aggregate counts. Record a row fingerprint only
        # when every loaded item was accepted, otherwise leave it selectable.
        if accepted_count == len(merged) and not skipped:
            for ordinal, chat_id in completed_rows:
                fingerprint = str(fingerprints[ordinal] if ordinal < len(fingerprints) else "").strip()
                await self._remember_done(chat_id, [fingerprint])
        for chat_id in touched:
            self._forget_scan(chat_id)
        return (len(merged), label, failed, accepted_count, skipped)

    async def _dispatch(self, media: list, label: str = "", *, merge: bool = False, options: dict | None = None):
        if self._on_source_media is None or self._user_id is None:
            return None
        if options:
            return await self._on_source_media(
                int(self._user_id), media, str(label or ""), bool(merge), options
            )
        return await self._on_source_media(
            int(self._user_id), media, str(label or ""), bool(merge)
        )

    async def notice(self, text: str) -> None:
        if self._on_notice is None:
            return
        try:
            await self._on_notice(text)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------- whitelist
    def effective_chats(self) -> tuple[str, ...]:
        raw = self._flags.get(_WHITELIST_FLAG)
        if not raw:
            return tuple(self._settings.source_chats)
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return tuple(self._settings.source_chats)
        if not isinstance(parsed, list):
            return tuple(self._settings.source_chats)
        return tuple(str(entry).strip() for entry in parsed if str(entry).strip())

    def status_line(self) -> str:
        if self.active:
            chats = len(self._reader.allowed_ids) if self._reader is not None else 0
            configured = len(self.effective_chats())
            return f"已登录 · user_id `{self._user_id}` · 白名单 `{chats}/{configured}` 生效"
        if self._awaiting == "phone":
            return "等待你发送手机号"
        if self._awaiting == "code":
            return "等待验证码"
        if self._awaiting == "password":
            return "等待两步验证密码"
        if self._session_path.exists() or Path(f"{self._session_path}.session").exists():
            return "已有 session，但尚未连接"
        return "未登录"

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> bool:
        """Attach an already authorized session file, if present."""

        session_file = Path(f"{self._session_path}.session")
        if not session_file.is_file():
            self._log.info("source.reader.unconfigured")
            return False
        client = TelegramClient(
            str(self._session_path),
            self._settings.api_id,
            self._settings.api_hash,
            request_retries=8,
            connection_retries=8,
        )
        # Keep the real RPC error (e.g. Telegram's GetFile timeout) instead of
        # Telethon's generic "Request was unsuccessful N time(s)".
        client._raise_last_call_error = True
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                self._log.warning("source.session.unauthorized")
                return False
        except Exception as exc:  # noqa: BLE001 - never block bot startup
            self._log.warning("source.session.connect_failed type=%s", type(exc).__name__)
            return False
        self._client = client
        await self._start_updates()
        await self._ensure_reader()
        return True

    async def _start_updates(self) -> None:
        """Sync missed updates once; only used for link/entity resolution."""

        client = self._client
        if client is None:
            return
        try:
            await client.catch_up()
        except Exception as exc:  # noqa: BLE001 - best effort sync
            self._log.warning("source.updates.catch_up_failed type=%s", type(exc).__name__)
        self._log.info("source.updates.ready")

    async def stop(self) -> None:
        self._reader = None
        self._scan_cache = {}
        self._submitted_cache = {}
        self._done_cache = {}
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    async def _ensure_reader(self) -> None:
        client = self._client
        if client is None:
            return
        me = await client.get_me()
        self._user_id = int(getattr(me, "id", 0) or 0)
        reader = UserSourceReader(client, allowed_chats=self.effective_chats())
        resolved = await reader.prepare()
        self._reader = reader
        self._scan_cache = {}
        self._submitted_cache = {}
        self._done_cache = {}
        self._awaiting = None
        self._log.info("source.reader.resolved chats=%s", resolved)
        if self._on_reader_ready is not None:
            self._on_reader_ready(client, reader, self._user_id)

    # ---------------------------------------------------------------- login
    async def request_code(self, phone: str) -> str:
        phone = (phone or "").strip()
        if not phone:
            raise SourceLoginError("手机号不能为空")
        await self._discard_client()
        client = TelegramClient(
            str(self._session_path),
            self._settings.api_id,
            self._settings.api_hash,
        )
        await client.connect()
        try:
            sent = await client.send_code_request(phone)
        except PhoneNumberInvalidError as exc:
            await self._discard_client(client)
            raise SourceLoginError("手机号格式不正确") from exc
        except FloodWaitError as exc:
            await self._discard_client(client)
            raise SourceLoginError(f"请求过于频繁，请等待 {int(exc.seconds)} 秒") from exc
        self._client = client
        self._phone = phone
        self._phone_code_hash = str(getattr(sent, "phone_code_hash", "") or "")
        self._awaiting = "code"
        return "验证码已发送：请查看你账号的 Telegram 消息或短信，然后把验证码发给我。"

    async def submit_code(self, code: str) -> str:
        if self._client is None or not self._phone:
            raise SourceLoginError("请先发送手机号")
        value = (code or "").strip().replace(" ", "")
        if not value:
            raise SourceLoginError("验证码不能为空")
        try:
            await self._client.sign_in(
                self._phone,
                value,
                phone_code_hash=self._phone_code_hash,
            )
        except SessionPasswordNeededError:
            self._awaiting = "password"
            return "该账号开启了两步验证，请把两步验证密码发给我。"
        except PhoneCodeInvalidError as exc:
            raise SourceLoginError("验证码不正确，请重新输入") from exc
        except PhoneCodeExpiredError as exc:
            self._awaiting = "phone"
            raise SourceLoginError("验证码已过期，请重新发送手机号") from exc
        except FloodWaitError as exc:
            raise SourceLoginError(f"尝试过于频繁，请等待 {int(exc.seconds)} 秒") from exc
        return await self._finish_login()

    async def submit_password(self, password: str) -> str:
        if self._client is None:
            raise SourceLoginError("登录流程已失效，请重新发送手机号")
        if not (password or "").strip():
            raise SourceLoginError("密码不能为空")
        try:
            await self._client.sign_in(password=password)
        except PasswordHashInvalidError as exc:
            raise SourceLoginError("两步验证密码不正确") from exc
        return await self._finish_login()

    async def _finish_login(self) -> str:
        session_file = Path(f"{self._session_path}.session")
        try:
            session_file.chmod(0o600)
        except OSError:
            pass
        # The client connected while unauthorized; reconnect so Telethon runs on
        # an authorized session before we read chats with it.
        await self._reconnect_after_login()
        await self._ensure_reader()
        chats = self.effective_chats()
        if not chats:
            return "登录成功，但还【没有来源白名单】。请点「➕ 添加来源」把我允许读取的聊天加进来。"
        if self._reader is None or not self._reader.allowed_ids:
            return "登录成功，但白名单里的来源都无法解析；请检查名称或 ID 后重试。"
        return (
            "登录成功，已启用 "
            f"{len(self._reader.allowed_ids)} 个来源。用 `/pick` 选择要发布的内容。"
        )

    async def logout(self) -> str:
        client = self._client
        self._reader = None
        self._awaiting = None
        if client is not None:
            try:
                if await client.is_user_authorized():
                    await client.log_out()
            except Exception:  # noqa: BLE001
                pass
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
        self._client = None
        self._user_id = None
        self._phone = None
        self._phone_code_hash = None
        for path in (
            Path(f"{self._session_path}.session"),
            Path(f"{self._session_path}.session-journal"),
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        if self._on_reader_stopped is not None:
            self._on_reader_stopped()
        return "已退出登录并删除 session。"

    async def _reconnect_after_login(self) -> None:
        client = self._client
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        try:
            await client.connect()
        except Exception as exc:  # noqa: BLE001
            self._log.warning("source.session.reconnect_failed type=%s", type(exc).__name__)
            return
        await self._start_updates()

    async def _discard_client(self, client: TelegramClient | None = None) -> None:
        target = client if client is not None else self._client
        self._client = None
        if target is not None:
            try:
                await target.disconnect()
            except Exception:  # noqa: BLE001
                pass

    async def inspect_links(self, text: str) -> LinkInspectionResult | None:
        if self._reader is None or not hasattr(self._reader, "inspect_links"):
            return None
        return await self._reader.inspect_links(text)

    async def inspect_references(self, links: list[TelegramLink]) -> LinkInspectionResult | None:
        if self._reader is None:
            return None
        return await self._reader.inspect_references(links)

    async def inspect_post(self, source_index: int, post_id: int) -> LinkInspectionResult | None:
        target = self._chat_for(source_index)
        if target is None or self._reader is None or not hasattr(self._reader, "inspect_post_items"):
            return None
        chat_id, _label = target
        return await self._reader.inspect_post_items(chat_id, int(post_id))

    async def fetch_inspectable_thumb(
        self,
        item: InspectableMediaItem,
        target_dir: Path,
        idx: int,
    ) -> Path | None:
        if self._reader is None or not hasattr(self._reader, "fetch_inspectable_thumb"):
            return None
        return await self._reader.fetch_inspectable_thumb(item, target_dir, idx)

    async def ensure_chat_and_index(self, value: str) -> int:
        entry = normalize_chat_input(value)
        if not entry:
            raise SourceLoginError("请输入 @频道名、频道链接或 -100 开头的 ID")
        if self._reader is None or self._client is None:
            raise SourceLoginError("请先登录个人来源账号")
        low = entry.lower()
        for idx, cid in enumerate(self._reader.ordered_chats()):
            label = (self._reader.label_for(cid) or "").strip()
            if label.lower() == low or str(cid) == entry:
                return idx
        try:
            lookup: str | int = int(entry) if entry.lstrip("-").isdigit() else entry
            entity = await self._reader._resolve_entity(lookup)
            from telethon import utils

            peer_id = int(utils.get_peer_id(entity))
            for idx, cid in enumerate(self._reader.ordered_chats()):
                if int(cid) == peer_id:
                    return idx
        except Exception:  # noqa: BLE001 - fall back to add_chat
            pass
        await self.add_chat(entry)
        assert self._reader is not None
        for idx, cid in enumerate(self._reader.ordered_chats()):
            label = (self._reader.label_for(cid) or "").strip()
            if label.lower() == low or str(cid) == entry:
                return idx
        return max(0, len(self._reader.ordered_chats()) - 1)

    # ------------------------------------------------------------- whitelist
    async def add_chat(self, value: str) -> str:
        entry = normalize_chat_input(value)
        if not entry:
            raise SourceLoginError("请输入 @频道名 或 -100 开头的 ID")
        current = list(self.effective_chats())
        if entry in current:
            return f"`{entry}` 已在白名单里。"
        if len(current) >= _MAX_CHATS:
            raise SourceLoginError(f"白名单最多 {_MAX_CHATS} 条")
        client = self._client
        if client is None:
            raise SourceLoginError("请先登录来源账号")
        try:
            lookup: str | int = int(entry) if entry.lstrip("-").isdigit() else entry
            try:
                entity = await client.get_entity(lookup)
            except Exception:
                get_dialogs = getattr(client, "get_dialogs", None)
                if callable(get_dialogs):
                    await get_dialogs(limit=500)
                entity = await client.get_entity(lookup)
            from telethon import utils

            resolved = int(utils.get_peer_id(entity))
        except Exception as exc:  # noqa: BLE001
            raise SourceLoginError(f"无法识别 `{entry}`；确认账号已加入该聊天") from exc
        current.append(entry)
        await self._flags.set(self._repository, _WHITELIST_FLAG, json.dumps(current))
        await self._ensure_reader()
        if self._reader is None or resolved not in self._reader.allowed_ids:
            raise SourceLoginError("已保存，但本次解析失败；请重试")
        return f"已添加来源 `{entry}`。"

    async def remove_chat(self, index: int) -> str:
        current = list(self.effective_chats())
        if not 0 <= index < len(current):
            raise SourceLoginError("来源不存在")
        removed = current.pop(index)
        await self._flags.set(self._repository, _WHITELIST_FLAG, json.dumps(current))
        await self._ensure_reader()
        return f"已移除来源 `{removed}`。"

    async def dialogs(self, *, limit: int = 300) -> list[dict[str, object]]:
        """Channels and groups the personal account is in, for picking sources."""

        client = self._client
        if client is None:
            raise SourceLoginError("请先登录来源账号")
        from telethon import utils

        listed: list[dict[str, object]] = []
        async for dialog in client.iter_dialogs(limit=max(1, min(int(limit), 500))):
            if not (dialog.is_channel or dialog.is_group):
                continue
            entity = dialog.entity
            listed.append(
                {
                    "id": str(int(utils.get_peer_id(entity))),
                    "title": str(dialog.name or "")[:120],
                    "username": getattr(entity, "username", None),
                    "kind": "channel" if dialog.is_channel and not dialog.is_group else "group",
                    "restricted": bool(getattr(entity, "noforwards", False)),
                }
            )
        return listed

    def sources(self) -> list[dict[str, object]]:
        """Resolved whitelist entries in picker order (their index is the source index)."""

        reader = self._reader
        if reader is None:
            return []
        title_fn = getattr(reader, "title_for", reader.label_for)
        restricted_fn = getattr(reader, "is_restricted", lambda _cid: False)
        return [
            {
                "index": index,
                "id": str(int(chat_id)),
                "label": reader.label_for(chat_id),
                "title": title_fn(chat_id),
                "restricted": bool(restricted_fn(chat_id)),
            }
            for index, chat_id in enumerate(reader.ordered_chats())
        ]

    def whitelist(self) -> list[str]:
        return list(self.effective_chats())
