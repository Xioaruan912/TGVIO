from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from tgvio.adapters.telegram.media_classify import (
    classify_message_media,
    extract_dimensions,
    extract_duration,
    extract_filename,
)
from tgvio.adapters.telegram.user_source import UserSourceReader
from tgvio.application.archive_executor import ArchiveExecutor
from tgvio.application.archive_planner import (
    ARCHIVE_LAYOUT_VERSION_CLEAN,
    ArchivePlanner,
    file_sha256,
)
from tgvio.domain.archive import (
    ArchiveCapabilities,
    ArchivePackageState,
    ArchiveRemoteStat,
    ArchiveStoreReceipt,
)
from tgvio.domain.job import Job, MediaItem, MediaKind
from tgvio.domain.telegram_links import extract_telegram_links, parse_telegram_link
from tgvio.infrastructure.sqlite import SQLiteJobRepository


class DocumentAttributeVideo:
    def __init__(self, w: int, h: int, duration: float) -> None:
        self.w = w
        self.h = h
        self.duration = duration


class DocumentAttributeFilename:
    def __init__(self, file_name: str) -> None:
        self.file_name = file_name


class DocumentAttributeSticker:
    pass


class DocumentAttributeAnimated:
    pass


class RestrictedVideoRecognitionTests(unittest.IsolatedAsyncioTestCase):
    def test_classifies_document_disguised_videos_and_filters_stickers_gifs(self) -> None:
        # Raw MKV sent as document without message.video
        mkv_doc = SimpleNamespace(
            photo=None,
            video=None,
            video_note=None,
            audio=None,
            voice=None,
            sticker=None,
            gif=None,
            document=SimpleNamespace(
                mime_type="application/octet-stream",
                attributes=[
                    DocumentAttributeFilename("movie_1080p.mkv"),
                    DocumentAttributeVideo(1920, 1080, 325.5),
                ],
            ),
            file=SimpleNamespace(name=None, ext=".mkv", size=120_000_000, mime_type="application/octet-stream"),
        )
        self.assertEqual(classify_message_media(mkv_doc), MediaKind.VIDEO)
        self.assertEqual(extract_dimensions(mkv_doc), (1920, 1080))
        self.assertEqual(extract_duration(mkv_doc), 325.5)
        self.assertEqual(extract_filename(mkv_doc), "movie_1080p.mkv")

        # Sticker and GIF are excluded
        sticker_msg = SimpleNamespace(
            photo=None, video=None, video_note=None, audio=None, voice=None,
            sticker=None, gif=None,
            document=SimpleNamespace(mime_type="image/webp", attributes=[DocumentAttributeSticker()]),
            file=None,
        )
        gif_msg = SimpleNamespace(
            photo=None, video=None, video_note=None, audio=None, voice=None,
            sticker=None, gif=None,
            document=SimpleNamespace(mime_type="video/mp4", attributes=[DocumentAttributeAnimated()]),
            file=None,
        )
        self.assertIsNone(classify_message_media(sticker_msg))
        self.assertIsNone(classify_message_media(gif_msg))

    def test_telegram_links_forum_topics_comments_privatepost_and_ranges(self) -> None:
        topic = parse_telegram_link("https://t.me/c/1234567890/5/987")
        self.assertEqual((topic.chat, topic.message_id), (-1001234567890, 987))

        pub_topic = parse_telegram_link("https://t.me/my_channel/12/456")
        self.assertEqual((pub_topic.chat, pub_topic.message_id), ("@my_channel", 456))

        comment = parse_telegram_link("https://t.me/c/1234567890/100?comment=222")
        self.assertEqual((comment.chat, comment.message_id, comment.comment_id), (-1001234567890, 100, 222))

        comment_range = extract_telegram_links("https://t.me/zhyseseb/921?comment=195-199")
        self.assertEqual(
            [(l.chat, l.message_id, l.comment_id) for l in comment_range],
            [("@zhyseseb", 921, cid) for cid in range(195, 200)],
        )

        multi_comments = extract_telegram_links(
            "https://t.me/zhyseseb/921?comment=197\nhttps://t.me/zhyseseb/921?comment=199"
        )
        self.assertEqual(
            [(l.chat, l.message_id, l.comment_id) for l in multi_comments],
            [("@zhyseseb", 921, 197), ("@zhyseseb", 921, 199)],
        )

        deep = parse_telegram_link("tg://privatepost?channel=1234567890&post=77")
        self.assertEqual((deep.chat, deep.message_id), (-1001234567890, 77))

        batch = extract_telegram_links("批量抓：\nhttps://t.me/c/1234567890/10-12\nhttps://t.me/c/1234567890/20")
        self.assertEqual([(l.chat, l.message_id) for l in batch], [
            (-1001234567890, 10),
            (-1001234567890, 11),
            (-1001234567890, 12),
            (-1001234567890, 20),
        ])

    async def test_entity_warmup_videos_only_scan_and_adjacent_caption_recovery(self) -> None:
        t0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
        messages = [
            SimpleNamespace(
                id=202, chat_id=-100999, date=t0 + timedelta(seconds=3), message="", grouped_id=None,
                photo=None, video=None, video_note=None, audio=None, voice=None, sticker=None, gif=None,
                document=SimpleNamespace(
                    id=5001, mime_type="video/x-matroska",
                    attributes=[DocumentAttributeVideo(1280, 720, 90), DocumentAttributeFilename("secret.mkv")],
                ),
                media=SimpleNamespace(spoiler=False),
                file=SimpleNamespace(size=55_000_000, name="secret.mkv", ext=".mkv", mime_type="video/x-matroska"),
            ),
            SimpleNamespace(
                id=201, chat_id=-100999, date=t0, message="紧邻的视频标题说明", grouped_id=None,
                photo=None, video=None, video_note=None, audio=None, voice=None, sticker=None, gif=None,
                document=None, media=None, file=None,
            ),
            SimpleNamespace(
                id=200, chat_id=-100999, date=t0 - timedelta(seconds=60), message="普通照片", grouped_id=None,
                photo=SimpleNamespace(id=6001, sizes=[]), video=None, video_note=None, audio=None, voice=None,
                sticker=None, gif=None, document=None, media=SimpleNamespace(spoiler=False),
                file=SimpleNamespace(size=200_000, name="p.jpg", ext=".jpg", mime_type="image/jpeg"),
            ),
        ]

        class ColdClient:
            def __init__(self) -> None:
                self.warmed = False

            async def get_dialogs(self, limit: int = 500):
                del limit
                self.warmed = True
                return []

            async def get_entity(self, ref):
                if not self.warmed:
                    raise ValueError("cold entity cache")
                return SimpleNamespace(id=999, title="禁转测试", noforwards=True)

            async def iter_messages(self, chat_id: int, limit: int = 400):
                del chat_id, limit
                for m in messages:
                    yield m

            async def get_messages(self, entity, ids=None):
                del entity
                for m in messages:
                    if m.id == ids:
                        return m
                return None

        client = ColdClient()
        reader = UserSourceReader(client, allowed_chats=["-100999"])
        items = await reader.resolve_link("https://t.me/c/999/202")
        self.assertTrue(client.warmed)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kind, MediaKind.VIDEO)
        self.assertEqual(items[0].name, "secret.mkv")

        vids, has_more = await reader.list_recent_media(-100999, videos_only=True)
        self.assertFalse(has_more)
        self.assertEqual(len(vids), 1)
        self.assertEqual(vids[0].caption, "紧邻的视频标题说明")
        self.assertEqual(vids[0].width, 1280)
        self.assertEqual(vids[0].duration_seconds, 90.0)


class CleanWebDavLayoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_clean_layout_uploads_media_only_without_manifest_or_complete_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video_file = root / "sample_video.mp4"
            video_file.write_bytes(b"video-bytes-1234567890")
            digest = file_sha256(video_file)

            job = Job(
                id="job-clean-001",
                owner_id=42,
                destination="@dest",
                created_at="2026-12-01T06:00:00Z",
                policy={"source_label": "@SecretChannel"},
                items=(
                    MediaItem(
                        index=0,
                        kind=MediaKind.VIDEO,
                        source="telegram:-1001:10",
                        name="高清原片.mp4",
                        local_path=str(video_file),
                        size_bytes=video_file.stat().st_size,
                        sha256=digest,
                    ),
                ),
            )
            planner = ArchivePlanner(remote_root="TGVIO", layout="clean")
            plan = planner.plan(job, day="2026-12-01", day_seq=1)
            self.assertEqual(plan.package.layout_version, ARCHIVE_LAYOUT_VERSION_CLEAN)
            self.assertEqual(plan.package.remote_path, "TGVIO/2026-12-01/01_SecretChannel")
            self.assertEqual([o.remote_relpath for o in plan.package.objects], ["高清原片.mp4"])
            self.assertNotIn("manifest.json", planner.render_tree(plan))

            # Execute against in-memory fake WebDAV transport
            stored_files: dict[str, int] = {}
            put_bytes_paths: list[str] = []

            class FakeTransport:
                async def probe(self):
                    return ArchiveCapabilities(
                        supports_propfind=True,
                        supports_mkcol=True,
                        supports_put=True,
                        supports_move=True,
                        supports_get=True,
                    )

                async def ensure_collection(self, path: str) -> None:
                    del path

                async def stat(self, path: str) -> ArchiveRemoteStat:
                    if path in stored_files:
                        return ArchiveRemoteStat(exists=True, size_bytes=stored_files[path])
                    return ArchiveRemoteStat(exists=False)

                async def put_file(self, local: Path, remote: str, expected_size: int, *, expected_sha256=None) -> ArchiveStoreReceipt:
                    del local
                    stored_files[remote] = expected_size
                    return ArchiveStoreReceipt(remote_path=remote, size_bytes=expected_size, verification_method="put_ack")

                async def put_bytes(self, data: bytes, remote: str, *, content_type: str = "") -> ArchiveStoreReceipt:
                    del content_type
                    put_bytes_paths.append(remote)
                    stored_files[remote] = len(data)
                    return ArchiveStoreReceipt(remote_path=remote, size_bytes=len(data), verification_method="size")

                async def get_bytes(self, remote: str, *, max_bytes: int = 4096):
                    del remote, max_bytes
                    return None

                async def move_collection(self, src: str, dst: str) -> None:
                    prefix = f"{src}/"
                    moved = {
                        f"{dst}/{k[len(prefix):]}": v
                        for k, v in list(stored_files.items())
                        if k.startswith(prefix)
                    }
                    for k in [k for k in stored_files if k.startswith(prefix)]:
                        stored_files.pop(k)
                    stored_files.update(moved)

            repo = SQLiteJobRepository(root / "state.sqlite3")
            await repo.open()
            try:
                await repo.create(job)
                pkg = await repo.save_archive_plan(plan)
                executor = ArchiveExecutor(repo, FakeTransport())
                committed = await executor.execute(pkg)
                self.assertEqual(committed.state, ArchivePackageState.COMMITTED)
                self.assertEqual(put_bytes_paths, [])  # NO manifest.json or _COMPLETE.json!
                self.assertEqual(
                    stored_files,
                    {"TGVIO/2026-12-01/01_SecretChannel/高清原片.mp4": video_file.stat().st_size},
                )
            finally:
                await repo.close()


if __name__ == "__main__":
    unittest.main()
