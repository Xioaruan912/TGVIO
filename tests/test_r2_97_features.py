from __future__ import annotations

import asyncio
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest

from tgvio.adapters.openlist_client import OfflineSubmitResult, Share115Item, Share115Peek
from tgvio.adapters.telegram.bot_ui import BotUIRouter
from tgvio.adapters.telegram.bot_ui_openlist import BotOpenListUI
from tgvio.application.cache_cleanup import CacheCleanupService
from tgvio.application.openlist_monitor import OpenListHealthMonitor
from tgvio.application.runtime_flags import RuntimeFlags


class FakeEvent:
    def __init__(self) -> None:
        self.answers: list[str] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text: str = "", alert: bool = False) -> None:
        del alert
        self.answers.append(text)

    async def edit(self, text: str, buttons=None, link_preview: bool = False) -> None:
        del link_preview
        self.edits.append((text, buttons))


class R297FeatureTests(unittest.IsolatedAsyncioTestCase):
    async def test_callback_empty_buttons_normalized_to_none_to_avoid_reply_markup_error(self) -> None:
        edits: list[tuple[str, object]] = []

        class StrictEvent:
            async def answer(self, text: str = "", alert: bool = False) -> None:
                del text, alert

            async def edit(self, text: str, buttons=None, link_preview: bool = False) -> None:
                del link_preview
                if buttons == []:
                    raise RuntimeError("ReplyMarkupInvalidError: empty list")
                edits.append((text, buttons))

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, link_preview
                if buttons == []:
                    raise RuntimeError("ReplyMarkupInvalidError: empty list")
                return SimpleNamespace(id=1)

        class FakeControl:
            archive_enabled = False

        ui = BotUIRouter(
            FakeClient(),
            FakeControl(),
            allowed_users=(42,),
            openlist=SimpleNamespace(
                handle_action=lambda cid, sid, parts, ev: asyncio.sleep(0, result=("ok", ("done", []), False)),
            ),
        )
        ev = StrictEvent()
        with self.assertRaises(Exception):  # StopPropagation
            await ui._on_callback(SimpleNamespace(sender_id=42, chat_id=42, data=b"ui:ol:q:m:abc", answer=ev.answer, edit=ev.edit))
        self.assertEqual(edits, [("done", None)])

    async def test_search_pagination_filter_and_admin_adult_search_routing(self) -> None:
        sent: list[tuple[str, list]] = []

        class FakeOpenList:
            cinema_path = "/115/影视库"
            adult_path = "/115/Yello/长视频"
            shorts_path = "/115/Yello/短视频"

            def path_for(self, key: str) -> str:
                return self.adult_path if key == "adult" else self.cinema_path

            def label_for(self, key: str) -> str:
                return "🔞 Yello/长视频" if key == "adult" else "🎬 影视库"

            async def search_resources(self, query: str) -> dict:
                del query
                items = [{"kind": "115", "title": f"沙丘 {i}", "url": f"https://115.com/s/sw{i}", "size_str": "10 GB", "source": "盘搜"} for i in range(1, 5)]
                items += [{"kind": "magnet", "title": f"Dune Magnet {i}", "url": f"magnet:?xt=urn:btih:{i:040x}&dn=Dune{i}", "seeders": 80 + i, "source": "Knaben"} for i in range(1, 6)]
                return {"items": items, "in_library": [], "sources": []}

            async def search_adult_resources(self, query: str) -> dict:
                del query
                return {
                    "items": [
                        {
                            "kind": "magnet",
                            "title": "三上悠亜 SSIS-001 中字",
                            "url": "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&dn=SSIS-001",
                            "size_str": "6.5 GB",
                            "seeders": 64,
                            "source": "Sukebei",
                            "owned": "已有 SSIS-001",
                        }
                    ]
                }

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, link_preview
                sent.append((text, buttons or []))
                return SimpleNamespace(id=101)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del chat_id, msg_id, link_preview
                sent.append((text, buttons or []))

        ui = BotOpenListUI(FakeClient(), FakeOpenList(), stealth_fn=lambda: True)
        await ui.search_and_reply(42, "沙丘")
        stok = next(iter(ui._searches))
        self.assertIn("共 9 条 · 第 1/2 页", sent[-1][0])

        _t, view_mag, _a = await ui.handle_action(42, 42, ["f", "k", stok, "mag"], FakeEvent())
        assert view_mag is not None
        self.assertIn("Dune Magnet 1", view_mag[0])
        self.assertIn("S:81", view_mag[0])

        # Switch to adult search via 115List backend (Chinese actress query)
        await ui.search_adult_and_reply(42, "三上悠亚")
        self.assertIn("Sukebei S:64", sent[-1][0])
        self.assertIn("库内已有", sent[-1][0])
        self.assertIn("🗂 离线扩展库", [b.text for row in sent[-1][1] for b in row])

    async def test_stealth_mode_masks_paths_and_auto_desensitizes_with_undo(self) -> None:
        edits: list[tuple[str, list]] = []

        class FakeOpenList:
            cinema_path = "/115/影视库"
            adult_path = "/115/Yello/长视频"
            shorts_path = "/115/Yello/短视频"

            def path_for(self, key: str) -> str:
                return self.adult_path if key == "adult" else self.cinema_path

            def label_for(self, key: str) -> str:
                return "🔞 Yello/长视频" if key == "adult" else "🎬 影视库"

            def invalidate_adult_cache(self) -> None:
                pass

            async def peek_115_share(self, link: str, *, path=None, dir_id=""):
                del link, path, dir_id
                return Share115Peek(code="swpriv", password="", title="SSIS-816 Sample", count=1, items=(Share115Item("i1", "SSIS-816.mp4", False, 1024**3),))

            async def save_115_share_with_names(self, link: str, *, path: str, ids: list[str], dir_id: str = ""):
                del link, path, ids, dir_id
                return (1, ["sample.mp4"], False)

            async def remove(self, parent_dir: str, names: list[str]):
                del parent_dir, names

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, link_preview
                edits.append((text, buttons or []))
                return SimpleNamespace(id=201)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del chat_id, msg_id, link_preview
                edits.append((text, buttons or []))

        ui = BotOpenListUI(FakeClient(), FakeOpenList(), stealth_fn=lambda: True, stealth_redact_delay=0.05)
        await ui.handle_cloud_links(42, "https://115.com/s/swpriv")
        self.assertIn("/@space/扩展库", edits[-1][0])
        self.assertNotIn("🔞", edits[-1][0])
        tok = next(iter(ui._shares))
        await ui.handle_action(42, 42, ["s", "sa", tok, "a"], FakeEvent())
        await asyncio.sleep(0.12)
        self.assertIn("扩展归档已完成", edits[-1][0])
        self.assertTrue(any(btn.data == f"ui:ol:s:un:{tok}".encode() for row in edits[-1][1] for btn in row))

        # Home Control Center also masks Yello paths when stealth_mode is True
        router = BotUIRouter(
            FakeClient(),
            SimpleNamespace(
                archive_enabled=True,
                status=lambda: asyncio.sleep(
                    0,
                    result={
                        "queue_paused": False,
                        "jobs": {},
                        "active_jobs": [],
                        "archive": {"enabled": True, "root": "115/Yello/短视频", "states": {}},
                        "cache": None,
                        "disk_free_bytes": 100 * 1024**3,
                        "destination": "@c",
                    },
                ),
            ),
            allowed_users=(42,),
            stealth_fn=lambda: True,
        )
        home_text, _ = await router.render_home(42, 42)
        self.assertIn("/@space/短视频", home_text)
        self.assertNotIn("Yello", home_text)

    async def test_library_doctor_relocate_and_missing_episode_search(self) -> None:
        calls: list[tuple] = []

        class FakeOpenList:
            cinema_path = "/115/影视库"
            adult_path = "/115/Yello/长视频"
            shorts_path = "/115/Yello/短视频"

            def path_for(self, key: str) -> str:
                return self.adult_path if key == "adult" else self.cinema_path

            def label_for(self, key: str) -> str:
                return "🎬 影视库"

            async def library_duplicates(self) -> dict:
                return {
                    "misplaced": [{"path": "/115/影视库/沙丘/沙丘2", "title": "沙丘2", "year": 2024, "parent_title": "沙丘"}],
                    "missing_episodes": [{"title": "庆余年", "season": 2, "missing": [5, 6]}],
                    "groups": [],
                }

            async def library_relocate(self, path: str, *, title: str = "", year: int = 0) -> dict:
                calls.append(("relocate", path, title, year))
                return {"path": f"/115/影视库/{title}"}

            async def search_resources(self, query: str) -> dict:
                calls.append(("search", query))
                return {"items": [], "in_library": [], "sources": []}

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, text, buttons, link_preview
                return SimpleNamespace(id=301)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del chat_id, msg_id, text, buttons, link_preview

        ui = BotOpenListUI(FakeClient(), FakeOpenList())
        _t, doc_view, _a = await ui.handle_action(42, 42, ["doc"], FakeEvent())
        assert doc_view is not None
        self.assertIn("错放 1 · 缺集 1", doc_view[0])
        dtok = next(iter(ui._doctors))
        for row in doc_view[1]:
            for btn in row:
                self.assertLessEqual(len(btn.data), 64)

        _t1, after_rl, _a1 = await ui.handle_action(42, 42, ["d", "rl", dtok, "0"], FakeEvent())
        assert after_rl is not None
        self.assertEqual(calls[0], ("relocate", "/115/影视库/沙丘/沙丘2", "沙丘2", 2024))
        await ui.handle_action(42, 42, ["d", "tb", dtok, "gap"], FakeEvent())
        await ui.handle_action(42, 42, ["d", "fe", dtok, "0"], FakeEvent())
        self.assertEqual(calls[1], ("search", "庆余年 S02E05"))

    async def test_dead_seed_switch_and_tmdb_bind_and_subtitle_mount(self) -> None:
        calls: list[tuple] = []
        edits: list[tuple[str, list]] = []
        h1 = "1" * 40
        h2 = "2" * 40

        class FakeOpenList:
            cinema_path = "/115/影视库"
            adult_path = "/115/Yello/长视频"
            shorts_path = "/115/Yello/短视频"

            def path_for(self, key: str) -> str:
                return self.adult_path if key == "adult" else self.cinema_path

            def label_for(self, key: str) -> str:
                return "🎬 影视库"

            async def submit_offline(self, path: str, urls: list[str], *, create_folder_name: str = "", mark_organize: bool = False):
                calls.append(("submit", urls[0]))
                return OfflineSubmitResult(
                    target_path=f"{path}/{create_folder_name}",
                    tool="115 Cloud",
                    submitted=1,
                    shares=0,
                    folder_created=create_folder_name,
                    marked_organize=mark_organize,
                )

            async def offline_status(self, hashes=()):
                del hashes
                return [{"info_hash": h1, "percent": 0.0, "rate": 0.0, "peers": 0, "done": False, "failed": False}]

            async def remove(self, parent_dir: str, names: list[str]):
                calls.append(("remove", parent_dir, list(names)))

            async def mark_organize(self, paths: list[str], *, pending: bool = True):
                calls.append(("mark_organize", list(paths), pending))

            async def clean_115_offline(self, *, all_tasks: bool = False, hashes=()):
                del all_tasks
                calls.append(("clean", list(hashes)))
                return {"removed": len(hashes)}

            async def organize_recent(self):
                return {"items": [{"path": "/115/影视库/DunePartTwo", "done": False, "why": "person", "need": "no-match"}]}

            async def poster_search(self, query: str, *, year: int = 0):
                del query, year
                return [{"kind": "movie", "id": 693134, "title": "沙丘2", "year": 2024}]

            async def poster_set(self, name: str, *, dir_path: str, kind: str, tmdb_id: int, season: int = 0):
                calls.append(("poster_set", name, dir_path, kind, tmdb_id))
                return {}

            async def subtitles_status(self) -> bool:
                return True

            async def list_entries(self, path: str, *, refresh: bool = False):
                del path, refresh
                return [{"name": "沙丘2 (2024).mkv", "is_dir": False, "size": 5 * 1024**3}]

            async def subtitles_search(self, video_path: str, query: str = ""):
                del video_path, query
                return [{"id": 77, "name": "Dune.Part.Two.chs.ass", "lang": "简中", "type": "ASS"}]

            async def subtitles_files(self, sub_id: int):
                del sub_id
                return [{"name": "Dune.Part.Two.chs.ass"}]

            async def subtitles_save(self, video_path: str, *, sub_id: int, filename: str, lang: str = ""):
                calls.append(("sub_save", video_path, sub_id, filename))
                return "沙丘2 (2024).chs.ass"

        class FakeClient:
            async def send_message(self, chat_id, text, *, buttons=None, link_preview=False):
                del chat_id, link_preview
                edits.append((text, buttons or []))
                return SimpleNamespace(id=401)

            async def edit_message(self, chat_id, msg_id, text, *, buttons=None, link_preview=False):
                del chat_id, msg_id, link_preview
                edits.append((text, buttons or []))

        ui = BotOpenListUI(FakeClient(), FakeOpenList(), offline_poll_delays=(0.02,))
        await ui.handle_cloud_links(42, f"Dune 1 magnet:?xt=urn:btih:{h1}&dn=DuneA\nDune 2 magnet:?xt=urn:btih:{h2}&dn=DuneB")
        mtok = next(iter(ui._magnets))
        await ui.handle_action(42, 42, ["m", "go", mtok, "c"], FakeEvent())
        await asyncio.sleep(0.08)
        self.assertTrue(ui._magnets[mtok][1].dead_seed)
        self.assertIn("死种", edits[-1][0])
        self.assertTrue(any(b.data == f"ui:ol:m:sw:{mtok}:c".encode() for row in edits[-1][1] for b in row))

        # Switch dead seed to #2
        await ui.handle_action(42, 42, ["m", "sw", mtok, "c"], FakeEvent())
        self.assertIn(("clean", [h1]), calls)
        self.assertIn(h2, calls[-1][1])

        # Verify TMDB candidate pick + Subtitle flow
        ptok, cands = await ui._prepare_tmdb_candidates("/115/影视库/DunePartTwo")
        self.assertEqual(len(cands), 1)
        _t, tmdb_view, _a = await ui.handle_action(42, 42, ["tm", "s", ptok, "0"], FakeEvent())
        assert tmdb_view is not None
        self.assertIn("绑定 **TMDB：沙丘2 (2024)**", tmdb_view[0])
        self.assertIn(("poster_set", "DunePartTwo", "/115/影视库", "movie", 693134), calls)

        ui._magnets[mtok][1].media_path = "/115/影视库/沙丘2 (2024)"
        await ui.handle_action(42, 42, ["sub", "m", mtok], FakeEvent())
        stok = next(iter(ui._subtitles))
        _ts, sub_view, _as = await ui.handle_action(42, 42, ["sub", "g", stok, "0"], FakeEvent())
        assert sub_view is not None
        self.assertIn("沙丘2 (2024).chs.ass", sub_view[0])

    async def test_orphan_job_dir_sweep_and_openlist_health_monitor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_orphan = root / "job-882b58771b5242a29266dfda33c6c581"
            fresh_orphan = root / "job-fresh-active"
            old_orphan.mkdir()
            fresh_orphan.mkdir()
            (old_orphan / "part.mp4").write_bytes(b"0" * 1024)
            (fresh_orphan / "part.mp4").write_bytes(b"0" * 1024)
            stale_ts = time.time() - 10 * 3600
            os.utime(old_orphan, (stale_ts, stale_ts))

            class FakeRepo:
                async def list_by_states(self, states):
                    del states
                    return []

                async def get(self, job_id: str):
                    del job_id
                    return None

                async def get_archive_package_for_job(self, job_id: str):
                    del job_id
                    return None

            svc = CacheCleanupService(FakeRepo(), root, retention_hours=24)
            res = await svc.cleanup(force=False)
            self.assertEqual(res.removed_jobs, 1)
            self.assertEqual(res.removed_bytes, 1024)
            self.assertFalse(old_orphan.exists())
            self.assertTrue(fresh_orphan.exists())

        alerts: list[str] = []
        states = [
            {"space": {"free_bytes": 20 * 1024**3}, "state": {"circuit_open": True}},
            {"space": {"free_bytes": 20 * 1024**3}, "state": {"circuit_open": True}},  # cooldown suppresses duplicate
            {"space": {"free_bytes": 200 * 1024**3}, "state": {"circuit_open": False}},  # recovery notice
        ]

        class FakeOL:
            async def stats(self):
                return states.pop(0)

        async def notify(msg: str) -> None:
            alerts.append(msg)

        flags = RuntimeFlags(overrides={"alerts_enabled": "true"})
        mon = OpenListHealthMonitor(FakeOL(), notify, flags, low_space_gb=50, cooldown_seconds=3600.0)
        self.assertEqual(await mon.check_once(), ["circuit_open", "low_space"])
        self.assertEqual(await mon.check_once(), [])
        self.assertEqual(await mon.check_once(), [])
        self.assertEqual(len(alerts), 3)
        self.assertIn("已恢复正常", alerts[-1])
