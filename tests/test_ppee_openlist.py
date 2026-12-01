from __future__ import annotations

import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tgvio.adapters.openlist_client import (
    OfflineSubmitResult,
    OpenListApiError,
    Share115Item,
    Share115Peek,
    hash_openlist_password,
    translate_openlist_error,
)
from tgvio.adapters.telegram.bot_ui import BotUIRouter
from tgvio.adapters.telegram.bot_ui_openlist import BotOpenListUI
from tgvio.config import Settings
from tgvio.domain.ppee_links import (
    has_ppee_cloud_links,
    is_adult_content,
    parse_115_share_links,
    parse_adult_code,
    parse_magnets,
    recommend_target_library,
    suggest_cinema_folder,
)


class PPEELinkParserTests(unittest.TestCase):
    def test_parses_115_shares_with_passwords_and_multiple_links_without_crosstalk(self) -> None:
        text = (
            "庆余年第二季 4K\n"
            "https://115cdn.com/s/sw3abc12345#Ab12\n"
            "三体全集 https://115.com/s/sw9xyz67890 提取码：9k8m\n"
            "公开分享 https://anxia.com/s/sw0pub00001\n"
        )
        shares = parse_115_share_links(text)
        self.assertEqual(len(shares), 3)
        self.assertEqual(shares[0].code, "sw3abc12345")
        self.assertEqual(shares[0].password, "ab12")
        self.assertEqual(shares[0].canonical_url, "https://115cdn.com/s/sw3abc12345?password=ab12")
        self.assertEqual(shares[1].code, "sw9xyz67890")
        self.assertEqual(shares[1].password, "9k8m")
        self.assertEqual(shares[2].code, "sw0pub00001")
        self.assertEqual(shares[2].password, "")

    def test_parses_adult_codes_and_avoids_false_positives_on_regular_movies(self) -> None:
        code1, tags1 = parse_adult_code("[4K] SSIS-816-C 中文字幕 破解")
        self.assertEqual(code1, "SSIS-816")
        self.assertIn("中字", tags1)
        self.assertIn("破解", tags1)
        self.assertIn("4K", tags1)

        code2, _tags2 = parse_adult_code("FC2-PPV-4512345 无码流出")
        self.assertEqual(code2, "FC2-PPV-4512345")

        code3, _tags3 = parse_adult_code("200GANA-2981.mp4")
        self.assertEqual(code3, "200GANA-2981")

        # Regular movies & codecs must NOT trigger adult classification
        regular_code, _ = parse_adult_code("Dune.Part.Two.2024.2160p.WEB-DL.H265.HDR-Group")
        self.assertEqual(regular_code, "")
        self.assertFalse(is_adult_content("庆余年.S02E01.2160p.WEB-DL.H265.AAC"))

    def test_parses_and_ranks_magnets_for_adult_and_cinema(self) -> None:
        adult_text = (
            "SSIS-816 中字无码破解 6.2 GB\n"
            "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=SSIS-816-UC+%E4%B8%AD%E5%AD%97\n"
            "magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01&dn=SSIS-816+raw\n"
        )
        mags = parse_magnets(adult_text)
        self.assertEqual(len(mags), 2)
        self.assertTrue(mags[0].is_adult)
        self.assertEqual(mags[0].adult_code, "SSIS-816")
        self.assertIn("中字", mags[0].tags)
        self.assertEqual(recommend_target_library([mags[0].title]), "adult")
        self.assertTrue(has_ppee_cloud_links(adult_text))

        cinema_text = (
            "magnet:?xt=urn:btih:1111111111111111111111111111111111111111"
            "&dn=Oppenheimer.2023.2160p.BluRay.REMUX.%E4%B8%AD%E5%AD%97&xl=53687091200"
        )
        cmags = parse_magnets(cinema_text)
        self.assertEqual(len(cmags), 1)
        self.assertFalse(cmags[0].is_adult)
        self.assertEqual(recommend_target_library([cmags[0].title]), "cinema")
        self.assertIn("4K", cmags[0].tags)
        self.assertIn("中字", cmags[0].tags)
        self.assertEqual(suggest_cinema_folder("foo/bar:baz*2024"), "foo bar baz 2024")
        self.assertEqual(suggest_cinema_folder("0123456789abcdef0123456789abcdef01234567"), "")

    def test_config_auto_derives_openlist_paths_from_webdav_settings(self) -> None:
        env = {
            "API_ID": "12345",
            "API_HASH": "hash",
            "BOT_TOKEN": "123:tok",
            "DEST_CHANNEL": "@chan",
            "ALLOWED_USERS": "42",
            "TGVIO_ARCHIVE_ENABLED": "true",
            "TGVIO_ARCHIVE_WEBDAV_URL": "http://199.47.242.40:5244/dav/",
            "TGVIO_ARCHIVE_WEBDAV_USER": "admin",
            "TGVIO_ARCHIVE_WEBDAV_PASSWORD": "secret",
            "TGVIO_ARCHIVE_REMOTE_ROOT": "115/Yello/短视频",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = Settings.from_env()
        self.assertTrue(cfg.openlist_enabled)
        self.assertEqual(cfg.openlist_url, "http://199.47.242.40:5244")
        self.assertEqual(cfg.openlist_user, "admin")
        self.assertEqual(cfg.openlist_cinema_path, "/115/影视库")
        self.assertEqual(cfg.openlist_adult_path, "/115/Yello/长视频")
        self.assertNotIn("secret", repr(cfg))
        self.assertEqual(len(hash_openlist_password("secret")), 64)
        msg, already = translate_openlist_error("10008 任务已存在", code=500)
        self.assertTrue(already)
        self.assertIn("任务已存在", msg)


class BotOpenListUITests(unittest.IsolatedAsyncioTestCase):
    async def test_115_share_peek_pick_and_save_into_cinema_and_adult(self) -> None:
        calls: list[tuple] = []

        class FakeOpenList:
            cinema_path = "/115/影视库"
            adult_path = "/115/Yello/长视频"
            shorts_path = "/115/Yello/短视频"

            def path_for(self, key: str) -> str:
                return self.adult_path if key == "adult" else self.cinema_path

            def label_for(self, key: str) -> str:
                return "🔞 Yello/长视频" if key == "adult" else "🎬 影视库"

            async def peek_115_share(self, link: str, *, path: str | None = None, dir_id: str = ""):
                calls.append(("peek", link, dir_id))
                if dir_id == "d1":
                    return Share115Peek(
                        code="sw123",
                        password="abcd",
                        title="庆余年",
                        count=1,
                        items=(Share115Item("ep1", "S02E01.mkv", False, 2 * 1024**3),),
                    )
                return Share115Peek(
                    code="sw123",
                    password="abcd",
                    title="庆余年合集",
                    count=2,
                    items=(
                        Share115Item("d1", "第二季", True, 0),
                        Share115Item("f2", "特别篇.mkv", False, 1024**3),
                    ),
                )

            async def save_115_share(self, link: str, *, path: str, ids: list[str], dir_id: str = ""):
                calls.append(("save", link, path, list(ids), dir_id))
                return len(ids)

        edits: list[tuple] = []

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, text, buttons, link_preview
                return SimpleNamespace(id=501)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del chat_id, msg_id, link_preview
                edits.append((text, buttons))

        class FakeEvent:
            async def answer(self, text=""):
                del text

            async def edit(self, text, buttons=None, link_preview=False):
                del link_preview
                edits.append((text, buttons))

        ui = BotOpenListUI(FakeClient(), FakeOpenList())
        handled = await ui.handle_cloud_links(42, "https://115cdn.com/s/sw123#abcd")
        self.assertTrue(handled)
        token = next(iter(ui._shares))
        card_text, buttons = edits[-1]
        self.assertIn("庆余年合集", card_text)
        self.assertIn("/115/影视库", card_text)
        for row in buttons:
            for btn in row:
                self.assertLessEqual(len(btn.data), 64)

        # Open file picker, step into folder d1, select item 0, and save into 影视库
        await ui.handle_action(42, 42, ["s", "pk", token], FakeEvent())
        await ui.handle_action(42, 42, ["s", "cd", token, "0"], FakeEvent())
        await ui.handle_action(42, 42, ["s", "t", token, "0"], FakeEvent())
        _toast, view, answered = await ui.handle_action(42, 42, ["s", "ss", token, "c"], FakeEvent())
        self.assertTrue(answered)
        assert view is not None
        self.assertIn("已秒存 1 项到 `/115/影视库`", view[0])
        self.assertEqual(calls[-1], ("save", "https://115cdn.com/s/sw123?password=abcd", "/115/影视库", ["ep1"], "d1"))

    async def test_adult_magnet_handles_10008_with_one_tap_clean_and_retry(self) -> None:
        attempts = [0]
        cleaned = [0]

        class FakeOpenList:
            cinema_path = "/115/影视库"
            adult_path = "/115/Yello/长视频"
            shorts_path = "/115/Yello/短视频"

            def path_for(self, key: str) -> str:
                return self.adult_path if key == "adult" else self.cinema_path

            def label_for(self, key: str) -> str:
                return "🔞 Yello/长视频" if key == "adult" else "🎬 影视库"

            async def submit_offline(self, path, urls, *, create_folder_name="", mark_organize=False):
                attempts[0] += 1
                if attempts[0] == 1:
                    raise OpenListApiError("115 提示「任务已存在」", code=500, already_exists=True)
                return OfflineSubmitResult(
                    target_path=path,
                    tool="115 Cloud",
                    submitted=len(urls),
                    shares=0,
                    folder_created=create_folder_name,
                    marked_organize=mark_organize,
                )

            async def clean_115_offline(self, *, all_tasks=False):
                del all_tasks
                cleaned[0] += 1
                return {"removed": 3, "kept": 0, "drives": 1}

            async def stats(self):
                return {"space": {"free_bytes": 5 * 1024**4, "total_bytes": 10 * 1024**4}, "state": {}}

            async def organize_recent(self):
                return {"active": [], "items": []}

        sent: list[tuple] = []

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, link_preview
                sent.append((text, buttons))
                return SimpleNamespace(id=601)

        class FakeEvent:
            async def answer(self, text=""):
                del text

            async def edit(self, text, buttons=None, link_preview=False):
                del text, buttons, link_preview

        ol = FakeOpenList()
        ui = BotOpenListUI(FakeClient(), ol)
        mag = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=SSIS-999-C"
        handled = await ui.handle_cloud_links(42, mag)
        self.assertTrue(handled)
        self.assertIn("成人磁力解析", sent[-1][0])
        self.assertIn("SSIS-999", sent[-1][0])
        self.assertIn("/115/Yello/长视频", sent[-1][0])
        token = next(iter(ui._magnets))

        # First submit hits 10008 -> offers clean-and-retry button
        _t1, view1, _a1 = await ui.handle_action(42, 42, ["m", "go", token, "a"], FakeEvent())
        assert view1 is not None
        self.assertTrue(any(b"ui:ol:m:cl:" in btn.data for row in view1[1] for btn in row))

        # Tap clean-and-retry -> cleans 115 offline history and succeeds
        _t2, view2, _a2 = await ui.handle_action(42, 42, ["m", "cl", token, "a"], FakeEvent())
        assert view2 is not None
        self.assertEqual(cleaned[0], 1)
        self.assertIn("已提交 1 条离线（115 Cloud）", view2[0])
        self.assertIn("/115/Yello/长视频", view2[0])

        # Verify Home Control Center integrates PPEEopenlist status & button
        class FakeControl:
            archive_enabled = True

            async def status(self):
                return {
                    "queue_paused": False,
                    "jobs": {"succeeded": 10},
                    "actionable_failures": 0,
                    "active_jobs": [],
                    "archive": {"enabled": True, "root": "115/Yello/短视频", "states": {"committed": 10}},
                    "cache": {"bytes_used": 0, "eligible_jobs": 0},
                    "disk_free_bytes": 50 * 1024**3,
                    "destination": "@chan",
                }

        router = BotUIRouter(FakeClient(), FakeControl(), allowed_users=(42,), openlist=ui)
        home_text, home_btns = await router.render_home(42, 42)
        self.assertIn("PPEEopenlist 助手", home_text)
        self.assertIn("115 正常", home_text)
        for row in home_btns:
            for btn in row:
                self.assertLessEqual(len(btn.data), 64)


if __name__ == "__main__":
    unittest.main()
