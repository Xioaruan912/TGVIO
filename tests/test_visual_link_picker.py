from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest

from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo

from tgvio.adapters.telegram.bot_ui_links import BotLinkInspectUI
from tgvio.adapters.telegram.bot_ui_pick import BotPickUI
from tgvio.adapters.telegram.user_source import UserSourceReader
from tgvio.adapters.telegram.user_source_threads import InspectableMediaItem, LinkInspectionResult, LinkOutcome
from tgvio.application.intake import IncomingMedia
from tgvio.application.link_drafts import LinkSubmitResult
from tgvio.domain.job import MediaKind
from tgvio.domain.telegram_links import TelegramLink, extract_telegram_channel, normalize_chat_input


def _vid(msg_id: int, chat_id: int, *, sender_id: int = -1005905968414, duration: int = 90, size: int = 10_485_760):
    return SimpleNamespace(
        id=msg_id,
        chat_id=chat_id,
        sender_id=sender_id,
        post=(sender_id < 0),
        date=datetime(2026, 12, 4, 14, 7, 0, tzinfo=timezone.utc),
        message="",
        grouped_id=None,
        photo=None,
        video=None,
        video_note=None,
        audio=None,
        voice=None,
        sticker=None,
        gif=None,
        document=SimpleNamespace(
            id=7000 + msg_id,
            mime_type="video/mp4",
            thumbs=[SimpleNamespace(type="m")],
            attributes=[DocumentAttributeVideo(720, 1280, duration), DocumentAttributeFilename(f"v{msg_id}.mp4")],
        ),
        media=SimpleNamespace(spoiler=False),
        file=SimpleNamespace(size=size, name=f"v{msg_id}.mp4", ext=".mp4", mime_type="video/mp4"),
    )


class _MultiPostCommentClient:
    def __init__(self) -> None:
        self.posts = {
            921: SimpleNamespace(
                id=921, chat_id=-1002629604510, post=True, message="帖子921标题",
                photo=None, video=None, video_note=None, audio=None, voice=None,
                sticker=None, gif=None, document=None, media=None, file=None,
                replies=SimpleNamespace(comments=True, replies=2),
            ),
            920: SimpleNamespace(
                id=920, chat_id=-1002629604510, post=True, message="帖子920封面",
                photo=SimpleNamespace(id=5001, sizes=[]), video=None, video_note=None, audio=None, voice=None,
                sticker=None, gif=None, document=None, media=SimpleNamespace(spoiler=False),
                file=SimpleNamespace(size=2048, name="cover920.jpg", ext=".jpg", mime_type="image/jpeg"),
                replies=SimpleNamespace(comments=True, replies=3),
            ),
        }
        self.threads = {
            921: [
                _vid(196, -1005905968414, duration=65),
                _vid(197, -1005905968414, duration=120),
            ],
            920: [
                _vid(182, -1005905968414, duration=45),
                _vid(184, -1005905968414, duration=210),
                _vid(185, -1005905968414, sender_id=123456),  # human reply ignored
            ],
        }

    async def get_entity(self, ref):
        del ref
        return SimpleNamespace(id=2629604510, title="涩涩测试频道", username="zhyseseb", noforwards=True)

    async def get_messages(self, entity, ids=None):
        del entity
        return self.posts.get(ids)

    async def iter_messages(self, entity, **kwargs):
        del entity
        reply_to = kwargs.get("reply_to")
        if reply_to is not None:
            for m in self.threads.get(int(reply_to), []):
                yield m
            return
        for pid in sorted(self.posts, reverse=True):
            yield self.posts[pid]

    async def download_media(self, msg, file=None, thumb=None):
        del msg, thumb
        Path(file).write_bytes(b"\xff\xd8\xff\xd9")
        return file


class VisualLinkPickerTests(unittest.IsolatedAsyncioTestCase):
    def test_channel_url_extraction_and_normalization(self) -> None:
        self.assertEqual(extract_telegram_channel("https://t.me/zhyseseb"), "@zhyseseb")
        self.assertEqual(extract_telegram_channel("https://t.me/s/zhyseseb"), "@zhyseseb")
        self.assertIsNone(extract_telegram_channel("https://t.me/zhyseseb/920?comment=184"))
        self.assertIsNone(extract_telegram_channel("https://t.me/+AbCdEfG"))
        self.assertEqual(normalize_chat_input("https://t.me/zhyseseb/920?comment=184"), "@zhyseseb")
        self.assertEqual(normalize_chat_input("https://t.me/zhyseseb"), "@zhyseseb")

    async def test_inspect_multiple_comment_links_and_channel_comment_enrichment(self) -> None:
        client = _MultiPostCommentClient()
        reader = UserSourceReader(client, allowed_chats=["@zhyseseb"])
        await reader.prepare()

        res = await reader.inspect_links(
            "https://t.me/zhyseseb/921?comment=197\nhttps://t.me/zhyseseb/920?comment=184"
        )
        self.assertEqual([it.media.source_message_id for it in res.items], [196, 197, 182, 184])
        self.assertEqual([it.media.source_message_id for it in res.items if it.directly_targeted], [197, 184])
        self.assertTrue(res.has_thread_expansion)
        self.assertEqual(res.channels, [("涩涩测试频道", "@zhyseseb")])

        # Whole-channel listing enriches comment-backed posts with comment video stats
        page, has_more = await reader.list_recent_media(-1002629604510, videos_only=True)
        self.assertFalse(has_more)
        self.assertEqual([(p.message_id, p.video_count, p.comment_count) for p in page], [(921, 2, 2), (920, 2, 3)])
        captured = await reader.capture_at(-1002629604510, 920)
        self.assertEqual([c.source_message_id for c in captured], [182, 184])

    async def test_visual_batch_reports_missing_error_and_deferred_posts(self) -> None:
        class Source(_MultiPostCommentClient):
            async def get_messages(self, entity, ids=None):
                if ids == 925:
                    raise TimeoutError("synthetic provider timeout")
                if ids == 928:
                    return _vid(ids, -1002629604510)
                return await super().get_messages(entity, ids=ids)

        reader = UserSourceReader(Source(), allowed_chats=["@zhyseseb"])
        await reader.prepare()
        links = "\n".join(f"https://t.me/zhyseseb/{post}" for post in range(920, 930))
        result = await reader.inspect_links(links)
        self.assertEqual(
            [(entry.link.message_id, entry.status) for entry in result.outcomes],
            [(920, "resolved"), (921, "resolved"), (922, "no_media"), (923, "no_media"),
             (924, "no_media"), (925, "error"), (926, "no_media"), (927, "no_media"),
             (928, "deferred"), (929, "deferred")],
        )
        more = await reader.inspect_references(
            [entry.link for entry in result.outcomes if entry.status == "deferred"],
        )
        self.assertEqual(
            [(entry.link.message_id, entry.status) for entry in more.outcomes],
            [(928, "resolved"), (929, "no_media")],
        )

    async def test_bot_link_inspect_ui_toggle_preview_and_submit(self) -> None:
        client = _MultiPostCommentClient()
        reader = UserSourceReader(client, allowed_chats=["@zhyseseb"])
        await reader.prepare()
        res = await reader.inspect_links("https://t.me/zhyseseb/920?comment=184")

        sent_files = []
        deleted_ids = []

        class _FakeBotClient:
            async def send_message(self, chat_id, text, **_kw):
                return SimpleNamespace(id=10, chat_id=chat_id, text=text)

            async def edit_message(self, chat_id, msg_id, text, **_kw):
                return SimpleNamespace(id=msg_id, chat_id=chat_id, text=text)

            async def send_file(self, chat_id, files, caption=""):
                sent_files.append((chat_id, files, caption))
                return [SimpleNamespace(id=501), SimpleNamespace(id=502)]

            async def delete_messages(self, chat_id, ids):
                deleted_ids.append((chat_id, list(ids)))

        class _FakeSource:
            active = True

            async def inspect_links(self, text):
                return res

            async def fetch_inspectable_thumb(self, item, target_dir, idx):
                return await reader.fetch_inspectable_thumb(item, target_dir, idx)

            async def ensure_chat_and_index(self, ref):
                del ref
                return 0

        submitted = []

        async def _on_submit(chat_id, sender_id, media, mode):
            submitted.append((chat_id, sender_id, [m.source_message_id for m in media], mode))
            return LinkSubmitResult(len(media), 0)

        bot_client = _FakeBotClient()
        src = _FakeSource()
        pick = BotPickUI(src, archive_enabled=True)  # type: ignore[arg-type]
        ui = BotLinkInspectUI(bot_client, src, pick, archive_enabled=True)  # type: ignore[arg-type]
        ui.bind_submit_handler(_on_submit)

        session = ui._create_session(100, 200, res)
        tok = session.token
        # Initially only directly targeted (#184 -> index 1) is checked
        self.assertEqual(session.selected, {1})

        class _FakeEvent:
            def __init__(self) -> None:
                self.answers = []

            async def answer(self, text="", **_kw):
                self.answers.append(text)

        ev = _FakeEvent()
        # Select all -> {0, 1}
        toast, _view, _ans = await ui.handle_action(100, 200, ["all", tok], ev)
        self.assertIn("2", toast)
        # Toggle index 0 off -> {1}
        await ui.handle_action(100, 200, ["t", tok, "0"], ev)
        self.assertEqual(session.selected, {1})
        # Preview thumbnails
        _t, _v, ans = await ui.handle_action(100, 200, ["pre", tok], ev)
        self.assertTrue(ans)
        self.assertEqual(len(sent_files), 1)
        # Submit archive -> cleans up preview messages & calls submit_handler
        _t, view, ans = await ui.handle_action(100, 200, ["go", tok, "arc"], ev)
        self.assertTrue(ans)
        self.assertEqual(deleted_ids, [(100, [501, 502])])
        self.assertEqual(submitted, [(100, 200, [184], "arc")])
        self.assertIn("已加入网盘队列 1 项", view[0])


class VisualLinkDurabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import tempfile

        from tgvio.infrastructure.sqlite import SQLiteJobRepository

        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.db = Path(self.root.name) / "draft.sqlite"
        self.repo = SQLiteJobRepository(self.db)
        await self.repo.open()
        self.addAsyncCleanup(self.repo.close)
        self.calls = []
        self.sent = []
        self.scheduled = []

        def clip(i):
            return InspectableMediaItem(
                media=IncomingMedia(
                    kind=MediaKind.VIDEO, source=f"telegram:-1001337:{i}", caption=f"Demo {i}",
                    source_chat_id=-1001337, source_message_id=i,
                    metadata={"source_type": "user_source", "user_source": True, "cookie": "private-sentinel"},
                ),
                post_id=i, comment_id=None, directly_targeted=True,
                origin_chat_ref="@sample_channel", origin_title="课程", label=f"#{i}",
                duration_seconds=20, width=320, height=240,
            )

        self.clip = clip

        class Bot:
            async def send_message(_self, chat_id, text, **options):
                self.sent.append((chat_id, text, options.get("buttons")))
                return SimpleNamespace(id=45)

            async def edit_message(_self, chat_id, _msg, text, **options):
                self.sent.append((chat_id, text, options.get("buttons")))

        self.client = Bot()

    def make_runtime(self, source, *, max_items=1):
        from tgvio.adapters.telegram.bot_ui import BotUIRouter
        from tgvio.adapters.telegram.intake_runtime import TelethonIntakeRuntime
        from tgvio.application.intake import IntakeService

        settings = SimpleNamespace(
            worker_concurrency=1, batch_max_items=max_items, allowed_users=(42, 43),
            destination="@approved_destination", archive_enabled=True,
        )
        runtime = TelethonIntakeRuntime(self.client, settings, IntakeService(self.repo), SimpleNamespace(repository=self.repo))
        runtime.schedule = lambda job: self.scheduled.append(job.id)
        runtime._source_reader = source
        router = BotUIRouter(self.client, SimpleNamespace(archive_enabled=True), allowed_users=(42, 43), source=source)
        runtime.attach_ui(router)
        return runtime, router

    async def message(self, runtime, text, *, chat=70, owner=42):
        from telethon import events

        event = SimpleNamespace(
            chat_id=chat, sender_id=owner, raw_text=text,
            message=SimpleNamespace(id=15, raw_text=text, media=None, photo=None, video=None, document=None),
        )
        try:
            await runtime._on_message(event)
        except events.StopPropagation:
            pass

    async def tap(self, router, command, *, chat=70, owner=42):
        from telethon import events

        answers, edits = [], []

        async def answer(text="", **_):
            answers.append(text)

        async def edit(text, **options):
            edits.append((text, options.get("buttons")))

        event = SimpleNamespace(chat_id=chat, sender_id=owner, data=command, answer=answer, edit=edit)
        try:
            await router._on_callback(event)
        except events.StopPropagation:
            pass
        return answers, edits

    @staticmethod
    def button(buttons, prefix):
        return next(btn.data for row in buttons for btn in row if btn.data.startswith(prefix))

    async def test_restart_restores_owner_scoped_selection_partial_submit_and_safe_retry(self):
        import asyncio
        from unittest.mock import patch

        class Source:
            active = True
            awaiting = None

            async def inspect_links(_self, _):
                return LinkInspectionResult(
                    [self.clip(i) for i in (11, 12, 13)], [("课程", "@sample_channel")], False,
                )

        runtime, router = self.make_runtime(Source())
        await self.message(runtime, "https://t.me/sample_channel/11 https://t.me/sample_channel/12?secret=do-not-store")
        buttons = self.sent[-1][2]
        trigger = self.button(buttons, b"ui:lk:go:")
        token = trigger.decode().split(":")[3]
        self.assertLessEqual(len(trigger), 64)
        _answers, selected = await self.tap(router, f"ui:lk:t:{token}:2".encode())  # Do not select item 13.
        trigger = self.button(selected[-1][1], b"ui:lk:go:")
        raw = await self.repo.get_link_draft(token, 70, 42, now=1)
        self.assertNotIn("private-sentinel", raw)
        self.assertNotIn("do-not-store", raw)
        self.assertIsNone(await self.repo.get_link_draft(token, 71, 42, now=1))
        self.assertIsNone(await self.repo.get_link_draft(token, 70, 43, now=1))
        self.assertIsNone(await self.repo.get_link_draft(token, 70, 42, now=10**12))

        # Restart both adapter and storage connection; the original callback
        # remains usable solely by the same chat and owner.
        await self.repo.close()
        await self.repo.open()
        runtime, router = self.make_runtime(Source())
        for scope in ({"owner": 43}, {"chat": 71}, {"owner": 999}):
            answers, edits = await self.tap(router, trigger, **scope)
            self.assertTrue(answers)
            self.assertFalse(edits)
        await self.message(runtime, "/linkdraft")
        self.assertIn("已选 **2**", self.sent[-1][1])

        entered, release = asyncio.Event(), asyncio.Event()
        orig_create = self.repo.create_with_intake_events
        call_count = 0

        async def blocked_second(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                entered.set()
                await release.wait()
                raise OSError("synthetic intake failure")
            return await orig_create(*args, **kwargs)

        with patch.object(self.repo, "create_with_intake_events", side_effect=blocked_second):
            working = asyncio.create_task(self.tap(router, trigger))
            await asyncio.wait_for(entered.wait(), timeout=2)
            answers, edits = await self.tap(router, trigger)
            self.assertIn("正在处理", answers[0])
            self.assertFalse(edits)
            release.set()
            _answers, edits = await working
        self.assertIn("已加入网盘队列 1 项", edits[-1][0])
        self.assertIn("#1", edits[-1][0])
        self.assertIn("还有 1 项未确认", edits[-1][0])
        self.assertEqual(call_count, 2)

        _runtime, router = self.make_runtime(Source())
        retry = self.button(edits[-1][1], b"ui:lk:go:")
        old, _edits = await self.tap(router, trigger)
        self.assertIn("勾选项已更新", old[0])
        _answers, edits = await self.tap(router, retry)
        self.assertIn("已加入网盘队列 1 项", edits[-1][0])
        self.assertEqual(len(self.scheduled), 2)
        jobs = await self.repo.list_recent(owner_id=42)
        self.assertEqual(sorted(job.items[0].source_message_id for job in jobs), [11, 12])
        self.assertTrue(all(job.policy["archive_only"] for job in jobs))
        await self.tap(router, trigger)
        self.assertEqual(len(await self.repo.list_recent(owner_id=42)), 2)

    async def test_lost_draft_receipt_after_enqueue_does_not_enqueue_twice(self):
        from unittest.mock import patch

        class Source:
            active = True
            awaiting = None

            async def inspect_links(_self, _):
                return LinkInspectionResult([self.clip(8)], [], False)

        runtime, router = self.make_runtime(Source())
        await self.message(runtime, "https://t.me/sample_channel/8")
        trigger = self.button(self.sent[-1][2], b"ui:lk:go:")
        with patch.object(self.repo, "put_link_draft", side_effect=OSError("cannot save draft")):
            _answers, edits = await self.tap(router, trigger)
        self.assertIn("草稿回执未更新", edits[-1][0])
        self.assertEqual(len(self.scheduled), 1)
        _runtime, router = self.make_runtime(Source())
        _answers, edits = await self.tap(router, trigger)
        self.assertIn("加入网盘队列 0 项 · 已有记录 1 项", edits[-1][0])
        self.assertEqual(len(self.scheduled), 1)

    async def test_continue_and_retry_target_disjoint_references_and_keep_selection(self):
        class Source:
            active = True
            awaiting = None

            async def inspect_links(_self, _):
                refs = [
                    LinkOutcome(TelegramLink("@sample_channel", idx), status)
                    for idx, status in [(11, "resolved"), (12, "no_media"), (13, "error"), (14, "deferred")]
                ]
                return LinkInspectionResult([self.clip(11)], [], False, refs)

            async def inspect_references(_self, refs):
                self.calls.append([ref.message_id for ref in refs])
                return LinkInspectionResult(
                    [self.clip(ref.message_id) for ref in refs],
                    [], False, [LinkOutcome(ref, "resolved") for ref in refs],
                )

        runtime, router = self.make_runtime(Source())
        await self.message(runtime, "https://t.me/sample_channel/11")
        buttons = self.sent[-1][2]
        more = self.button(buttons, b"ui:lk:more:")
        retry = self.button(buttons, b"ui:lk:retry:")
        clear = self.button(buttons, b"ui:lk:clr:")
        await self.tap(router, clear)
        _answers, edits = await self.tap(router, retry)
        self.assertIn("无媒体 1 · 失败 0 · 待继续 1", edits[-1][0])
        _answers, edits = await self.tap(router, more)
        self.assertIn("共识别 **3** 个媒体 · 已选 **2**", edits[-1][0])
        self.assertEqual(self.calls, [[13], [14]])
        self.assertEqual(len(self.scheduled), 0)
