"""播放列表 / 多 P 的桩测：不碰网络，只验展开、标题、分 P 命名与投稿参数。

跑法：`.venv/bin/python -m unittest discover -s tests -v`
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vtrans import collection as coll_mod
from vtrans import playlist as pl_mod
from vtrans import publish as pub
from vtrans.config import Config
from vtrans.domain import DomainProfile
from vtrans.state import State, Store


class PlaylistUrlTest(unittest.TestCase):
    def test_detects_playlist(self) -> None:
        self.assertTrue(
            pl_mod.is_playlist_url(
                "https://youtube.com/playlist?list=PLoxfqGRSN_tFiHzQ7j7hCzBr035OAf1l7"
            )
        )

    def test_watch_with_list_is_not_playlist(self) -> None:
        """watch?v=...&list=... 用户通常只想投那一个视频。"""
        self.assertFalse(
            pl_mod.is_playlist_url("https://www.youtube.com/watch?v=abc&list=PL123")
        )

    def test_plain_video_is_not_playlist(self) -> None:
        self.assertFalse(pl_mod.is_playlist_url("https://youtu.be/abcdefghijk"))


class PartTitleTest(unittest.TestCase):
    def test_part_title_has_index_and_strips_prefix(self) -> None:
        entry = pl_mod.PlaylistEntry("vid1", "English Title", "https://y.be/vid1", 3)
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            (job_dir / "meta_zh.json").write_text(
                json.dumps({"title": "【中英双字幕】肩部热身"}), encoding="utf-8"
            )
            from vtrans.state import Job

            job = Job("vid1", "https://y.be/vid1", State.TRANSLATED)
            self.assertEqual(
                coll_mod._part_title(entry, job, job_dir), "P3 肩部热身"
            )

    def test_falls_back_to_english_when_untranslated(self) -> None:
        entry = pl_mod.PlaylistEntry("vid1", "English Title", "https://y.be/vid1", 1)
        from vtrans.state import Job

        job = Job("vid1", "https://y.be/vid1", State.SUBTITLED)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                coll_mod._part_title(entry, job, Path(tmp)), "P1 English Title"
            )


class StagePartsTest(unittest.TestCase):
    def test_names_match_titles_and_are_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = root / "a.mp4"
            b = root / "b.mp4"
            a.write_bytes(b"a")
            b.write_bytes(b"b")
            staged = pub.stage_parts(
                [a, b], ["P1 第一集", "P2 第二集"], root / "parts"
            )
            self.assertEqual([p.name for p in staged], ["P1 第一集.mp4", "P2 第二集.mp4"])
            # 符号链接而非复制：十几集几百 MB 复制一遍太浪费
            self.assertTrue(all(p.is_symlink() for p in staged))
            self.assertEqual(staged[0].resolve(), a.resolve())

    def test_illegal_chars_are_cleaned(self) -> None:
        self.assertNotIn("/", pub.safe_part_name("a/b:c*d"))
        self.assertNotIn(":", pub.safe_part_name("a/b:c*d"))

    def test_long_names_truncated(self) -> None:
        name = pub.safe_part_name("长" * 200)
        self.assertLessEqual(len(name), pub.MAX_PART_NAME_CHARS)

    def test_duplicate_names_get_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = root / "a.mp4"
            b = root / "b.mp4"
            a.write_bytes(b"a")
            b.write_bytes(b"b")
            staged = pub.stage_parts([a, b], ["同名", "同名"], root / "parts")
            self.assertEqual(len({p.name for p in staged}), 2)


class CollectionPublishTest(unittest.TestCase):
    def _seed(self, home: Path) -> None:
        cfg = Config(home=home)
        cfg.ensure_dirs()
        store = Store(cfg.db_path)
        store.create_collection("PLx", "https://youtube.com/playlist?list=PLx")
        store.advance_collection("PLx", State.PENDING, "seed", title="测试列表")
        for index, vid in enumerate(("aaaaaaa1111", "bbbbbbb2222"), start=1):
            d = cfg.job_dir(vid)
            (d / f"{vid}.mp4").write_bytes(b"stub")
            (d / "zh.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n中文\n")
            (d / "en.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nEnglish\n")
            (d / "meta.json").write_text(
                json.dumps({"video_path": str(d / f"{vid}.mp4")}), encoding="utf-8"
            )
            (d / "meta_zh.json").write_text(
                json.dumps({"title": f"【中英双字幕】第{index}集", "desc": "简介"}),
                encoding="utf-8",
            )
            # 桩视频不是真视频，抽不了帧；预置封面走「已有封面」的分支
            (d / "cover.jpg").write_bytes(b"stub-cover")
            store.create_part("PLx", index, vid, f"https://youtu.be/{vid}")
            store.advance(vid, State.TRANSLATED, "seed")
        store.close()

    def test_publishes_all_parts_in_one_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._seed(home)
            cfg = Config(home=home)
            fake = pl_mod.Playlist(
                playlist_id="PLx",
                title="测试列表",
                uploader="Chan",
                entries=[
                    pl_mod.PlaylistEntry("aaaaaaa1111", "A", "https://youtu.be/a", 1),
                    pl_mod.PlaylistEntry("bbbbbbb2222", "B", "https://youtu.be/b", 2),
                ],
            )
            captured: dict = {}

            def fake_upload(config, paths, **kw):
                captured["paths"] = list(paths)
                captured["kw"] = kw
                return "BV1MULTIPART"

            with (
                mock.patch.object(coll_mod.playlist_mod, "expand", return_value=fake),
                mock.patch.object(coll_mod.publish_mod, "upload", fake_upload),
            ):
                result = coll_mod.run_collection(
                    cfg, DomainProfile.default(), "https://youtube.com/playlist?list=PLx",
                    dry_run=True,
                )

            # 一次 upload 调用带上全部文件，才是一个稿件多 P
            self.assertEqual(len(captured["paths"]), 2)
            self.assertEqual(
                [p.name for p in captured["paths"]], ["P1 第1集.mp4", "P2 第2集.mp4"]
            )
            self.assertIn("共 2 P", captured["kw"]["title"])
            self.assertEqual(captured["kw"]["source"], fake.url)
            self.assertEqual(result.bvid, "BV1MULTIPART")
            self.assertEqual(result.state, State.PUBLISHED)

    def test_failed_part_does_not_block_others(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._seed(home)
            cfg = Config(home=home)
            fake = pl_mod.Playlist(
                playlist_id="PLx",
                title="测试列表",
                uploader="Chan",
                entries=[
                    pl_mod.PlaylistEntry("aaaaaaa1111", "A", "https://youtu.be/a", 1),
                    pl_mod.PlaylistEntry("ccccccc3333", "C", "https://youtu.be/c", 2),
                ],
            )
            # ccccccc3333 没有本地产物，准备阶段必然失败
            store = Store(cfg.db_path)
            store.create_part("PLx", 2, "ccccccc3333", "https://youtu.be/c")
            store.close()

            captured: dict = {}

            def fake_upload(config, paths, **kw):
                captured["paths"] = list(paths)
                return "BV1PARTIAL"

            # 让缺产物那集在准备阶段直接失败，不去真打网络
            real_run = coll_mod._run_to_translated

            def fail_for_missing(pipeline, store, entry):
                if entry.video_id == "ccccccc3333":
                    raise RuntimeError("下载失败：桩")
                return real_run(pipeline, store, entry)

            with (
                mock.patch.object(coll_mod.playlist_mod, "expand", return_value=fake),
                mock.patch.object(coll_mod.publish_mod, "upload", fake_upload),
                mock.patch.object(coll_mod, "_run_to_translated", fail_for_missing),
            ):
                result = coll_mod.run_collection(
                    cfg, DomainProfile.default(), "https://youtube.com/playlist?list=PLx",
                    dry_run=True,
                )

            self.assertEqual(len(result.done_parts), 1)
            self.assertEqual(len(result.failed_parts), 1)
            # 只投成功的那一集，不因为一集失败就整单放弃
            self.assertEqual(len(captured["paths"]), 1)
            self.assertEqual(result.bvid, "BV1PARTIAL")


if __name__ == "__main__":
    unittest.main()


class CollectionResumeTest(unittest.TestCase):
    """多 P 稿件的字幕必须按分 P 各自的 cid 推送。"""

    def test_pushes_subtitles_per_part_cid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = Config(home=home)
            cfg.ensure_dirs()
            store = Store(cfg.db_path)
            store.create_collection("PLr", "https://youtube.com/playlist?list=PLr")
            for index, vid in enumerate(("pa00000001", "pb00000002"), start=1):
                d = cfg.job_dir(vid)
                (d / "zh.srt").write_text(
                    "1\n00:00:00,000 --> 00:00:01,000\n中文\n", encoding="utf-8"
                )
                (d / "en.srt").write_text(
                    "1\n00:00:00,000 --> 00:00:01,000\nEnglish\n", encoding="utf-8"
                )
                store.create_part("PLr", index, vid, f"https://youtu.be/{vid}")
                store.advance(vid, State.PUBLISHED, "seed", bvid="BV1RESUME")
            store.advance_collection("PLr", State.PUBLISHED, "已投稿", bvid="BV1RESUME")
            store.close()

            pushed: list[tuple[int | None, list[str]]] = []

            class FakeBili:
                def __init__(self, *a, **k): ...
                def __enter__(self): return self
                def __exit__(self, *a): ...
                def check_login(self): return {"uname": "x"}
                def archive_parts(self, bvid): return [(1, 9001), (1, 9002)]
                def push_subtitles(self, bvid, tracks, cid=None):
                    pushed.append((cid, [t[1] for t in tracks]))
                    return [{"lan": t[1]} for t in tracks], 1, cid

            with (
                mock.patch.object(coll_mod, "BiliClient", FakeBili),
                mock.patch.object(
                    coll_mod.Pipeline, "_await_review", lambda self, job, wait: True
                ),
            ):
                results = coll_mod.resume_collections(
                    cfg, DomainProfile.default(), ["PLr"], wait=True
                )

            # 两个分 P 各推一次，各用自己的 cid，都是中英双轨
            self.assertEqual(pushed, [(9001, ["zh", "en"]), (9002, ["zh", "en"])])
            self.assertEqual(results[0].state, State.DONE)

            store = Store(cfg.db_path)
            try:
                parts = store.parts("PLr")
                self.assertEqual([p.cid for p in parts], [9001, 9002])
                self.assertTrue(all(p.state == State.DONE for p in parts))
            finally:
                store.close()

    def test_skips_parts_already_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = Config(home=home)
            cfg.ensure_dirs()
            store = Store(cfg.db_path)
            store.create_collection("PLd", "https://youtube.com/playlist?list=PLd")
            store.create_part("PLd", 1, "done0000001", "https://youtu.be/d1")
            store.advance("done0000001", State.DONE, "已完成")
            store.advance_collection("PLd", State.PUBLISHED, "已投稿", bvid="BV1DONE")
            store.close()

            pushed: list = []

            class FakeBili:
                def __init__(self, *a, **k): ...
                def __enter__(self): return self
                def __exit__(self, *a): ...
                def check_login(self): return {"uname": "x"}
                def archive_parts(self, bvid): return [(1, 9001)]
                def push_subtitles(self, bvid, tracks, cid=None):
                    pushed.append(cid)
                    return [], 1, cid

            with (
                mock.patch.object(coll_mod, "BiliClient", FakeBili),
                mock.patch.object(
                    coll_mod.Pipeline, "_await_review", lambda self, job, wait: True
                ),
            ):
                coll_mod.resume_collections(cfg, DomainProfile.default(), ["PLd"])

            # 已完成的分 P 不该再推一遍（B 站会返回 79001）
            self.assertEqual(pushed, [])
