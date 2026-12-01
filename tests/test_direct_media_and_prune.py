from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

from telethon.tl import functions, types

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import prune_releases  # noqa: E402
from tgvio.adapters.telegram.bot_ui_douyin import BotDouyinUI  # noqa: E402
from tgvio.adapters.telegram.uploads import BoundedTelegramUploader  # noqa: E402
from tgvio.domain.direct_media import (  # noqa: E402
    DirectMediaAnalysis,
    detect_direct_media_url,
    parse_xhs_initial_state,
)


class DirectMediaDomainTests(unittest.TestCase):
    def test_detects_all_supported_platforms_and_ignores_telegram_links(self) -> None:
        cases = [
            ("复制打开抖音 https://v.douyin.com/abc123/", "douyin"),
            ("78 小红书笔记 http://xhslink.com/a/xyz999", "xiaohongshu"),
            ("【好看视频】 https://b23.tv/BV1xx411c7mD", "bilibili"),
            ("https://x.com/user/status/1234567890", "x"),
            ("https://vt.tiktok.com/ZSY123456/", "tiktok"),
            ("https://www.instagram.com/reel/CxYz123/", "instagram"),
            ("https://youtu.be/dQw4w9WgXcQ", "youtube"),
            ("快手分享 https://v.kuaishou.com/abcDEF", "kuaishou"),
        ]
        for text, expected in cases:
            detected = detect_direct_media_url(text)
            self.assertIsNotNone(detected, msg=text)
            assert detected is not None
            self.assertEqual(detected[0], expected)

        self.assertIsNone(detect_direct_media_url("https://t.me/c/123456/78"))
        self.assertIsNone(detect_direct_media_url("https://example.com/file.mp4"))

    def test_parses_xiaohongshu_video_and_image_notes_with_js_undefined(self) -> None:
        video_state = {
            "note": {
                "noteDetailMap": {
                    "n1": {
                        "note": {
                            "noteId": "66aa11bb",
                            "title": "川西雪山",
                            "desc": "实拍日照金山",
                            "user": {"nickname": "旅拍菌"},
                            "interactInfo": {"likedCount": "1.2万", "commentCount": "88"},
                            "video": {
                                "media": {
                                    "stream": {
                                        "h264": [
                                            {
                                                "masterUrl": "http://sns-video.xhscdn.com/clean.mp4",
                                                "width": 1080,
                                                "height": 1920,
                                                "duration": 24000,
                                            }
                                        ]
                                    }
                                }
                            },
                            "imageList": [{"urlDefault": "https://sns-img.xhscdn.com/cover.jpg"}],
                        }
                    }
                }
            }
        }
        raw_html = (
            "<script>window.__INITIAL_STATE__="
            + json.dumps(video_state, ensure_ascii=False)[:-1]
            + ',"extra":undefined}</script>'
        )
        parsed = parse_xhs_initial_state(raw_html, source_url="https://xhslink.com/a/123")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.platform, "xiaohongshu")
        self.assertEqual(parsed.kind, "video")
        self.assertEqual(parsed.video_url, "https://sns-video.xhscdn.com/clean.mp4")
        self.assertEqual(parsed.likes, 12000)
        self.assertEqual(parsed.duration_seconds, 24.0)

        img_state = {
            "note": {
                "noteDetailMap": {
                    "n2": {
                        "note": {
                            "noteId": "66cc22dd",
                            "title": "咖啡店打卡",
                            "user": {"nickname": "小阮"},
                            "imageList": [
                                {"urlDefault": "http://sns-img.xhscdn.com/1.jpg"},
                                {"infoList": [{"url": "https://sns-img.xhscdn.com/2.jpg"}]},
                            ],
                        }
                    }
                }
            }
        }
        img_html = f"<script>window.__INITIAL_STATE__={json.dumps(img_state, ensure_ascii=False)}</script>"
        parsed_img = parse_xhs_initial_state(img_html)
        self.assertIsNotNone(parsed_img)
        assert parsed_img is not None
        self.assertEqual(parsed_img.kind, "images")
        self.assertEqual(
            parsed_img.image_urls,
            ("https://sns-img.xhscdn.com/1.jpg", "https://sns-img.xhscdn.com/2.jpg"),
        )


class AcceleratedDirectUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_large_video_uses_concurrent_uploader_and_purges_temp_dir(self) -> None:
        analysis = DirectMediaAnalysis(
            platform="bilibili",
            media_id="BV1xx411c7mD",
            source_url="https://www.bilibili.com/video/BV1xx411c7mD",
            kind="video",
            title="4K 航拍演示",
            author="UP主",
            duration_seconds=60.0,
            width=1920,
            height=1080,
            size_bytes=700 * 1024,
            download_mode="ytdlp",
        )
        part_requests: list[object] = []
        sent_media: list[object] = []
        edits: list[str] = []

        class FakeClient:
            async def __call__(self, request):
                if isinstance(request, (functions.upload.SaveFilePartRequest, functions.upload.SaveBigFilePartRequest)):
                    part_requests.append(request)
                    return True
                raise AssertionError(f"unexpected request {request!r}")

            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, text, buttons, link_preview
                return SimpleNamespace(id=301)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del chat_id, msg_id, text, buttons, link_preview

            async def upload_file(self, file, **kwargs):
                del file, kwargs
                return types.InputFile(id=1, parts=1, name="thumb.jpg", md5_checksum="00")

            async def send_file(self, chat_id, file, **kwargs):
                del chat_id, kwargs
                sent_media.append(file)

        class FakeResolver:
            async def analyze(self, text_or_url: str):
                del text_or_url
                return analysis

            async def download_video(self, item, target_dir: Path, *, progress_callback=None):
                target_dir.mkdir(parents=True, exist_ok=True)
                dest = target_dir / item.safe_filename()
                dest.write_bytes(b"v" * (700 * 1024))
                if progress_callback:
                    progress_callback(700 * 1024, 700 * 1024)
                return dest

        class FakeEvent:
            async def answer(self, text=""):
                del text

            async def edit(self, text, buttons=None, link_preview=False):
                del buttons, link_preview
                edits.append(text)

        with tempfile.TemporaryDirectory() as tmp:
            temp_root = Path(tmp)
            client = FakeClient()
            uploader = BoundedTelegramUploader(client, per_file_workers=4, global_workers=4, part_size_kb=256)
            ui = BotDouyinUI(client, FakeResolver(), temp_root=temp_root, uploader=uploader)
            await ui.analyze_and_reply(42, "https://b23.tv/BV1xx411c7mD")
            token = next(iter(ui._entries))
            card_text, buttons = ui.render_card(token, analysis)
            self.assertIn("📺 B站 无水印解析", card_text)
            for row in buttons:
                for btn in row:
                    self.assertNotIn(b":arc:", btn.data)
                    self.assertNotIn(b":pub:", btn.data)

            _toast, final_view = await ui.handle_action(42, 42, ["dl", token], FakeEvent())
            self.assertGreaterEqual(len(part_requests), 3)
            self.assertEqual(len(sent_media), 1)
            self.assertIsInstance(sent_media[0], types.InputMediaUploadedDocument)
            self.assertTrue(any("并发加速回传中" in text for text in edits))
            assert final_view is not None
            self.assertIn("服务器临时缓存已清空", final_view[0])
            self.assertEqual(list(temp_root.iterdir()), [])


class ReleasePrunerTests(unittest.TestCase):
    def test_plan_prune_protects_live_previous_and_unrelated_images(self) -> None:
        releases = [
            "r2-91-aaaaaaa-20261201T093000Z",
            "r2-90-803491d-20261201T082226Z",
            "r2-89-d537a5e-20261201T080120Z",
            "r2-88-1f6d104-20261201T075302Z",
            "r2-87-c9a6486-20261201T073919Z",
            "not-a-release-folder",
        ]
        images = [
            prune_releases.DockerImageRow("tgvio-release", "r2-91-aaaaaaa-20261201T093000Z", "sha256:live"),
            prune_releases.DockerImageRow("tgvio-test", "r2-91-aaaaaaa-20261201T093000Z", "sha256:test91"),
            prune_releases.DockerImageRow("tgvio-rollback-pre", "r2-91-aaaaaaa-20261201T093000Z", "sha256:prev90"),
            prune_releases.DockerImageRow("tgvio-release", "r2-90-803491d-20261201T082226Z", "sha256:prev90"),
            prune_releases.DockerImageRow("tgvio-rollback-pre", "r2-90-803491d-20261201T082226Z", "sha256:old89"),
            prune_releases.DockerImageRow("tgvio-release", "r2-89-d537a5e-20261201T080120Z", "sha256:old89"),
            prune_releases.DockerImageRow("tgvio-release", "r2-88-1f6d104-20261201T075302Z", "sha256:old88"),
            prune_releases.DockerImageRow("tgvio-test", "r2-88-1f6d104-20261201T075302Z", "sha256:test88"),
            prune_releases.DockerImageRow("ze-reader", "cloud", "sha256:zereader"),
            prune_releases.DockerImageRow("vaultwarden/server", "latest", "sha256:vw"),
        ]
        plan = prune_releases.plan_prune(
            releases,
            images,
            keep=3,
            protected_releases={"r2-91-aaaaaaa-20261201T093000Z", "r2-90-803491d-20261201T082226Z"},
            protected_image_refs={"tgvio-rollback-pre:r2-91-aaaaaaa-20261201T093000Z"},
            running_image_id="sha256:live",
        )
        self.assertEqual(
            set(plan.kept_releases),
            {
                "r2-91-aaaaaaa-20261201T093000Z",
                "r2-90-803491d-20261201T082226Z",
                "r2-89-d537a5e-20261201T080120Z",
            },
        )
        self.assertEqual(
            set(plan.remove_releases),
            {"r2-88-1f6d104-20261201T075302Z", "r2-87-c9a6486-20261201T073919Z"},
        )
        self.assertIn("tgvio-test:r2-91-aaaaaaa-20261201T093000Z", plan.remove_image_refs)
        self.assertIn("tgvio-test:r2-88-1f6d104-20261201T075302Z", plan.remove_image_refs)
        self.assertIn("tgvio-release:r2-88-1f6d104-20261201T075302Z", plan.remove_image_refs)
        self.assertIn("tgvio-rollback-pre:r2-90-803491d-20261201T082226Z", plan.remove_image_refs)
        # Protected active / rollback / unrelated images must NEVER appear in removals
        self.assertNotIn("tgvio-release:r2-91-aaaaaaa-20261201T093000Z", plan.remove_image_refs)
        self.assertNotIn("tgvio-rollback-pre:r2-91-aaaaaaa-20261201T093000Z", plan.remove_image_refs)
        self.assertNotIn("ze-reader:cloud", plan.remove_image_refs)
        self.assertNotIn("vaultwarden/server:latest", plan.remove_image_refs)

    def test_intake_runtime_module_split_stays_well_under_line_budget(self) -> None:
        runtime_lines = (ROOT / "src/tgvio/adapters/telegram/intake_runtime.py").read_text(encoding="utf-8").count("\n") + 1
        manual_lines = (ROOT / "src/tgvio/adapters/telegram/intake_manual.py").read_text(encoding="utf-8").count("\n") + 1
        self.assertLess(runtime_lines, 700)
        self.assertLess(manual_lines, 500)


if __name__ == "__main__":
    unittest.main()
