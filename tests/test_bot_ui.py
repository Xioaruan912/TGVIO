from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
import unittest

from telethon import events

from tgvio.adapters.telegram.bot_ui import (
    BTN_BEGIN,
    BTN_END,
    BotUIRouter,
    collection_inline_buttons,
    reply_keyboard,
)
from tgvio.adapters.telegram.user_source import SourceMediaSummary
from tgvio.domain.job import MediaKind


def _all_callbacks(buttons) -> list[bytes]:
    out: list[bytes] = []
    for row in buttons:
        for btn in row:
            data = getattr(btn, "data", None)
            if data is not None:
                out.append(bytes(data))
    return out


class FakeBotControl:
    def __init__(self) -> None:
        self.archive_enabled = True
        self.paused = False
        self.style = "default"
        self.spoiler = "source"
        self.flags = {"alerts_enabled": True, "daily_cleanup_enabled": True}
        self.actions: list[tuple[str, str]] = []

    async def status(self):
        return {
            "queue_paused": self.paused,
            "jobs": {"downloading": 1, "succeeded": 12, "failed": 1},
            "archive": {"enabled": True, "root": "TGVIO", "states": {"committed": 10, "failed": 1}},
            "cache": {"bytes_used": 2 * 1024 * 1024, "eligible_jobs": 1, "blocked_by_archive": 0, "retention_hours": 24},
            "disk_free_bytes": 40 * 1024**3,
            "destination": "@dest",
        }

    async def jobs(self, filter_key: str, page: int = 0, *, page_size: int = 8):
        del page_size
        return {
            "filter": filter_key,
            "page": page,
            "pages": 1,
            "total": 1,
            "items": [
                {
                    "id": "12345678-1234-1234-1234-1234567890ab",
                    "number": 42,
                    "state": "failed" if filter_key == "failed" else "downloading",
                    "state_label": "失败" if filter_key == "failed" else "下载中",
                    "held": False,
                    "archive_only": False,
                    "media": {"video": 2, "photo": 0, "document": 0},
                    "size_bytes": 50 * 1024 * 1024,
                    "title": "样例视频",
                    "progress": None,
                    "archive": {"state": "failed", "state_label": "备份失败", "retryable": True},
                }
            ],
        }

    async def job(self, job_id: str):
        return {
            "id": job_id,
            "number": 42,
            "state": "failed",
            "state_label": "失败",
            "held": False,
            "archive_only": False,
            "media": {"video": 2, "photo": 0, "document": 0},
            "size_bytes": 50 * 1024 * 1024,
            "title": "样例视频",
            "confirmed_messages": 0,
            "retryable": True,
            "error": {"code": "timeout", "title": "超时", "explanation": "可重试"},
            "archive": {
                "state": "failed",
                "state_label": "备份失败",
                "path": "TGVIO/2026-12-01/01_ch",
                "stored": 1,
                "objects": 2,
                "retryable": True,
                "error": {"title": "WebDAV 502", "explanation": "重试即可"},
            },
            "items": [{"index": 0, "kind": "video", "name": "clip.mkv", "size_bytes": 25 * 1024 * 1024, "duration_seconds": 95}],
        }

    async def retry(self, job_id: str):
        self.actions.append(("retry", job_id))
        return await self.job(job_id)

    async def retry_archive(self, job_id: str):
        self.actions.append(("retry_archive", job_id))
        return await self.job(job_id)

    async def hold(self, job_id: str):
        self.actions.append(("hold", job_id))
        return await self.job(job_id)

    async def resume(self, job_id: str):
        self.actions.append(("resume", job_id))
        return await self.job(job_id)

    async def cancel(self, job_id: str):
        self.actions.append(("cancel", job_id))
        return await self.job(job_id)

    async def retry_all(self):
        self.actions.append(("retry_all", ""))
        return {"retried": 1, "archives": 1, "recovered": 0, "unchanged": 0}

    async def probe_archive(self):
        return {"ok": True, "latency_ms": 14, "exists": True, "is_collection": True, "error": None}

    async def clean_cache(self):
        return {"removed_jobs": 2, "removed_bytes": 10 * 1024 * 1024, "blocked_by_archive": 0}

    async def pause_queue(self):
        self.paused = True
        return await self.status()

    async def resume_queue(self):
        self.paused = False
        return await self.status()

    async def settings(self):
        return {
            "style": self.style,
            "styles": [
                {"key": "default", "label": "默认"},
                {"key": "cover", "label": "封面"},
                {"key": "minimal", "label": "极简"},
            ],
            "spoiler_mode": self.spoiler,
            "spoiler_modes": ["source", "always_spoiler", "always_normal"],
            "flags": dict(self.flags),
        }

    async def update_settings(self, patch):
        if "style" in patch:
            self.style = patch["style"]
        if "spoiler_mode" in patch:
            self.spoiler = patch["spoiler_mode"]
        if "flags" in patch:
            self.flags.update(patch["flags"])
        return await self.settings()


class FakeSource:
    def __init__(self) -> None:
        self.active = True
        self.awaiting: str | None = None
        self.grabbed: list[tuple] = []
        self.merged: list[tuple] = []
        self._wl = ["-1001", "@open"]

    def set_awaiting(self, phase: str | None) -> None:
        self.awaiting = phase

    def status_line(self) -> str:
        return "已登录"

    def whitelist(self) -> list[str]:
        return list(self._wl)

    def sources(self):
        return [
            {"index": 0, "id": "-1002", "label": "@open", "title": "普通频道", "restricted": False},
            {"index": 1, "id": "-1001", "label": "-1001", "title": "私密禁转频道", "restricted": True},
        ]

    async def list_media(self, source_index: int = 0, *, page: int = 0, page_size: int = 6, refresh: bool = False, videos_only: bool = False):
        del source_index, page, page_size, refresh, videos_only
        return (
            [
                SourceMediaSummary(
                    message_id=101,
                    kinds=(MediaKind.VIDEO,),
                    item_count=1,
                    size_bytes=40 * 1024 * 1024,
                    duration_seconds=125,
                    date=None,
                    grouped_id=None,
                    video_count=1,
                    caption="禁转高清片.mkv",
                    fingerprint="fp-101",
                    width=1920,
                    height=1080,
                ),
                SourceMediaSummary(
                    message_id=102,
                    kinds=(MediaKind.VIDEO,),
                    item_count=1,
                    size_bytes=20 * 1024 * 1024,
                    duration_seconds=60,
                    date=None,
                    grouped_id=None,
                    video_count=1,
                    caption="第二条视频",
                    fingerprint="fp-102",
                ),
            ],
            False,
            "私密禁转频道",
        )

    async def grab_message(self, source_index: int, message_id: int, *, fingerprint: str = "", options=None):
        self.grabbed.append((source_index, message_id, fingerprint, options))
        return (1, "ch", 1, 0)

    async def grab_selection(self, selections, *, fingerprints=(), options=None):
        self.merged.append((list(selections), list(fingerprints), options))
        return (len(selections), "ch", 0, len(selections), 0)

    async def dialogs(self, *, limit: int = 300):
        del limit
        return [
            {"id": "-1002", "title": "普通频道", "username": "open", "kind": "channel", "restricted": False},
            {"id": "-1009", "title": "新禁转频道", "username": None, "kind": "channel", "restricted": True},
        ]

    async def add_chat(self, value: str) -> str:
        self._wl.append(value)
        return f"已添加 {value}"

    async def remove_chat(self, index: int) -> str:
        removed = self._wl.pop(index)
        return f"已移除 {removed}"

    async def request_code(self, phone: str) -> str:
        self.awaiting = "code"
        return f"sent:{phone}"

    async def submit_code(self, code: str) -> str:
        self.awaiting = None
        return f"ok:{code}"


class FakeCallbackEvent:
    def __init__(self, sender_id: int, data: bytes) -> None:
        self.sender_id = sender_id
        self.chat_id = sender_id
        self.data = data
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text: str = "", *, alert: bool = False) -> None:
        self.answers.append((text, alert))

    async def edit(self, text: str, *, buttons=None, link_preview=False) -> None:
        del link_preview
        self.edits.append((text, buttons))


class BotUITests(unittest.IsolatedAsyncioTestCase):
    async def test_all_views_respect_64_byte_callback_limit_and_restricted_priority(self) -> None:
        control = FakeBotControl()
        source = FakeSource()
        client = SimpleNamespace(send_message=lambda *a, **kw: None, add_event_handler=lambda *a, **kw: None)
        router = BotUIRouter(client, control, allowed_users=(42,), source=source)

        views = [
            await router.render_home(42, 42),
            router._pick.render_channels(42),
            await router._pick.render_picker(42, source_index=1),
            await router._pick.render_dialogs(42, 0),
            await router.render_jobs("failed", 0),
            await router.render_job_detail("12345678-1234-1234-1234-1234567890ab"),
            await router.render_storage(),
            await router.render_settings(),
        ]
        for _text, buttons in views:
            for data in _all_callbacks(buttons):
                self.assertLessEqual(len(data), 64, f"callback exceeds 64 bytes: {data!r}")

        # Restricted channel appears FIRST in channel chooser and dialog chooser
        _ch_text, ch_btns = router._pick.render_channels(42)
        self.assertIn("🔒", ch_btns[0][0].text)
        _dl_text, dl_btns = await router._pick.render_dialogs(42, 0)
        self.assertIn("🔒", dl_btns[0][0].text)

        # Reply keyboard & collection buttons
        self.assertEqual(reply_keyboard(collecting=False)[0][0].button.text, BTN_BEGIN)
        self.assertEqual(reply_keyboard(collecting=True)[0][0].button.text, BTN_END)
        for data in _all_callbacks(collection_inline_buttons(archive_enabled=True)):
            self.assertLessEqual(len(data), 64)

    async def test_picker_select_merge_and_submit_webdav_vs_publish(self) -> None:
        control = FakeBotControl()
        source = FakeSource()
        client = SimpleNamespace(send_message=lambda *a, **kw: None, add_event_handler=lambda *a, **kw: None)
        router = BotUIRouter(client, control, allowed_users=(42,), source=source)

        async def click(payload: bytes, sender: int = 42) -> FakeCallbackEvent:
            ev = FakeCallbackEvent(sender, payload)
            try:
                await router._on_callback(ev)
            except events.StopPropagation:
                pass
            return ev

        # Unauthorized user blocked
        denied = await click(b"ui:home", sender=999)
        self.assertEqual(denied.answers, [("无权操作", True)])

        # Open restricted channel -> select item 0 & 1 -> enable merge -> submit archive-only
        await click(b"ui:pk:o:1")
        await click(b"ui:pk:t:0")
        await click(b"ui:pk:t:1")
        await click(b"ui:pk:mrg")
        res = await click(b"ui:pk:go:arc")
        self.assertEqual(len(source.merged), 1)
        self.assertEqual(source.merged[0][2], {"archive_only": True})
        self.assertIn("仅存网盘", res.answers[0][0])

        # Turn merge off, select item 0, submit publish+archive
        await click(b"ui:pk:mrg")
        await click(b"ui:pk:t:0")
        await click(b"ui:pk:go:pub")
        self.assertEqual(len(source.grabbed), 1)
        self.assertIsNone(source.grabbed[0][3])

        # Storage probe & clean
        probe_ev = await click(b"ui:st:probe")
        self.assertIn("14 ms", probe_ev.answers[0][0])
        clean_ev = await click(b"ui:st:clean")
        self.assertIn("10 MB", clean_ev.answers[0][0])

        # Login wizard text consumption
        await click(b"ui:src:login")
        self.assertEqual(source.awaiting, "phone")
        self.assertEqual(await router.handle_pending_text("+8613800138000"), "sent:+8613800138000")
        self.assertEqual(await router.handle_pending_text("12345"), "ok:12345")

    async def test_home_uses_actionable_failures_instead_of_hidden_historical_failed(self) -> None:
        class HiddenFailureControl(FakeBotControl):
            async def status(self):
                data = await super().status()
                data["jobs"] = {"succeeded": 98, "failed": 1}
                data["actionable_failures"] = 0
                return data

        control = HiddenFailureControl()
        client = SimpleNamespace(send_message=lambda *a, **kw: None, add_event_handler=lambda *a, **kw: None)
        router = BotUIRouter(client, control, allowed_users=(42,))
        text, buttons = await router.render_home(42, 42)
        self.assertIn("已完成 98", text)
        self.assertNotIn("异常 1", text)
        self.assertIn(b"ui:jb:running:0", _all_callbacks(buttons))
        self.assertNotIn(b"ui:jb:failed:0", _all_callbacks(buttons))

        # History tab exists in render_jobs
        _jtext, jbtns = await router.render_jobs("history", 0)
        self.assertIn(b"ui:jb:history:0", _all_callbacks(jbtns))


if __name__ == "__main__":
    unittest.main()
