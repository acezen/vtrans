"""并行编排的桩测：不碰网络，只验并发与失败隔离的行为。

跑法：`.venv/bin/python -m unittest discover -s tests -v`
"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from vtrans import runner
from vtrans.config import Config
from vtrans.domain import DomainProfile
from vtrans.state import Job, State, Store


class RunManyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.config = Config(home=Path(self.tmp.name))
        self.profile = DomainProfile.default()
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _fake_resolve(self, config: Config, url: str) -> str:
        # 让每条地址解析出稳定的 11 位 ID
        if "broken" in url:
            raise RuntimeError("yt-dlp 无法解析地址")
        return f"vid{abs(hash(url)) % 10**8:08d}"[:11]

    def _run_patch(self):
        """把 Pipeline.run 换成桩；闭包绑定测试实例，mock 的 self 是 Pipeline。"""
        test = self

        def fake_run(pipeline, url, dry_run=False):
            return test._fake_run(url)

        return mock.patch.object(runner.Pipeline, "run", fake_run)

    def _fake_run(self, url: str, dry_run: bool = False) -> Job:
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.05)
        video_id = self._fake_resolve(self.config, url)
        store = Store(self.config.db_path)
        try:
            job = store.get(video_id) or store.create(video_id, url)
            store.advance(video_id, State.DONE, "桩完成")
            job = store.get(video_id)
        finally:
            store.close()
        with self.lock:
            self.active -= 1
        assert job is not None
        return job

    def test_runs_in_parallel_and_keeps_input_order(self) -> None:
        urls = [f"https://youtu.be/a{i}" for i in range(4)]
        with (
            mock.patch.object(runner.fetch_mod, "resolve_video_id", self._fake_resolve),
            self._run_patch(),
        ):
            results = runner.run_many(self.config, self.profile, urls, jobs=4)

        self.assertEqual([r.source_url for r in results], urls)
        self.assertTrue(all(r.state == State.DONE for r in results))
        self.assertGreater(self.peak, 1, "并发没有真正发生")

    def test_one_failure_does_not_stop_others(self) -> None:
        urls = ["https://youtu.be/ok1", "https://youtu.be/broken", "https://youtu.be/ok2"]
        with (
            mock.patch.object(runner.fetch_mod, "resolve_video_id", self._fake_resolve),
            self._run_patch(),
        ):
            results = runner.run_many(self.config, self.profile, urls, jobs=3)

        self.assertEqual(len(results), 3)
        self.assertIsNotNone(results[1].error)
        self.assertEqual(results[0].state, State.DONE)
        self.assertEqual(results[2].state, State.DONE)

    def test_duplicate_urls_run_once(self) -> None:
        url = "https://youtu.be/same"
        calls: list[str] = []

        test = self

        def counting_run(pipeline, target, dry_run=False):
            calls.append(target)
            return test._fake_run(target)

        with (
            mock.patch.object(runner.fetch_mod, "resolve_video_id", self._fake_resolve),
            mock.patch.object(runner.Pipeline, "run", counting_run),
        ):
            results = runner.run_many(self.config, self.profile, [url, url], jobs=2)

        self.assertEqual(len(calls), 1, "重复地址不该跑第二遍")
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].video_id, results[1].video_id)

    def test_jobs_one_is_serial(self) -> None:
        urls = [f"https://youtu.be/s{i}" for i in range(3)]
        with (
            mock.patch.object(runner.fetch_mod, "resolve_video_id", self._fake_resolve),
            self._run_patch(),
        ):
            runner.run_many(self.config, self.profile, urls, jobs=1)
        self.assertEqual(self.peak, 1, "jobs=1 时应串行")


class StoreConcurrencyTest(unittest.TestCase):
    def test_concurrent_writes_share_one_connection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.db")
            errors: list[Exception] = []

            def worker(index: int) -> None:
                try:
                    for _ in range(20):
                        video_id = f"v{index:03d}"
                        store.create(video_id, f"https://youtu.be/{video_id}")
                        store.advance(video_id, State.DONE, "ok")
                        store.get(video_id)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(errors, [])
            self.assertEqual(len(store.list()), 6)
            store.close()


if __name__ == "__main__":
    unittest.main()


class ResumeManyTest(unittest.TestCase):
    def test_resume_parallel_isolates_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(home=Path(tmp))
            config.ensure_dirs()
            store = Store(config.db_path)
            ids = ["good1", "bad1", "good2"]
            for vid in ids:
                store.create(vid, f"https://youtu.be/{vid}")
                store.advance(vid, State.PUBLISHED, "seed", bvid=f"BV{vid}")
            store.close()

            def fake_resume(self, video_id=None, wait=False):
                job = self.store.get(video_id)
                if video_id == "bad1":
                    raise RuntimeError("推字幕失败")
                self.store.advance(video_id, State.DONE, "桩完成")
                job = self.store.get(video_id)
                assert job is not None
                return [job]

            with mock.patch.object(runner.Pipeline, "resume", fake_resume):
                results = runner.resume_many(config, None, ids, jobs=3)

            self.assertEqual([r.video_id for r in results], ids)
            self.assertEqual(results[0].state, State.DONE)
            self.assertIsNotNone(results[1].error)
            self.assertEqual(results[2].state, State.DONE)

            store = Store(config.db_path)
            try:
                self.assertEqual(store.get("bad1").state, State.FAILED)
            finally:
                store.close()

    def test_resume_picks_pending_jobs_when_no_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(home=Path(tmp))
            config.ensure_dirs()
            store = Store(config.db_path)
            store.create("pend", "https://youtu.be/pend")
            store.advance("pend", State.PUBLISHED, "seed", bvid="BVpend")
            store.create("done", "https://youtu.be/done")
            store.advance("done", State.DONE, "已完成")
            store.close()

            def fake_resume(self, video_id=None, wait=False):
                self.store.advance(video_id, State.DONE, "桩完成")
                job = self.store.get(video_id)
                assert job is not None
                return [job]

            with mock.patch.object(runner.Pipeline, "resume", fake_resume):
                results = runner.resume_many(config, None, None, jobs=2)

            self.assertEqual([r.video_id for r in results], ["pend"])
