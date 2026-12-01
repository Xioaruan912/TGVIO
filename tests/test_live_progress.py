from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from tgvio.adapters.telegram.bot_ui import BotUIRouter
from tgvio.adapters.telegram.bot_ui_douyin import BotDouyinUI
from tgvio.adapters.telegram.live_progress import (
    LiveJobTracker,
    SpeedEstimator,
    ThrottledStatusEditor,
    compact_job_status,
)
from tgvio.adapters.telegram.uploads import BoundedTelegramUploader
from tgvio.adapters.webdav_archive import WebDavArchiveTransport
from tgvio.application.transfer_progress import (
    clear_live_archive_progress,
    emit_transfer_progress,
    get_live_archive_progress,
    set_live_archive_progress,
    transfer_progress_scope,
)
from tgvio.domain.douyin import DouyinAnalysis
from tgvio.domain.progress import (
    JobProgress,
    format_compact_progress,
    format_progress_bar,
    format_speed,
    format_transfer_bytes,
    format_transfer_line,
    progress_percent,
)


class ProgressFormattingTests(unittest.TestCase):
    def test_formatters_produce_consistent_readable_output(self) -> None:
        self.assertEqual(progress_percent(50, 100), 50)
        self.assertEqual(progress_percent(120, 100), 100)
        self.assertIsNone(progress_percent(10, 0))
        self.assertEqual(format_progress_bar(50, width=10), "▰▰▰▰▰▱▱▱▱▱")
        self.assertEqual(format_transfer_bytes(5 * 1024 * 1024), "5.0 MB")
        self.assertEqual(format_speed(2.5 * 1024 * 1024), "2.5 MB/s")
        line = format_transfer_line(
            "⬇️",
            "下载中",
            25 * 1024 * 1024,
            50 * 1024 * 1024,
            speed_bps=4.0 * 1024 * 1024,
            item_index=1,
            item_total=3,
        )
        self.assertIn("下载中 (2/3) 50%", line)
        self.assertIn("▰▰▰▰▰▱▱▱▱▱", line)
        self.assertIn("25.0 MB / 50.0 MB", line)
        self.assertIn("4.0 MB/s", line)

        badge = format_compact_progress(
            "publishing",
            30 * 1024 * 1024,
            60 * 1024 * 1024,
            detail_code="uploading",
        )
        self.assertEqual(badge, "⬆️ 上传频道 50%")

    def test_speed_estimator_resets_on_phase_switch(self) -> None:
        now = [10.0]
        est = SpeedEstimator(clock=lambda: now[0])
        self.assertIsNone(est.update("dl", 0))
        now[0] = 11.0
        spd = est.update("dl", 2 * 1024 * 1024)
        self.assertIsNotNone(spd)
        assert spd is not None
        self.assertAlmostEqual(spd, 2 * 1024 * 1024, delta=1000)
        # Switching to upload phase resets cleanly
        self.assertIsNone(est.update("up", 0))


class TransferProgressScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_scope_isolates_and_clears_archive_registry(self) -> None:
        events: list[tuple[int, int | None]] = []
        with transfer_progress_scope(lambda cur, tot: events.append((cur, tot))):
            emit_transfer_progress(128, 512)
        emit_transfer_progress(256, 512)
        self.assertEqual(events, [(128, 512)])

        jp = JobProgress(job_id="j1", phase="archiving", current=50, total=100, detail_code="uploading")
        set_live_archive_progress("j1", jp)
        self.assertEqual(get_live_archive_progress("j1"), jp)
        clear_live_archive_progress("j1")
        self.assertIsNone(get_live_archive_progress("j1"))

    async def test_bounded_telegram_uploader_reports_part_progress(self) -> None:
        class FakeClient:
            async def __call__(self, request):
                del request
                return True

            async def upload_file(self, file, **kwargs):
                del file, kwargs
                return "fallback"

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "clip.bin"
            p.write_bytes(b"a" * (64 * 1024 * 3 + 100))
            uploader = BoundedTelegramUploader(
                FakeClient(),
                per_file_workers=2,
                global_workers=2,
                part_size_kb=64,
            )
            ticks: list[tuple[int, int | None]] = []
            await uploader.upload(p, progress_callback=lambda c, t: ticks.append((c, t)))
            self.assertGreaterEqual(len(ticks), 3)
            self.assertEqual(ticks[0][0], 0)
            self.assertEqual(ticks[-1], (p.stat().st_size, p.stat().st_size))

    async def test_webdav_stream_put_emits_chunk_progress(self) -> None:
        class FakeConn:
            def __init__(self) -> None:
                self.sock = None
                self.sent = 0

            def putrequest(self, *args, **kwargs):
                del args, kwargs

            def putheader(self, *args, **kwargs):
                del args, kwargs

            def endheaders(self):
                pass

            def send(self, chunk: bytes):
                self.sent += len(chunk)

            def getresponse(self):
                return SimpleNamespace(status=201, read=lambda: b"")

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "video.mp4"
            p.write_bytes(b"x" * (200 * 1024))
            transport = WebDavArchiveTransport(
                "https://dav.example.com/root",
                "user",
                "pass",
                chunk_bytes=64 * 1024,
            )
            transport._connect = lambda: FakeConn()  # type: ignore[method-assign]
            ticks: list[tuple[int, int | None]] = []
            status = transport._stream_put_sync(
                p,
                "/root/video.mp4",
                p.stat().st_size,
                progress_callback=lambda c, t: ticks.append((c, t)),
            )
            self.assertEqual(status, 201)
            self.assertEqual(ticks[0], (0, p.stat().st_size))
            self.assertEqual(ticks[-1], (p.stat().st_size, p.stat().st_size))


class ThrottledEditorAndLiveTrackerTests(unittest.IsolatedAsyncioTestCase):
    async def test_throttled_editor_rate_limits_and_respects_flood_wait(self) -> None:
        now = [100.0]
        edits: list[str] = []

        class FakeFlood(Exception):
            seconds = 5

        fail_next = [False]

        async def edit(text: str, buttons):
            del buttons
            if fail_next[0]:
                fail_next[0] = False
                raise FakeFlood()
            edits.append(text)

        editor = ThrottledStatusEditor(edit, min_interval=2.0, clock=lambda: now[0])
        editor.schedule("10%")
        await editor.wait()
        self.assertEqual(edits, ["10%"])

        # Within 2.0s interval -> skipped
        now[0] = 101.0
        editor.schedule("20%")
        await editor.wait()
        self.assertEqual(edits, ["10%"])

        # Trigger FloodWait at 102.5s -> backoff until 108.5s
        now[0] = 102.5
        fail_next[0] = True
        editor.schedule("30%")
        await editor.wait()
        self.assertEqual(edits, ["10%"])

        # Suppressed during backoff window
        now[0] = 105.0
        editor.schedule("50%", force=True)
        await editor.wait()
        self.assertEqual(edits, ["10%"])

        # Allowed after backoff expires
        now[0] = 109.0
        await editor.flush("100%")
        self.assertEqual(edits, ["10%", "100%"])

    async def test_live_job_tracker_progresses_through_download_upload_archive_and_settles(self) -> None:
        stages = [
            {
                "id": "job-1",
                "number": 102,
                "state": "downloading",
                "state_label": "下载中",
                "held": False,
                "archive_only": False,
                "title": "测试高清视频",
                "media": {"video": 1, "photo": 0, "document": 0},
                "size_bytes": 100 * 1024 * 1024,
                "confirmed_messages": 0,
                "progress": {
                    "phase": "downloading",
                    "current": 45 * 1024 * 1024,
                    "total": 100 * 1024 * 1024,
                    "item_index": 0,
                    "item_total": 1,
                    "detail_code": None,
                },
                "archive": None,
            },
            {
                "id": "job-1",
                "number": 102,
                "state": "publishing",
                "state_label": "发布中",
                "held": False,
                "archive_only": False,
                "title": "测试高清视频",
                "media": {"video": 1, "photo": 0, "document": 0},
                "size_bytes": 100 * 1024 * 1024,
                "confirmed_messages": 0,
                "progress": {
                    "phase": "publishing",
                    "current": 70 * 1024 * 1024,
                    "total": 100 * 1024 * 1024,
                    "item_index": 0,
                    "item_total": 1,
                    "detail_code": "uploading",
                },
                "archive": {
                    "state": "uploading",
                    "state_label": "上传中",
                    "stored": 0,
                    "objects": 1,
                    "path": "/2026-12-01/001",
                    "retryable": False,
                    "error": None,
                    "progress": {
                        "phase": "archiving",
                        "current": 50 * 1024 * 1024,
                        "total": 100 * 1024 * 1024,
                        "item_index": 0,
                        "item_total": 1,
                        "detail_code": "uploading",
                    },
                },
            },
            {
                "id": "job-1",
                "number": 102,
                "state": "succeeded",
                "state_label": "已完成",
                "held": False,
                "archive_only": False,
                "title": "测试高清视频",
                "media": {"video": 1, "photo": 0, "document": 0},
                "size_bytes": 100 * 1024 * 1024,
                "confirmed_messages": 1,
                "progress": None,
                "archive": {
                    "state": "committed",
                    "state_label": "已备份",
                    "stored": 1,
                    "objects": 1,
                    "path": "/2026-12-01/001",
                    "retryable": False,
                    "error": None,
                    "progress": None,
                },
            },
        ]
        idx = [0]

        class FakeControl:
            async def job(self, job_id: str):
                del job_id
                snap = stages[min(idx[0], len(stages) - 1)]
                idx[0] += 1
                return snap

        sent: list[str] = []
        edited: list[str] = []

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, buttons, link_preview
                sent.append(text)
                return SimpleNamespace(id=900)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del chat_id, msg_id, buttons, link_preview
                edited.append(text)

        tracker = LiveJobTracker(
            FakeClient(),
            FakeControl(),
            poll_interval=0.05,
            min_edit_interval=0.05,
        )
        await tracker.track_jobs(42, ["job-1"])
        # Wait briefly for poller to reach terminal stage and auto-stop
        for _ in range(30):
            if 42 not in tracker._sessions:
                break
            await asyncio.sleep(0.05)
        await tracker.stop()

        self.assertEqual(len(sent), 1)
        self.assertIn("下载中 45%", sent[0])
        self.assertTrue(any("上传频道中 70%" in t and "上传网盘中 50%" in t for t in edited))
        self.assertIn("全部完成", edited[-1])
        self.assertIn("服务器本地缓存已清空", edited[-1])

    async def test_douyin_live_download_and_upload_progress_edits_card(self) -> None:
        analysis = DouyinAnalysis(
            aweme_id="7412345678901234567",
            source_url="https://v.douyin.com/test/",
            kind="video",
            title="海边日落",
            author="小阮",
            duration_seconds=30.0,
            width=1080,
            height=1920,
            size_bytes=10 * 1024 * 1024,
            video_url="https://cdn.example/play/clean.mp4",
        )

        class FakeResolver:
            async def analyze(self, text_or_url: str):
                del text_or_url
                return analysis

            async def download_video(self, item, target_dir: Path, *, progress_callback=None):
                target_dir.mkdir(parents=True, exist_ok=True)
                dest = target_dir / item.safe_filename()
                dest.write_bytes(b"0" * 1024)
                if progress_callback:
                    progress_callback(5 * 1024 * 1024, 10 * 1024 * 1024)
                    progress_callback(10 * 1024 * 1024, 10 * 1024 * 1024)
                return dest

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, text, buttons, link_preview
                return SimpleNamespace(id=701)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del chat_id, msg_id, text, buttons, link_preview

            async def send_file(
                self,
                chat_id,
                file,
                *,
                caption=None,
                supports_streaming=False,
                attributes=None,
                progress_callback=None,
            ):
                del chat_id, file, caption, supports_streaming, attributes
                if progress_callback:
                    progress_callback(512, 1024)
                    progress_callback(1024, 1024)

        edits: list[str] = []

        class FakeEvent:
            async def answer(self, text=""):
                del text

            async def edit(self, text, buttons=None, link_preview=False):
                del buttons, link_preview
                edits.append(text)

        with tempfile.TemporaryDirectory() as tmp:
            ui = BotDouyinUI(FakeClient(), FakeResolver(), temp_root=Path(tmp))
            await ui.analyze_and_reply(42, "https://v.douyin.com/test/")
            token = next(iter(ui._entries))
            _toast, final_view = await ui.handle_action(42, 42, ["dl", token], FakeEvent())
            self.assertTrue(any("下载无水印原片 100%" in text for text in edits))
            self.assertTrue(any("上传回传给你" in text for text in edits))
            assert final_view is not None
            self.assertIn("服务器临时缓存已清空", final_view[0])

    async def test_bot_ui_renders_live_progress_in_home_jobs_and_detail(self) -> None:
        sample_job = {
            "id": "j-live",
            "number": 88,
            "state": "publishing",
            "state_label": "发布中",
            "held": False,
            "archive_only": False,
            "title": "实测视频",
            "media": {"video": 1, "photo": 0, "document": 0},
            "size_bytes": 50 * 1024 * 1024,
            "confirmed_messages": 0,
            "items": [],
            "progress": {
                "phase": "publishing",
                "current": 25 * 1024 * 1024,
                "total": 50 * 1024 * 1024,
                "item_index": 0,
                "item_total": 1,
                "detail_code": "uploading",
            },
            "archive": {
                "state": "uploading",
                "state_label": "上传中",
                "stored": 0,
                "objects": 1,
                "path": "/2026-12-01/001",
                "retryable": False,
                "error": None,
                "progress": {
                    "phase": "archiving",
                    "current": 10 * 1024 * 1024,
                    "total": 50 * 1024 * 1024,
                    "item_index": 0,
                    "item_total": 1,
                    "detail_code": "uploading",
                },
            },
        }
        self.assertEqual(compact_job_status(sample_job), "⬆️ 上传频道 50% · ☁️ 上传网盘 20%")

        class FakeControl:
            archive_enabled = True

            async def status(self):
                return {
                    "queue_paused": False,
                    "jobs": {"publishing": 1, "succeeded": 5},
                    "actionable_failures": 0,
                    "active_jobs": [sample_job],
                    "archive": {"enabled": True, "root": "/tv", "states": {"committed": 5}},
                    "cache": {"bytes_used": 0, "eligible_jobs": 0},
                    "disk_free_bytes": 10 * 1024**3,
                    "destination": "@chan",
                }

            async def jobs(self, fkey, page, page_size=6):
                del fkey, page, page_size
                return {"page": 0, "pages": 1, "total": 1, "items": [sample_job]}

            async def job(self, jid):
                del jid
                return sample_job

        router = BotUIRouter(SimpleNamespace(), FakeControl(), allowed_users=(42,))
        home_text, _ = await router.render_home(42, 42)
        self.assertIn("⬆️ 上传频道 50%", home_text)
        self.assertIn("☁️ 上传网盘 20%", home_text)

        jobs_text, _ = await router.render_jobs("running", 0)
        self.assertIn("⬆️ 上传频道 50% · ☁️ 上传网盘 20%", jobs_text)

        detail_text, _ = await router.render_job_detail("j-live")
        self.assertIn("上传频道中 50%", detail_text)
        self.assertIn("上传网盘中 20%", detail_text)


if __name__ == "__main__":
    unittest.main()
