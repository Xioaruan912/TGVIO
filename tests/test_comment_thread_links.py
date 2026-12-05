from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo

from tgvio.adapters.telegram.intake_manual import IntakeManualMixin
from tgvio.adapters.telegram.media_downloader import TelethonMediaDownloader
from tgvio.adapters.telegram.user_source import UserSourceReader
from tgvio.application.intake import IncomingMedia
from tgvio.domain.job import MediaItem, MediaKind


def _video_msg(msg_id: int, chat_id: int, *, sender_id: int = -1005905968414, grouped_id: int | None = None, caption: str = ""):
    return SimpleNamespace(
        id=msg_id,
        chat_id=chat_id,
        sender_id=sender_id,
        post=(sender_id < 0),
        date=datetime(2026, 12, 4, 14, 7, 0, tzinfo=timezone.utc),
        message=caption,
        grouped_id=grouped_id,
        photo=None,
        video=None,
        video_note=None,
        audio=None,
        voice=None,
        sticker=None,
        gif=None,
        document=SimpleNamespace(
            id=8000 + msg_id,
            mime_type="video/mp4",
            attributes=[DocumentAttributeVideo(720, 1280, 15), DocumentAttributeFilename(f"v{msg_id}.mp4")],
        ),
        media=SimpleNamespace(spoiler=False),
        file=SimpleNamespace(size=1024, name=f"v{msg_id}.mp4", ext=".mp4", mime_type="video/mp4"),
    )


def _photo_msg(msg_id: int, chat_id: int, *, sender_id: int = 12345, caption: str = "", replies=None, post: bool = False):
    return SimpleNamespace(
        id=msg_id,
        chat_id=chat_id,
        sender_id=sender_id,
        post=post,
        replies=replies,
        date=datetime(2026, 12, 4, 14, 0, 0, tzinfo=timezone.utc),
        message=caption,
        grouped_id=None,
        photo=SimpleNamespace(id=9000 + msg_id, sizes=[]),
        video=None,
        video_note=None,
        audio=None,
        voice=None,
        sticker=None,
        gif=None,
        document=None,
        media=SimpleNamespace(spoiler=False),
        file=SimpleNamespace(size=512, name=f"p{msg_id}.jpg", ext=".jpg", mime_type="image/jpeg"),
    )


class _CommentClient:
    def __init__(self, *, post_msg, replies: list, direct_discussion_fails: bool = False) -> None:
        self._post_msg = post_msg
        self._replies = list(replies)
        self._direct_discussion_fails = direct_discussion_fails

    async def get_entity(self, ref):
        return SimpleNamespace(id=2629604510, username=str(ref).lstrip("@"))

    async def get_messages(self, entity, ids=None):
        if ids == getattr(self._post_msg, "id", None) and not self._direct_discussion_fails:
            return self._post_msg
        if self._direct_discussion_fails and entity == -1005905968414:
            return None
        if entity == -1005905968414:
            return next((m for m in self._replies if m.id == ids), None)
        return self._post_msg if ids == getattr(self._post_msg, "id", None) else None

    async def iter_messages(self, entity, **kwargs):
        del entity
        reply_to = kwargs.get("reply_to")
        if reply_to == getattr(self._post_msg, "id", None):
            min_id = int(kwargs.get("min_id") or 0)
            max_id = int(kwargs.get("max_id") or 10**9)
            for m in self._replies:
                if min_id < m.id < max_id:
                    yield m


class _DummyManualHost(IntakeManualMixin):
    def __init__(self) -> None:
        self._manual_collections = {}
        self._manual_ack_tasks = set()
        self._unbegun_notice_at = {}
        self._quick_media_batches = {}
        self._quick_thread_batches = {}
        self._repository = None
        self._settings = SimpleNamespace(batch_max_items=100, archive_enabled=True)
        self._client = None
        self._ui = None
        self._log = SimpleNamespace(warning=lambda *a, **kw: None, info=lambda *a, **kw: None)
        self.scheduled = []

    async def _safe_send(self, chat_id: int, text: str, *, buttons=None):
        del chat_id, text, buttons
        return None

    async def _accept_and_schedule(self, chat_id, owner_id, media, *, policy_extra=None, **_kwargs):
        self.scheduled.append((chat_id, owner_id, list(media), policy_extra))
        return (len(media), 0)


class CommentThreadLinksTests(unittest.IsolatedAsyncioTestCase):
    async def test_comment_link_resolves_target_and_full_admin_thread_videos(self) -> None:
        post_msg = SimpleNamespace(
            id=921,
            chat_id=-1002629604510,
            post=True,
            message="精选合集合集名",
            photo=None,
            video=None,
            video_note=None,
            audio=None,
            voice=None,
            sticker=None,
            gif=None,
            document=None,
            media=None,
            file=None,
            replies=SimpleNamespace(comments=True, replies=6),
        )
        replies = [
            _video_msg(195, -1005905968414, sender_id=-1005905968414),
            _video_msg(196, -1005905968414, sender_id=-1005905968414),
            _video_msg(197, -1005905968414, sender_id=-1005905968414),
            _photo_msg(198, -1005905968414, sender_id=998877, caption="路人表情包"),
            _video_msg(199, -1005905968414, sender_id=-1005905968414),
        ]
        reader = UserSourceReader(_CommentClient(post_msg=post_msg, replies=replies))

        bundle = await reader.resolve_link_bundle("https://t.me/zhyseseb/921?comment=197")
        self.assertEqual([i.source_message_id for i in bundle.media], [197])
        self.assertEqual(bundle.media[0].caption, "精选合集合集名")
        self.assertEqual(bundle.media[0].metadata.get("discussion_origin_chat"), "@zhyseseb")
        self.assertEqual(bundle.media[0].metadata.get("discussion_origin_post"), 921)

        self.assertEqual([i.source_message_id for i in bundle.thread_media], [195, 196, 197, 199])
        self.assertEqual(bundle.thread_media[0].caption, "精选合集合集名")

    async def test_main_post_without_media_falls_back_to_comment_videos_and_with_cover_offers_thread(self) -> None:
        replies = [
            _video_msg(195, -1005905968414, sender_id=-1005905968414),
            _video_msg(197, -1005905968414, sender_id=-1005905968414),
        ]
        # Case A: main post has no media (text-only) -> media directly contains comment videos
        text_post = SimpleNamespace(
            id=921, chat_id=-1002629604510, post=True, message="文字主帖",
            photo=None, video=None, video_note=None, audio=None, voice=None,
            sticker=None, gif=None, document=None, media=None, file=None,
            replies=SimpleNamespace(comments=True, replies=2),
        )
        r1 = UserSourceReader(_CommentClient(post_msg=text_post, replies=replies))
        b1 = await r1.resolve_link_bundle("https://t.me/zhyseseb/921")
        self.assertEqual([i.source_message_id for i in b1.media], [195, 197])
        self.assertEqual(b1.thread_media, [])

        # Case B: main post has cover photo -> media has cover, thread_media has comment videos
        cover_post = _photo_msg(
            921, -1002629604510, sender_id=-1002629604510, caption="封面主帖", post=True,
            replies=SimpleNamespace(comments=True, replies=2),
        )
        r2 = UserSourceReader(_CommentClient(post_msg=cover_post, replies=replies))
        b2 = await r2.resolve_link_bundle("https://t.me/zhyseseb/921")
        self.assertEqual([i.source_message_id for i in b2.media], [921])
        self.assertEqual([i.source_message_id for i in b2.thread_media], [195, 197])

    async def test_downloader_falls_back_to_reply_to_when_direct_discussion_peer_fails(self) -> None:
        post_msg = SimpleNamespace(id=921, chat_id=-1002629604510, message="")
        target_msg = _video_msg(197, -1005905968414)
        client = _CommentClient(post_msg=post_msg, replies=[target_msg], direct_discussion_fails=True)

        async def _download_media(msg, file=None, progress_callback=None):
            del progress_callback
            Path(file).write_bytes(b"x" * 1024)
            return file

        client.download_media = _download_media
        dl = TelethonMediaDownloader(client, download_workers=1)
        item = MediaItem(
            index=0,
            kind=MediaKind.VIDEO,
            source="telegram:-1005905968414:197",
            size_bytes=1024,
            source_chat_id=-1005905968414,
            source_message_id=197,
            metadata={"discussion_origin_chat": "@zhyseseb", "discussion_origin_post": 921},
        )
        with tempfile.TemporaryDirectory() as tmp:
            done = await dl.download(item, Path(tmp))
            self.assertTrue(Path(done.local_path).is_file())
            self.assertEqual(done.size_bytes, 1024)

    async def test_quick_media_tarc_and_tcol_use_full_thread_batch(self) -> None:
        host = _DummyManualHost()
        single = [IncomingMedia(kind=MediaKind.VIDEO, source="telegram:-1005905968414:197", source_chat_id=-1005905968414, source_message_id=197)]
        thread = [
            IncomingMedia(kind=MediaKind.VIDEO, source="telegram:-1005905968414:195", source_chat_id=-1005905968414, source_message_id=195),
            IncomingMedia(kind=MediaKind.VIDEO, source="telegram:-1005905968414:197", source_chat_id=-1005905968414, source_message_id=197),
        ]
        host._quick_media_batches["tok1"] = (9999999999.0, 100, 200, single)
        host._quick_thread_batches["tok1"] = thread
        toast, _view = await host.handle_quick_media_action(100, 200, "tarc", "tok1")
        self.assertEqual(toast, "已提交任务")
        self.assertEqual(len(host.scheduled), 1)
        self.assertEqual([m.source_message_id for m in host.scheduled[0][2]], [195, 197])
        self.assertEqual(host.scheduled[0][3], {"archive_only": True})

        host._quick_media_batches["tok2"] = (9999999999.0, 100, 200, single)
        host._quick_thread_batches["tok2"] = thread
        toast2, _view2 = await host.handle_quick_media_action(100, 200, "tcol", "tok2")
        self.assertEqual(toast2, "已加入收集草稿")
        self.assertEqual([m.source_message_id for m in host._manual_collections[(100, 200)].media], [195, 197])
