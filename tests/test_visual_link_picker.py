from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest

from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo

from tgvio.adapters.telegram.bot_ui_links import BotLinkInspectUI
from tgvio.adapters.telegram.bot_ui_pick import BotPickUI
from tgvio.adapters.telegram.user_source import UserSourceReader
from tgvio.domain.telegram_links import extract_telegram_channel, normalize_chat_input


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
            return f"ok:{len(media)}:{mode}"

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
        self.assertEqual(view[0], "ok:1:arc")
