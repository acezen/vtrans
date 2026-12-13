"""播放列表 / 多 P 的桩测：不碰网络，只验展开、标题、分 P 命名与投稿参数。

跑法：`.venv/bin/python -m unittest discover -s tests -v`
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from vtrans import collection as coll_mod
from vtrans import playlist as pl_mod
from vtrans import publish as pub
from vtrans.config import Config
from vtrans.domain import DomainProfile
from vtrans.state import CollectionState, State, Store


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
    def test_part_title_strips_prefix_and_has_no_index(self) -> None:
        entry = pl_mod.PlaylistEntry("vid1", "English Title", "https://y.be/vid1", 3)
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            (job_dir / "meta_zh.json").write_text(
                json.dumps({"title": "【中英双字幕】肩部热身"}), encoding="utf-8"
            )
            from vtrans.state import Job

            job = Job("vid1", "https://y.be/vid1", State.TRANSLATED)
            self.assertEqual(
                coll_mod._part_title(entry, job, job_dir), "肩部热身"
            )

    def test_falls_back_to_english_when_untranslated(self) -> None:
        entry = pl_mod.PlaylistEntry("vid1", "English Title", "https://y.be/vid1", 1)
        from vtrans.state import Job

        job = Job("vid1", "https://y.be/vid1", State.SUBTITLED)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                coll_mod._part_title(entry, job, Path(tmp)), "English Title"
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
        store.advance_collection(
            "PLx", CollectionState.PENDING, "seed", title="测试列表"
        )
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

            appended: list[list[Path]] = []

            def fake_upload(config, path, **kw):
                # 首 P 单独投，建稿件
                captured["paths"] = [path]
                captured["kw"] = kw
                return "BV1MULTIPART"

            def fake_append(config, bvid, paths, **kw):
                appended.append(list(paths))

            with (
                mock.patch.object(coll_mod.playlist_mod, "expand", return_value=fake),
                mock.patch.object(coll_mod.publish_mod, "upload", fake_upload),
                mock.patch.object(coll_mod.publish_mod, "append_parts", fake_append),
                mock.patch.object(coll_mod, "_finish_published", lambda *a, **k: coll_mod._result_from_store(k.get("store") or Store(cfg.db_path), coll_mod.Collection("PLx", fake.url, CollectionState.PUBLISHED, bvid="BV1MULTIPART"))),
                mock.patch.object(coll_mod.time, "sleep"),
            ):
                result = coll_mod.run_collection(
                    cfg, DomainProfile.default(), "https://youtube.com/playlist?list=PLx",
                )

            # 首 P 单独投（不一次带全部文件，否则 601），其余逐个 append
            self.assertEqual(len(captured["paths"]), 1)
            self.assertEqual(captured["paths"][0].name, "第1集.mp4")
            self.assertEqual(len(appended), 1)
            self.assertEqual([p.name for p in appended[0]], ["第2集.mp4"])
            self.assertIn("共 2 P", captured["kw"]["title"])
            self.assertEqual(result.bvid, "BV1MULTIPART")

    def test_dry_run_uploads_nothing(self) -> None:
        """dry-run 不能真的上传，也不能 append。"""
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
            appended: list = []
            with (
                mock.patch.object(coll_mod.playlist_mod, "expand", return_value=fake),
                mock.patch.object(
                    coll_mod.publish_mod, "upload", lambda *a, **k: "DRY_RUN"
                ),
                mock.patch.object(
                    coll_mod.publish_mod,
                    "append_parts",
                    lambda *a, **k: appended.append(a),
                ),
            ):
                coll_mod.run_collection(
                    cfg,
                    DomainProfile.default(),
                    "https://youtube.com/playlist?list=PLx",
                    dry_run=True,
                )
            self.assertEqual(appended, [], "dry-run 不该 append")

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

            def fake_upload(config, path, **kw):
                captured["paths"] = [path]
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
            # 默认 require_all：没齐就不投，一个 upload 都不该发生
            self.assertNotIn("paths", captured)
            self.assertIsNone(result.bvid)
            self.assertEqual(result.state, CollectionState.PREPARING)

    def test_require_all_false_publishes_ready_parts(self) -> None:
        """显式关掉闸门时才允许投部分分 P。"""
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
            store = Store(cfg.db_path)
            store.create_part("PLx", 2, "ccccccc3333", "https://youtu.be/c")
            store.close()

            captured: dict = {}

            def fake_upload(config, path, **kw):
                captured["paths"] = [path]
                return "BV1PARTIAL"

            real_run = coll_mod._run_to_translated

            def fail_for_missing(pipeline, store, entry):
                if entry.video_id == "ccccccc3333":
                    raise RuntimeError("下载失败：桩")
                return real_run(pipeline, store, entry)

            appended: list = []

            with (
                mock.patch.object(coll_mod.playlist_mod, "expand", return_value=fake),
                mock.patch.object(coll_mod.publish_mod, "upload", fake_upload),
                mock.patch.object(
                    coll_mod.publish_mod,
                    "append_parts",
                    lambda *a, **k: appended.append(a),
                ),
                mock.patch.object(coll_mod, "_run_to_translated", fail_for_missing),
                mock.patch.object(coll_mod.time, "sleep"),
            ):
                result = coll_mod.run_collection(
                    cfg,
                    DomainProfile.default(),
                    "https://youtube.com/playlist?list=PLx",
                    dry_run=True,
                    require_all=False,
                )

            self.assertEqual(len(captured["paths"]), 1)
            self.assertEqual(appended, [], "只有一个分 P 时不该 append")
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
            store.advance_collection(
                "PLr", CollectionState.PUBLISHED, "已投稿", bvid="BV1RESUME"
            )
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
            self.assertEqual(results[0].state, CollectionState.DONE)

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
            store.advance_collection(
                "PLd", CollectionState.PUBLISHED, "已投稿", bvid="BV1DONE"
            )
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


class CollectionAsTaskTest(unittest.TestCase):
    """整个播放列表是一个任务，不是一个视频一个任务。"""

    def _cfg(self, tmp: str) -> Config:
        cfg = Config(home=Path(tmp))
        cfg.ensure_dirs()
        return cfg

    def _fake_playlist(self, count: int) -> pl_mod.Playlist:
        entries = [
            pl_mod.PlaylistEntry(f"vid{i:08d}", f"标题{i}", f"https://youtu.be/v{i}", i)
            for i in range(1, count + 1)
        ]
        return pl_mod.Playlist("PLtask", "任务测试", "Chan", entries)

    def _prepare_stub(self, cfg: Config, succeed: int):
        def fake_prepare(config, profile, store, playlist, *, jobs):
            out = []
            for e in playlist.entries:
                ok = e.index <= succeed
                d = cfg.job_dir(e.video_id)
                if ok:
                    (d / f"{e.video_id}.mp4").write_bytes(b"stub")
                    (d / "cover.jpg").write_bytes(b"c")
                    (d / "meta.json").write_text(
                        json.dumps({"video_path": str(d / f"{e.video_id}.mp4")}),
                        encoding="utf-8",
                    )
                    (d / "meta_zh.json").write_text(
                        json.dumps({"title": f"【中英双字幕】第{e.index}集", "desc": "d"}),
                        encoding="utf-8",
                    )
                # 真实实现会把状态落库，桩也要照做，否则进度与状态不一致
                store.create_part("PLtask", e.index, e.video_id, e.url)
                if ok:
                    store.advance(e.video_id, State.TRANSLATED, "桩：就绪")
                else:
                    store.fail(e.video_id, "桩：失败")
                out.append(
                    coll_mod.PartOutcome(
                        video_id=e.video_id,
                        part_index=e.index,
                        title=f"第{e.index}集",
                        ok=ok,
                        error=None if ok else "桩：失败",
                        job_dir=d,
                        video_path=d / f"{e.video_id}.mp4" if ok else None,
                    )
                )
            return out

        return fake_prepare

    def test_collection_id_is_the_task_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp)
            fake = self._fake_playlist(3)
            with (
                mock.patch.object(coll_mod.playlist_mod, "expand", return_value=fake),
                mock.patch.object(coll_mod, "_prepare_parts", self._prepare_stub(cfg, 3)),
                mock.patch.object(
                    coll_mod.publish_mod, "upload", lambda *a, **k: "BV1TASK"
                ),
            ):
                result = coll_mod.run_collection(
                    cfg, DomainProfile.default(), fake.url, dry_run=True
                )
            # 任务 ID 是播放列表 ID，不是任何 video_id
            self.assertEqual(result.collection_id, "PLtask")
            self.assertNotIn(result.collection_id, [p.video_id for p in result.parts])

    def test_gate_blocks_publish_until_all_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp)
            fake = self._fake_playlist(4)
            called: list = []
            with (
                mock.patch.object(coll_mod.playlist_mod, "expand", return_value=fake),
                mock.patch.object(coll_mod, "_prepare_parts", self._prepare_stub(cfg, 2)),
                mock.patch.object(
                    coll_mod.publish_mod,
                    "upload",
                    lambda *a, **k: called.append(1) or "BV1NOPE",
                ),
            ):
                result = coll_mod.run_collection(
                    cfg, DomainProfile.default(), fake.url, dry_run=True
                )
            self.assertEqual(result.state, CollectionState.PREPARING)
            self.assertEqual(called, [], "没齐就不该投稿")
            self.assertIsNone(result.bvid)
            # 进度落库，status 能显示 2/4
            store = Store(cfg.db_path)
            try:
                c = store.get_collection("PLtask")
                self.assertEqual((c.total, c.ready, c.failed), (4, 2, 2))
                self.assertEqual(c.progress, "2/4")
            finally:
                store.close()

    def test_rerun_skips_already_prepared_parts(self) -> None:
        """重跑不该把译好的打回 pending。"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp)
            fake = self._fake_playlist(2)
            store = Store(cfg.db_path)
            store.create_collection("PLtask", fake.url)
            store.create_part("PLtask", 1, "vid00000001", "https://youtu.be/v1")
            store.advance("vid00000001", State.TRANSLATED, "已译")
            store.close()

            with mock.patch.object(
                coll_mod.playlist_mod, "expand", return_value=fake
            ):
                coll_mod._ensure_collection(Store(cfg.db_path), fake)

            store = Store(cfg.db_path)
            try:
                job = store.get("vid00000001")
                self.assertEqual(job.state, State.TRANSLATED)
                self.assertEqual(job.collection_id, "PLtask")
            finally:
                store.close()

    def test_retry_resets_only_failed_parts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp)
            store = Store(cfg.db_path)
            store.create_collection("PLr", "https://youtube.com/playlist?list=PLr")
            store.create_part("PLr", 1, "good0000001", "https://youtu.be/g")
            store.advance("good0000001", State.TRANSLATED, "已译")
            store.create_part("PLr", 2, "bad00000002", "https://youtu.be/b")
            store.fail("bad00000002", "下载失败")
            store.advance_collection("PLr", CollectionState.PREPARING, "有失败")

            target = coll_mod.retry_collection(store, "PLr")

            self.assertEqual(target, CollectionState.PREPARING)
            self.assertEqual(store.get("good0000001").state, State.TRANSLATED)
            self.assertEqual(store.get("bad00000002").state, State.PENDING)
            store.close()

    def test_retry_leaves_published_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp)
            store = Store(cfg.db_path)
            store.create_collection("PLp", "https://youtube.com/playlist?list=PLp")
            store.advance_collection(
                "PLp", CollectionState.PUBLISHED, "已投稿", bvid="BV1KEEP"
            )
            # 已投稿的集合不能回退，否则会重复投稿
            self.assertEqual(
                coll_mod.retry_collection(store, "PLp"), CollectionState.PUBLISHED
            )
            store.close()

    def test_resume_many_ignores_collection_parts(self) -> None:
        """集合的分 P 不能被子任务的 resume 抓走。"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp)
            store = Store(cfg.db_path)
            store.create_collection("PLc", "https://youtube.com/playlist?list=PLc")
            store.create_part("PLc", 1, "part0000001", "https://youtu.be/p")
            store.advance("part0000001", State.PUBLISHED, "已投稿", bvid="BV1P")
            store.close()

            from vtrans import runner as runner_mod

            with mock.patch.object(
                runner_mod.Pipeline, "resume", lambda *a, **k: []
            ):
                results = runner_mod.resume_many(cfg, None, None, jobs=2)
            self.assertEqual(results, [], "分 P 不该被当成独立任务推进")


class SubtitleGateTest(unittest.TestCase):
    """字幕请求要串行且有间隔——3 路并发能打出一半 429。"""

    def test_interval_is_enforced_between_calls(self) -> None:
        import time

        from vtrans import gate

        gate.configure(subtitles=1, subtitle_interval=0.15)
        stamps: list[float] = []

        def worker() -> None:
            with gate.subtitles():
                stamps.append(time.monotonic())

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        stamps.sort()
        gaps = [b - a for a, b in zip(stamps, stamps[1:], strict=False)]
        # 每次请求之间至少隔一个间隔（留一点调度余量）
        self.assertTrue(all(g >= 0.12 for g in gaps), f"间隔不足：{gaps}")

    def test_serial_by_default(self) -> None:
        from vtrans import gate

        gate.configure(subtitles=1, subtitle_interval=0)
        active = 0
        peak = 0
        lock = threading.Lock()

        def worker() -> None:
            nonlocal active, peak
            with gate.subtitles():
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.02)
                with lock:
                    active -= 1

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(peak, 1, "字幕请求应串行")


class SubtitleFallbackTest(unittest.TestCase):
    """en 挂了要能落到 en-orig，而不是整单失败。"""

    def test_falls_back_to_next_language(self) -> None:
        from vtrans import fetch as fetch_mod

        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            cfg = Config(home=job_dir)
            attempts: list[str] = []

            def fake_run(cmd, **kw):
                lang = cmd[cmd.index("--sub-langs") + 1]
                attempts.append(lang)
                # 前两个语言失败，第三个成功
                if len(attempts) < 3:
                    return mock.Mock(returncode=1, stderr="ERROR: 429 Too Many Requests")
                (job_dir / f"vid.en-GB.json3").write_text('{"events":[]}', encoding="utf-8")
                return mock.Mock(returncode=0, stderr="")

            with (
                mock.patch.object(fetch_mod.subprocess, "run", fake_run),
                mock.patch.object(fetch_mod.time, "sleep"),
            ):
                fetch_mod._download_subtitles(
                    cfg, "https://youtu.be/vid", "vid", job_dir
                )

            self.assertEqual(attempts, ["en", "en-orig", "en-US"])
            self.assertIsNotNone(fetch_mod._find_subtitle(job_dir, "vid"))

    def test_raises_when_all_languages_fail(self) -> None:
        from vtrans import fetch as fetch_mod

        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            cfg = Config(home=job_dir)

            def fake_run(cmd, **kw):
                return mock.Mock(returncode=1, stderr="ERROR: 429 Too Many Requests")

            with (
                mock.patch.object(fetch_mod.subprocess, "run", fake_run),
                mock.patch.object(fetch_mod.time, "sleep"),
            ):
                with self.assertRaises(fetch_mod.FetchError) as ctx:
                    fetch_mod._download_subtitles(
                        cfg, "https://youtu.be/vid", "vid", job_dir
                    )
            # 报错要说明视频已下载，重试只抓字幕
            self.assertIn("视频已下载完成", str(ctx.exception))

    def test_skips_when_subtitle_already_present(self) -> None:
        from vtrans import fetch as fetch_mod

        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            cfg = Config(home=job_dir)
            (job_dir / "vid.en.json3").write_text('{"events":[]}', encoding="utf-8")
            called: list = []

            def fake_run(cmd, **kw):
                called.append(cmd)
                return mock.Mock(returncode=0, stderr="")

            with (
                mock.patch.object(fetch_mod.subprocess, "run", fake_run),
                mock.patch.object(fetch_mod.time, "sleep"),
            ):
                fetch_mod._download_subtitles(
                    cfg, "https://youtu.be/vid", "vid", job_dir
                )
            self.assertEqual(called, [], "已有字幕不该再请求")


class DownloadSplitTest(unittest.TestCase):
    """视频与字幕分开下：字幕失败不该丢掉已下载的视频。"""

    def test_video_survives_subtitle_failure(self) -> None:
        from vtrans import fetch as fetch_mod

        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            cfg = Config(home=job_dir)
            video_id = "vid00000001"

            def fake_run(cmd, **kw):
                joined = " ".join(cmd)
                if "--skip-download" in cmd:
                    return mock.Mock(returncode=1, stderr="ERROR: 429 Too Many Requests")
                # 视频阶段：造出文件
                (job_dir / f"{video_id}.mp4").write_bytes(b"video")
                (job_dir / f"{video_id}.info.json").write_text(
                    json.dumps({"title": "T", "duration": 1}), encoding="utf-8"
                )
                return mock.Mock(returncode=0, stderr="")

            with mock.patch.object(fetch_mod.subprocess, "run", fake_run):
                with self.assertRaises(fetch_mod.FetchError):
                    fetch_mod.download(cfg, "https://youtu.be/x", video_id)

            # 字幕失败，但视频已经落盘，重试不必重下
            self.assertTrue((job_dir / f"{video_id}.mp4").exists())

    def test_skips_video_when_present(self) -> None:
        from vtrans import fetch as fetch_mod

        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            cfg = Config(home=job_dir)
            video_id = "vid00000002"
            (job_dir / f"{video_id}.mp4").write_bytes(b"v")
            (job_dir / f"{video_id}.info.json").write_text("{}", encoding="utf-8")

            calls: list[list[str]] = []

            def fake_run(cmd, **kw):
                calls.append(list(cmd))
                return mock.Mock(returncode=0, stderr="")

            with mock.patch.object(fetch_mod.subprocess, "run", fake_run):
                fetch_mod._download_video(cfg, "https://youtu.be/x", video_id, job_dir)
            self.assertEqual(calls, [], "视频已在盘上就不该再请求")
