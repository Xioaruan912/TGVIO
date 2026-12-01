from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from tgvio.adapters.douyin_resolver import DouyinMediaDownloader
from tgvio.adapters.telegram.bot_ui import BotUIRouter
from tgvio.adapters.telegram.bot_ui_douyin import BotDouyinUI, analysis_to_incoming_media
from tgvio.domain.douyin import (
    DouyinAnalysis,
    extract_aweme_id,
    extract_douyin_url,
    parse_router_data,
    strip_watermark_url,
)
from tgvio.domain.job import MediaItem, MediaKind


class DouyinDomainTests(unittest.TestCase):
    def test_extracts_douyin_url_from_messy_share_copy_and_aweme_ids(self) -> None:
        share = "7.12 复制打开抖音，看看【作者的作品】今天拍的风景 https://v.douyin.com/iY8AbCdE/ 复制此链接，打开Dou音搜索！"
        self.assertEqual(extract_douyin_url(share), "https://v.douyin.com/iY8AbCdE/")
        self.assertEqual(extract_aweme_id("https://www.douyin.com/video/7412345678901234567"), "7412345678901234567")
        self.assertEqual(extract_aweme_id("https://www.iesdouyin.com/share/note/7412345678901234567/?region=CN"), "7412345678901234567")
        self.assertEqual(extract_aweme_id("https://www.douyin.com/jingxuan?modal_id=7412345678901234567"), "7412345678901234567")
        self.assertEqual(
            strip_watermark_url("http://aweme.snssdk.com/aweme/v1/playwm/?video_id=abc&ratio=1080p"),
            "https://aweme.snssdk.com/aweme/v1/play/?video_id=abc&ratio=1080p",
        )

    def test_parses_router_data_for_video_and_strips_watermark(self) -> None:
        router = {
            "loaderData": {
                "video_(id)/page": {
                    "videoInfoRes": {
                        "item_list": [
                            {
                                "aweme_id": "7412345678901234567",
                                "desc": "高山日出延时摄影 #风景",
                                "author": {"nickname": "旅行日记"},
                                "statistics": {"digg_count": 15200, "comment_count": 321, "share_count": 888},
                                "video": {
                                    "duration": 42000,
                                    "width": 1080,
                                    "height": 1920,
                                    "play_addr": {
                                        "data_size": 18_400_000,
                                        "url_list": [
                                            "https://aweme.snssdk.com/aweme/v1/playwm/?video_id=v01&ratio=1080p"
                                        ],
                                    },
                                    "cover": {"url_list": ["https://p3.douyinpic.com/cover.jpg"]},
                                },
                            }
                        ]
                    }
                }
            }
        }
        html = f"<html><script>window._ROUTER_DATA = {json.dumps(router)}</script></html>"
        parsed = parse_router_data(html, source_url="https://v.douyin.com/test/")
        assert parsed is not None
        self.assertEqual(parsed.kind, "video")
        self.assertEqual(parsed.aweme_id, "7412345678901234567")
        self.assertEqual(parsed.author, "旅行日记")
        self.assertEqual(parsed.duration_seconds, 42.0)
        self.assertEqual((parsed.width, parsed.height), (1080, 1920))
        self.assertEqual(parsed.size_bytes, 18_400_000)
        self.assertIn("/play/", parsed.video_url)
        self.assertNotIn("playwm", parsed.video_url)
        self.assertTrue(parsed.safe_filename().endswith(".mp4"))

    def test_parses_router_data_for_image_note(self) -> None:
        router = {
            "loaderData": {
                "note_(id)/page": {
                    "videoInfoRes": {
                        "item_list": [
                            {
                                "aweme_id": "7499999999999999999",
                                "aweme_type": 68,
                                "desc": "秋日图集",
                                "author": {"nickname": "摄影师"},
                                "images": [
                                    {"url_list": ["https://cdn.example/1.webp", "https://cdn.example/1.jpeg"]},
                                    {"url_list": ["https://cdn.example/2.jpeg"]},
                                ],
                            }
                        ]
                    }
                }
            }
        }
        html = f"<html><script>window._ROUTER_DATA = {json.dumps(router)}</script></html>"
        parsed = parse_router_data(html)
        assert parsed is not None
        self.assertEqual(parsed.kind, "images")
        self.assertEqual(parsed.image_urls, ("https://cdn.example/1.jpeg", "https://cdn.example/2.jpeg"))


class FakeDouyinResolver:
    def __init__(self, analysis: DouyinAnalysis) -> None:
        self.analysis = analysis

    async def analyze(self, text_or_url: str) -> DouyinAnalysis:
        del text_or_url
        return self.analysis

    async def download_video(self, analysis: DouyinAnalysis, target_dir: Path, **kwargs) -> Path:
        del kwargs
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / analysis.safe_filename()
        dest.write_bytes(b"watermark-free-mp4-bytes")
        return dest


class DouyinBotFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_analyze_download_returns_video_and_purges_temp_dir(self) -> None:
        analysis = DouyinAnalysis(
            aweme_id="7412345678901234567",
            source_url="https://v.douyin.com/test/",
            kind="video",
            title="海边日落",
            author="小阮",
            duration_seconds=30.0,
            width=1080,
            height=1920,
            size_bytes=24,
            video_url="https://cdn.example/play/clean.mp4",
            likes=12000,
        )
        sent_messages: list[tuple] = []
        edited_messages: list[tuple] = []
        sent_files: list[tuple] = []

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del link_preview
                sent_messages.append((chat_id, text, buttons))
                return SimpleNamespace(id=501)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del link_preview
                edited_messages.append((chat_id, msg_id, text, buttons))

            async def send_file(self, chat_id, file, *, caption=None, supports_streaming=False, attributes=None):
                # File must exist on disk while uploading to Telegram
                self.file_existed_during_send = Path(file).is_file()
                sent_files.append((chat_id, file, caption, supports_streaming, attributes))

        enqueued: list[tuple] = []

        async def fake_enqueue(chat_id, owner_id, media, label, archive_only):
            enqueued.append((chat_id, owner_id, media, label, archive_only))
            return (len(media), 0)

        with tempfile.TemporaryDirectory() as tmp:
            temp_root = Path(tmp)
            client = FakeClient()
            ui = BotDouyinUI(
                client,
                FakeDouyinResolver(analysis),
                temp_root=temp_root,
                archive_enabled=True,
                on_enqueue=fake_enqueue,
            )
            result = await ui.analyze_and_reply(42, "复制打开抖音 https://v.douyin.com/test/")
            self.assertEqual(result, analysis)
            self.assertEqual(len(edited_messages), 1)
            card_text, buttons = edited_messages[0][2], edited_messages[0][3]
            self.assertIn("海边日落", card_text)
            self.assertIn("@小阮", card_text)
            # Check all callback payloads <= 64 bytes
            dl_cb = buttons[0][0].data.decode()
            for row in buttons:
                for btn in row:
                    self.assertLessEqual(len(btn.data), 64)
            token = dl_cb.split(":")[-1]

            class FakeEvent:
                def __init__(self) -> None:
                    self.answers: list[str] = []
                    self.edits: list[str] = []

                async def answer(self, text: str = "", *, alert: bool = False):
                    del alert
                    self.answers.append(text)

                async def edit(self, text: str, *, buttons=None, link_preview=False):
                    del buttons, link_preview
                    self.edits.append(text)

            ev = FakeEvent()
            _toast, final_view = await ui.handle_action(42, 42, ["dl", token], ev)
            self.assertTrue(client.file_existed_during_send)
            self.assertEqual(len(sent_files), 1)
            self.assertTrue(sent_files[0][3])  # supports_streaming=True
            # Temp directory must be completely purged immediately after Telegram send!
            self.assertEqual(list(temp_root.iterdir()), [])
            assert final_view is not None
            self.assertIn("服务器临时缓存已清空", final_view[0])

            # Enqueue to WebDAV-only works cleanly
            toast_arc, _view_arc = await ui.handle_action(42, 42, ["arc", token], ev)
            self.assertIn("仅存网盘", toast_arc)
            self.assertEqual(len(enqueued), 1)
            self.assertTrue(enqueued[0][4])

            # DouyinMediaDownloader route populates local_path cleanly
            downloader = DouyinMediaDownloader(FakeDouyinResolver(analysis))
            incoming = analysis_to_incoming_media(analysis)[0]
            item = MediaItem(
                index=0,
                kind=MediaKind.VIDEO,
                source=incoming.source,
                caption=incoming.caption,
                metadata=incoming.metadata,
            )
            dl_dir = temp_root / "job-1"
            downloaded = await downloader.download(item, dl_dir)
            self.assertTrue(Path(downloaded.local_path).is_file())
            self.assertEqual(downloaded.size_bytes, 24)
            self.assertTrue(downloaded.metadata["download_complete"])


if __name__ == "__main__":
    unittest.main()
