from __future__ import annotations

import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tgvio.adapters.adult_search import (
    AdultMagnetResult,
    AdultSearchReport,
    _extract_raw_rows_from_knaben,
    _extract_raw_rows_from_nyaa_rss,
    merge_and_rank_adult_rows,
)
from tgvio.adapters.openlist_client import (
    OfflineSubmitResult,
    OpenListApiError,
    Share115Item,
    Share115Peek,
    classify_openlist_error,
    hash_openlist_password,
    translate_openlist_error,
)
from tgvio.adapters.telegram.bot_ui import BTN_FIND, BotUIRouter, reply_keyboard
from tgvio.adapters.telegram.bot_ui_openlist import BotOpenListUI
from tgvio.adapters.telegram.intake_runtime import TelethonIntakeRuntime
from tgvio.config import Settings
from tgvio.domain.ppee_links import (
    extract_share_password_reply,
    extract_title_query_hint,
    has_ppee_cloud_links,
    is_adult_content,
    is_standalone_adult_query,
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
        self.assertEqual(shares[0].password, "Ab12")
        self.assertEqual(shares[0].canonical_url, "https://115cdn.com/s/sw3abc12345?password=Ab12")
        self.assertEqual(shares[1].code, "sw9xyz67890")
        self.assertEqual(shares[1].password, "9k8m")
        self.assertEqual(shares[2].code, "sw0pub00001")
        self.assertEqual(shares[2].password, "")

    def test_parses_115_real_world_chinese_copy_variants_and_upgrades_duplicates(self) -> None:
        # Chinese text directly attached after 4-char password (Python \b bug regression)
        s1 = parse_115_share_links("https://115.com/s/sw1aaabbbcc 访问码：ab12复制这段内容，可在115App中打开")
        self.assertEqual([(x.code, x.password) for x in s1], [("sw1aaabbbcc", "ab12")])

        # Wrapped brackets / backticks / bold / 为 / receive_code / invisible chars — case preserved!
        s2 = parse_115_share_links("https://115cdn.com/s/sw2aaabbbcc\u200b 提取码：【Q8W2】")
        self.assertEqual([(x.code, x.password) for x in s2], [("sw2aaabbbcc", "Q8W2")])
        s3 = parse_115_share_links("提取码: `z9X8`\nhttps://115an.com/s/sw3aaabbbcc")
        self.assertEqual([(x.code, x.password) for x in s3], [("sw3aaabbbcc", "z9X8")])
        s4 = parse_115_share_links("115.com/s/sw4aaabbbcc#zz99")
        self.assertEqual([(x.code, x.password, x.password_from_tail) for x in s4], [("sw4aaabbbcc", "zz99", True)])

        # Fragment title like #2025电影名 or #Dune.2024 must NOT be mistaken for a password
        s5 = parse_115_share_links("https://115cdn.com/s/sw5aaabbbcc#2025电影名")
        self.assertEqual([(x.code, x.password) for x in s5], [("sw5aaabbbcc", "")])
        s6 = parse_115_share_links("https://115cdn.com/s/sw6aaabbbcc#Dune.2024\n无码：2025")
        self.assertEqual([(x.code, x.password) for x in s6], [("sw6aaabbbcc", "")])

        # Duplicate share code (truncated visible link + full Telegram hyperlink entity) upgrades password
        merged = parse_115_share_links(
            "沙丘 4K https://115cdn.com/s/swh7wy33no3\n"
            "https://115cdn.com/s/swh7wy33no3?password=ra50#"
        )
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].password, "ra50")
        self.assertIn("沙丘", merged[0].raw_hint)
        self.assertEqual(extract_share_password_reply("`Ra50`"), "Ra50")
        self.assertEqual(extract_share_password_reply("访问码：Q8w2复制"), "Q8w2")

        # 115 JSON error classification
        msg12, already12, need12 = classify_openlist_error(
            '{"state":false,"error":"请输入访问码","errno":4100012}: unexpected error',
            code=502,
        )
        self.assertFalse(already12)
        self.assertTrue(need12)
        self.assertIn("访问码", msg12)
        msg24, _, need24 = classify_openlist_error('{"state":false,"error":"分享涉嫌违规","errno":4100024}', code=502)
        self.assertFalse(need24)
        self.assertIn("违规", msg24)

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

            async def list_names(self, path: str, *, refresh: bool = True):
                calls.append(("list_names", path, refresh))
                return ["其他电影", "S02E01"]

            async def remove(self, parent_dir: str, names: list[str]):
                calls.append(("remove", parent_dir, list(names)))

            async def mark_organize(self, paths: list[str], *, pending: bool = True):
                calls.append(("mark_organize", list(paths), pending))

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
        self.assertIn("请选择存入位置", card_text)
        self.assertIn("庆余年合集", card_text)
        self.assertIn("/115/影视库", card_text)
        # First row explicitly presents BOTH libraries side-by-side so the user always chooses one
        first_row_data = [btn.data for btn in buttons[0]]
        self.assertEqual(first_row_data, [f"ui:ol:s:sa:{token}:c".encode(), f"ui:ol:s:sa:{token}:a".encode()])
        for row in buttons:
            for btn in row:
                self.assertLessEqual(len(btn.data), 64)

        # Open file picker, step into folder d1, select loose video ep1, and save into 影视库
        await ui.handle_action(42, 42, ["s", "pk", token], FakeEvent())
        await ui.handle_action(42, 42, ["s", "cd", token, "0"], FakeEvent())
        await ui.handle_action(42, 42, ["s", "t", token, "0"], FakeEvent())
        _toast, view, answered = await ui.handle_action(42, 42, ["s", "ss", token, "c"], FakeEvent())
        self.assertTrue(answered)
        assert view is not None
        self.assertIn("已秒存 1 项到 `/115/影视库`", view[0])
        self.assertEqual(calls[-1], ("save", "https://115cdn.com/s/sw123?password=abcd", "/115/影视库", ["ep1"], "d1"))
        # Immediately offers Undo and Move-to-other-library buttons (all <= 64 bytes)
        self.assertTrue(any(btn.data == f"ui:ol:s:un:{token}".encode() for row in view[1] for btn in row))
        self.assertTrue(any(btn.data == f"ui:ol:s:mv:{token}:a".encode() for row in view[1] for btn in row))
        for row in view[1]:
            for btn in row:
                self.assertLessEqual(len(btn.data), 64)

        # Tap Undo-and-Move -> deletes auto-created loose-video folder S02E01 from 影视库, unmarks organize, and saves to 长视频!
        _t_mv, view_mv, ans_mv = await ui.handle_action(42, 42, ["s", "mv", token, "a"], FakeEvent())
        self.assertTrue(ans_mv)
        assert view_mv is not None
        self.assertIn(("remove", "/115/影视库", ["S02E01"]), calls)
        self.assertIn(("mark_organize", ["/115/影视库/S02E01"], False), calls)
        self.assertEqual(calls[-1], ("save", "https://115cdn.com/s/sw123?password=abcd", "/115/Yello/长视频", ["ep1"], "d1"))
        self.assertIn("已秒存 1 项到 `/115/Yello/长视频`", view_mv[0])

        # Tap Undo -> deletes S02E01.mkv from Yello/长视频 and restores explicit choice buttons
        _t_un, view_un, ans_un = await ui.handle_action(42, 42, ["s", "un", token], FakeEvent())
        self.assertTrue(ans_un)
        assert view_un is not None
        self.assertEqual(calls[-1], ("remove", "/115/Yello/长视频", ["S02E01.mkv"]))
        self.assertIn("已撤销入库", view_un[0])
        self.assertEqual([btn.data for btn in view_un[1][0]], [f"ui:ol:s:sa:{token}:c".encode(), f"ui:ol:s:sa:{token}:a".encode()])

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
                target = f"{path}/{create_folder_name}" if create_folder_name else path
                return OfflineSubmitResult(
                    target_path=target,
                    tool="115 Cloud",
                    submitted=len(urls),
                    shares=0,
                    folder_created=create_folder_name,
                    marked_organize=mark_organize,
                )

            async def remove(self, parent_dir: str, names: list[str]):
                removed_dirs.append((parent_dir, list(names)))

            async def mark_organize(self, paths: list[str], *, pending: bool = True):
                del paths, pending

            async def clean_115_offline(self, *, all_tasks=False):
                del all_tasks
                cleaned[0] += 1
                return {"removed": 3, "kept": 0, "drives": 1}

            async def stats(self):
                return {"space": {"free_bytes": 5 * 1024**4, "total_bytes": 10 * 1024**4}, "state": {}}

            async def organize_recent(self):
                return {"active": [], "items": []}

        removed_dirs: list[tuple[str, list[str]]] = []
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
        self.assertIn("成人磁力", sent[-1][0])
        self.assertIn("请选择离线位置", sent[-1][0])
        self.assertIn("SSIS-999", sent[-1][0])
        self.assertIn("/115/Yello/长视频", sent[-1][0])
        token = next(iter(ui._magnets))
        self.assertEqual(
            [btn.data for btn in sent[-1][1][0]],
            [f"ui:ol:m:go:{token}:c".encode(), f"ui:ol:m:go:{token}:a".encode()],
        )

        # First submit hits 10008 -> offers clean-and-retry button
        _t1, view1, _a1 = await ui.handle_action(42, 42, ["m", "go", token, "a"], FakeEvent())
        assert view1 is not None
        self.assertTrue(any(b"ui:ol:m:cl:" in btn.data for row in view1[1] for btn in row))

        # Tap clean-and-retry -> cleans 115 offline history, creates SSIS-999 folder, and offers Undo + Move
        _t2, view2, _a2 = await ui.handle_action(42, 42, ["m", "cl", token, "a"], FakeEvent())
        assert view2 is not None
        self.assertEqual(cleaned[0], 1)
        self.assertIn("已提交 1 条离线（115 Cloud）", view2[0])
        self.assertIn("/115/Yello/长视频/SSIS-999", view2[0])
        self.assertTrue(any(btn.data == f"ui:ol:m:un:{token}".encode() for row in view2[1] for btn in row))
        self.assertTrue(any(btn.data == f"ui:ol:m:mv:{token}:c".encode() for row in view2[1] for btn in row))

        # Tap Undo-and-Move -> deletes SSIS-999 folder from Yello/长视频 and re-submits into 影视库
        _t_mv, view_mv, _a_mv = await ui.handle_action(42, 42, ["m", "mv", token, "c"], FakeEvent())
        assert view_mv is not None
        self.assertEqual(removed_dirs, [("/115/Yello/长视频", ["SSIS-999"])])
        self.assertIn("/115/影视库/", view_mv[0])

        # Tap Undo -> deletes newly created folder from 影视库 and cleans finished offline records
        _t3, view3, _a3 = await ui.handle_action(42, 42, ["m", "un", token], FakeEvent())
        assert view3 is not None
        self.assertEqual(removed_dirs[-1][0], "/115/影视库")
        self.assertEqual(cleaned[0], 3)
        self.assertIn("已撤销本次离线", view3[0])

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

    async def test_115_share_prompts_for_missing_password_and_recovers_on_reply(self) -> None:
        peek_links: list[str] = []

        class FakeOpenList:
            cinema_path = "/115/影视库"
            adult_path = "/115/Yello/长视频"
            shorts_path = "/115/Yello/短视频"

            def path_for(self, key: str) -> str:
                return self.adult_path if key == "adult" else self.cinema_path

            def label_for(self, key: str) -> str:
                return "🔞 Yello/长视频" if key == "adult" else "🎬 影视库"

            async def peek_115_share(self, link: str, *, path: str | None = None, dir_id: str = ""):
                del path, dir_id
                peek_links.append(link)
                if "password=ra50" not in link:
                    raise OpenListApiError("请输入访问码", code=502, needs_password=True)
                return Share115Peek(
                    code="swh7wy33no3",
                    password="ra50",
                    title="沙丘：预言",
                    count=1,
                    items=(Share115Item("3035", "沙丘：预言", True, 1024**3),),
                )

        edits: list[str] = []

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, text, buttons, link_preview
                return SimpleNamespace(id=701)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del chat_id, msg_id, buttons, link_preview
                edits.append(text)

        ui = BotOpenListUI(FakeClient(), FakeOpenList())
        await ui.handle_cloud_links(42, "https://115cdn.com/s/swh7wy33no3")
        self.assertIn("需要访问码", edits[-1])

        # User replies in uppercase RA50 for a lowercase ra50 share -> tries exact RA50 first, then falls back to ra50
        consumed = await ui.handle_pending_text(42, "RA50")
        self.assertTrue(consumed)
        self.assertIn("沙丘：预言", edits[-1])
        self.assertEqual(
            peek_links[-2:],
            [
                "https://115cdn.com/s/swh7wy33no3?password=RA50",
                "https://115cdn.com/s/swh7wy33no3?password=ra50",
            ],
        )

    async def test_extract_cloud_text_includes_telegram_hyperlink_entities_and_buttons(self) -> None:
        msg = SimpleNamespace(
            entities=[
                SimpleNamespace(url="https://115cdn.com/s/swh7wy33no3?password=ra50#"),
            ],
            reply_markup=SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        buttons=[SimpleNamespace(url="https://115.com/s/sw9xyz67890?password=ab12")],
                    )
                ]
            ),
        )
        combined = TelethonIntakeRuntime._extract_cloud_text(msg, "🎬 沙丘 4K 点击转存")
        shares = parse_115_share_links(combined)
        self.assertEqual([(s.code, s.password) for s in shares], [("swh7wy33no3", "ra50"), ("sw9xyz67890", "ab12")])

    async def test_forwarded_photo_with_115_caption_parses_link_directly_outside_begin(self) -> None:
        cloud_calls: list[tuple[int, str]] = []
        sent_texts: list[str] = []

        class FakeUI:
            async def handle_pending_text(self, text: str, *, chat_id: int = 0):
                del text, chat_id
                return None

            async def handle_cloud_links(self, chat_id: int, text: str) -> bool:
                cloud_calls.append((chat_id, text))
                return True

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, buttons, link_preview
                sent_texts.append(text)

        settings = SimpleNamespace(worker_concurrency=1, allowed_users=(42,), url_enabled=False)
        runtime = TelethonIntakeRuntime(FakeClient(), settings, SimpleNamespace(), SimpleNamespace())
        runtime.attach_ui(FakeUI())
        # Force _from_message to look like a photo post
        runtime._from_message = lambda _msg, _chat: SimpleNamespace(kind="photo")  # type: ignore[method-assign]
        event = SimpleNamespace(
            sender_id=42,
            chat_id=42,
            raw_text="🎬 沙丘2\nhttps://115cdn.com/s/swh7wy33no3 访问码：ra50复制这段内容",
            message=SimpleNamespace(media=object(), entities=None, reply_markup=None),
        )
        await runtime._on_message(event)
        self.assertEqual(len(cloud_calls), 1)
        self.assertEqual(sent_texts, [])

    def test_standalone_adult_query_and_title_hint(self) -> None:
        self.assertEqual(is_standalone_adult_query("SSIS-816"), ("SSIS-816", ()))
        self.assertEqual(is_standalone_adult_query("fc2-ppv-4512345 中字 4K"), ("FC2-PPV-4512345", ("中字", "4K")))
        self.assertEqual(is_standalone_adult_query("https://115.com/s/sw123?password=ab12"), ("", ()))
        self.assertEqual(is_standalone_adult_query("今天刚看到 SSIS-816 在讲什么故事来着"), ("", ()))
        self.assertEqual(is_standalone_adult_query("沙丘2"), ("", ()))
        self.assertEqual(extract_title_query_hint(["沙丘2.2024.2160p.WEB-DL.mkv"]), "沙丘2")
        self.assertEqual(extract_title_query_hint(["[中字] SSIS-816.mp4"]), "SSIS-816")

    def test_adult_searcher_merge_and_rank_sukebei_and_knaben(self) -> None:
        h1 = "0123456789abcdef0123456789abcdef01234567"
        h2 = "fedcba9876543210fedcba9876543210fedcba98"
        rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:nyaa="https://sukebei.nyaa.si/xmlns/nyaa">
          <channel>
            <item>
              <title>SSIS-816 1080p RAW</title>
              <nyaa:infoHash>{h1}</nyaa:infoHash>
              <nyaa:size>5.2 GiB</nyaa:size>
              <nyaa:seeders>32</nyaa:seeders>
            </item>
            <item>
              <title>SSIS-816-C 中字 4K</title>
              <nyaa:infoHash>{h2}</nyaa:infoHash>
              <nyaa:size>7.8 GiB</nyaa:size>
              <nyaa:seeders>88</nyaa:seeders>
            </item>
          </channel>
        </rss>""".encode("utf-8")
        knaben_json = f'{{"hits":[{{"title":"SSIS-816-C 中字 4K","hash":"{h2}","bytes":8375186227,"liveSeeders":120}}]}}'.encode("utf-8")
        rows = _extract_raw_rows_from_nyaa_rss(rss_xml) + _extract_raw_rows_from_knaben(knaben_json)
        ranked = merge_and_rank_adult_rows(rows)
        self.assertEqual(len(ranked), 2)
        self.assertEqual(ranked[0].magnet.info_hash, h2)
        self.assertEqual(ranked[0].source, "Knaben")
        self.assertEqual(ranked[0].seeders, 120)
        self.assertIn("中字", ranked[0].magnet.tags)

    async def test_exact_names_undo_duplicate_warning_and_targeted_hash_clean(self) -> None:
        calls: list[tuple] = []

        class FakeOpenList:
            cinema_path = "/115/影视库"
            adult_path = "/115/Yello/长视频"
            shorts_path = "/115/Yello/短视频"

            def path_for(self, key: str) -> str:
                return self.adult_path if key == "adult" else self.cinema_path

            def label_for(self, key: str) -> str:
                return "🔞 Yello/长视频" if key == "adult" else "🎬 影视库"

            def invalidate_adult_cache(self) -> None:
                calls.append(("invalidate_adult_cache",))

            async def check_adult_owned(self, query: str) -> list[str]:
                return [f"{query} [已有]"]

            async def peek_115_share(self, link: str, *, path: str | None = None, dir_id: str = ""):
                del link, path, dir_id
                return Share115Peek(
                    code="swadult1",
                    password="",
                    title="SSIS-816 中字合集",
                    count=1,
                    items=(Share115Item("id1", "SSIS-816-C.mp4", False, 3 * 1024**3),),
                )

            async def save_115_share_with_names(self, link: str, *, path: str, ids: list[str], dir_id: str = ""):
                del link, ids, dir_id
                calls.append(("save_with_names", path))
                return (1, ["[中字] SSIS-816-C.mp4"], False)

            async def remove(self, parent_dir: str, names: list[str]):
                calls.append(("remove", parent_dir, list(names)))

            async def submit_offline(self, path: str, urls: list[str], *, create_folder_name: str = "", mark_organize: bool = False):
                del urls
                return OfflineSubmitResult(
                    target_path=f"{path}/{create_folder_name}" if create_folder_name else path,
                    tool="115 Cloud",
                    submitted=1,
                    shares=0,
                    folder_created=create_folder_name,
                    marked_organize=mark_organize,
                )

            async def clean_115_offline(self, *, all_tasks: bool = False, hashes=()):
                calls.append(("clean_offline", all_tasks, list(hashes)))
                return {"removed": len(hashes)}

        edits: list[tuple[str, list]] = []

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, text, buttons, link_preview
                return SimpleNamespace(id=801)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del chat_id, msg_id, link_preview
                edits.append((text, buttons or []))

        class FakeEvent:
            async def answer(self, text=""):
                del text

            async def edit(self, text, buttons=None, link_preview=False):
                del link_preview
                edits.append((text, buttons or []))

        ui = BotOpenListUI(FakeClient(), FakeOpenList())
        await ui.handle_cloud_links(42, "https://115.com/s/swadult1")
        self.assertIn("库内已有", edits[-1][0])
        tok = next(iter(ui._shares))
        await ui.handle_action(42, 42, ["s", "sa", tok, "a"], FakeEvent())
        _t, view_un, ans = await ui.handle_action(42, 42, ["s", "un", tok], FakeEvent())
        self.assertTrue(ans)
        self.assertIsNotNone(view_un)
        # Uses server-returned landed_names directly instead of calling fs/list on passworded dir
        self.assertIn(("remove", "/115/Yello/长视频", ["[中字] SSIS-816-C.mp4"]), calls)

        h_target = "0123456789abcdef0123456789abcdef01234567"
        await ui.handle_cloud_links(42, f"magnet:?xt=urn:btih:{h_target}&dn=SSIS-816-C")
        mtok = next(iter(ui._magnets))
        await ui.handle_action(42, 42, ["m", "go", mtok, "a"], FakeEvent())
        await ui.handle_action(42, 42, ["m", "un", mtok], FakeEvent())
        self.assertIn(("clean_offline", False, [h_target]), calls)

    async def test_multi_share_batch_pagination_and_smart_text_routing(self) -> None:
        sent: list[tuple[str, list]] = []

        class FakeOpenList:
            cinema_path = "/115/影视库"
            adult_path = "/115/Yello/长视频"
            shorts_path = "/115/Yello/短视频"

            def path_for(self, key: str) -> str:
                return self.adult_path if key == "adult" else self.cinema_path

            def label_for(self, key: str) -> str:
                return "🔞 Yello/长视频" if key == "adult" else "🎬 影视库"

            async def check_cinema_owned(self, query: str) -> list[str]:
                return [f"{query} (2024)"]

            async def check_adult_owned(self, query: str) -> list[str]:
                return []

        class FakeSearcher:
            async def search(self, query: str) -> AdultSearchReport:
                mags = parse_magnets(
                    "SSIS-816-C magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&dn=SSIS-816-C",
                    adult_hint=True,
                )
                return AdultSearchReport(
                    query=query,
                    code="SSIS-816",
                    items=(AdultMagnetResult(magnet=mags[0], source="Sukebei", seeders=95),),
                    source_counts={"Sukebei": 1},
                    errors=(),
                )

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, link_preview
                sent.append((text, buttons or []))
                return SimpleNamespace(id=901)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del chat_id, msg_id, link_preview
                sent.append((text, buttons or []))

        class FakeEvent:
            async def answer(self, text=""):
                del text

            async def edit(self, text, buttons=None, link_preview=False):
                del link_preview
                sent.append((text, buttons or []))

        ui = BotOpenListUI(FakeClient(), FakeOpenList(), adult_searcher=FakeSearcher())
        links = "\n".join(f"https://115.com/s/swbatch{i}" for i in range(1, 8))
        await ui.handle_cloud_links(42, links)
        self.assertIn("批量 115 分享 · 共 7 条", sent[-1][0])
        btok = next(iter(ui._share_batches))
        _t, page2_view, _a = await ui.handle_action(42, 42, ["sb", "p", btok, "1"], FakeEvent())
        assert page2_view is not None
        self.assertIn("第 2/2 页", page2_view[0])
        for row in page2_view[1]:
            for btn in row:
                self.assertLessEqual(len(btn.data), 64)

        # Standalone JAV code triggers FakeSearcher directly
        handled_code = await ui.handle_smart_text(42, "SSIS-816")
        self.assertTrue(handled_code)
        self.assertIn("Sukebei S:95", sent[-1][0])

        # Plain title triggers disambiguation intent card
        handled_title = await ui.handle_smart_text(42, "沙丘2")
        self.assertTrue(handled_title)
        self.assertIn("影视库已有", sent[-1][0])
        qtok = next(iter(ui._intents))
        self.assertEqual(
            [btn.data for row in sent[-1][1] for btn in row],
            [f"ui:ol:q:m:{qtok}".encode(), f"ui:ol:q:a:{qtok}".encode(), f"ui:ol:q:x:{qtok}".encode()],
        )

    async def test_unbegun_media_offers_quick_actions_when_ui_attached(self) -> None:
        sent_cards: list[tuple[str, list]] = []
        scheduled: list[dict | None] = []
        hub_chats: list[int] = []

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, link_preview
                sent_cards.append((text, buttons or []))
                return SimpleNamespace(id=1001)

            def add_event_handler(self, *args, **kwargs):
                del args, kwargs

        class FakeControl:
            archive_enabled = True

            async def status(self):
                return {"queue_paused": False, "jobs": {}, "active_jobs": [], "archive": {}, "cache": {}}

        ui = BotUIRouter(
            FakeClient(),
            FakeControl(),
            allowed_users=(42,),
            openlist=SimpleNamespace(
                quick_status_line=lambda: None,
                send_hub=lambda cid: _async_append(hub_chats, cid),
                handle_smart_text=lambda cid, txt: _async_false(),
            ),
        )

        async def _async_append(lst, val):
            lst.append(val)

        async def _async_false():
            return False

        settings = SimpleNamespace(worker_concurrency=1, allowed_users=(42,), url_enabled=False, destination="@c")
        runtime = TelethonIntakeRuntime(FakeClient(), settings, SimpleNamespace(), SimpleNamespace())
        runtime.attach_ui(ui)
        runtime._from_message = lambda _msg, _chat: SimpleNamespace(  # type: ignore[method-assign]
            kind="video", source="telegram", source_chat_id=42, source_message_id=10
        )

        async def fake_accept(chat_id, owner_id, media, *, policy_extra=None, spoiler_mode=None, status_message=None):
            del chat_id, owner_id, spoiler_mode, status_message
            scheduled.append(policy_extra)
            return (len(list(media)), 0)

        runtime._accept_and_schedule = fake_accept  # type: ignore[method-assign]

        # ReplyKeyboard BTN_FIND routes to OpenList hub
        kb = reply_keyboard(collecting=False)
        self.assertEqual(kb[0][1].button.text, BTN_FIND)
        with self.assertRaises(Exception):
            await runtime._on_message(SimpleNamespace(sender_id=42, chat_id=42, raw_text=BTN_FIND, message=SimpleNamespace()))
        self.assertEqual(hub_chats, [42])

        # Unbegun video opens quick-media card and ui:qm:arc schedules archive_only=True
        await runtime._on_message(
            SimpleNamespace(sender_id=42, chat_id=42, raw_text="", message=SimpleNamespace(media=object(), entities=None, reply_markup=None))
        )
        self.assertTrue(sent_cards)
        last_text, last_btns = sent_cards[-1]
        self.assertIn("收到 **1** 个媒体文件", last_text)
        arc_data = last_btns[0][1].data.decode()
        self.assertTrue(arc_data.startswith("ui:qm:arc:"))
        tok = arc_data.split(":")[-1]
        toast, view = await runtime.handle_quick_media_action(42, 42, "arc", tok)
        self.assertEqual(toast, "已提交任务")
        self.assertEqual(scheduled, [{"archive_only": True}])
        self.assertIn("仅存短视频网盘", view[0])


if __name__ == "__main__":
    unittest.main()
