"""SQLite 状态机：记录每个视频走到哪个阶段，支持断点续跑。

两层结构：

- `jobs`：单个视频，pending → fetched → subtitled → translated → published → done
- `collections`：一个播放列表投成一个多 P 稿件。视频各自跑完翻译后，
  由集合统一投稿，再按分 P 推送字幕。

普通单视频任务 `collection_id` 为空，行为与以前完全一致。
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path


class State(StrEnum):
    PENDING = "pending"
    FETCHED = "fetched"
    SUBTITLED = "subtitled"
    TRANSLATED = "translated"
    PUBLISHED = "published"  # 已投稿，等待审核
    SUBTITLE_PUSHED = "subtitle_pushed"
    DONE = "done"
    FAILED = "failed"


class CollectionState(StrEnum):
    """集合（一个播放列表 = 一个任务）的状态。

    和单视频的 `State` 分开：单视频是「一个稿件一个任务」，集合是
    「一个稿件多个分 P」，中间多了「准备中」和「就绪」两个阶段——
    这正是「等所有文件 ready 再一次性投放」的落点。
    """

    PENDING = "pending"      # 已展开，分 P 已登记
    PREPARING = "preparing"  # 各分 P 下载/翻译中
    READY = "ready"          # 全部分 P 就绪，待投稿
    PUBLISHED = "published"  # 已投稿，等审核
    DONE = "done"            # 字幕已推完
    FAILED = "failed"


# 阶段推进顺序；resume 时据此决定下一步
ORDER = [
    State.PENDING,
    State.FETCHED,
    State.SUBTITLED,
    State.TRANSLATED,
    State.PUBLISHED,
    State.SUBTITLE_PUSHED,
    State.DONE,
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    video_id      TEXT PRIMARY KEY,
    source_url    TEXT NOT NULL,
    state         TEXT NOT NULL,
    title         TEXT,
    bvid          TEXT,
    aid           INTEGER,
    cid           INTEGER,
    error         TEXT,
    collection_id TEXT,
    part_index    INTEGER,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS collections (
    collection_id TEXT PRIMARY KEY,
    source_url    TEXT NOT NULL,
    title         TEXT,
    state         TEXT NOT NULL,
    bvid          TEXT,
    error         TEXT,
    total         INTEGER DEFAULT 0,
    ready         INTEGER DEFAULT 0,
    failed        INTEGER DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id   TEXT NOT NULL,
    state      TEXT NOT NULL,
    note       TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_video ON events(video_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass
class Job:
    video_id: str
    source_url: str
    state: State
    title: str | None = None
    bvid: str | None = None
    aid: int | None = None
    cid: int | None = None
    error: str | None = None
    collection_id: str | None = None
    part_index: int | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Job:
        keys = row.keys()
        return cls(
            video_id=row["video_id"],
            source_url=row["source_url"],
            state=State(row["state"]),
            title=row["title"],
            bvid=row["bvid"],
            aid=row["aid"],
            cid=row["cid"],
            error=row["error"],
            collection_id=row["collection_id"] if "collection_id" in keys else None,
            part_index=row["part_index"] if "part_index" in keys else None,
        )


@dataclass
class Collection:
    """一个播放列表任务。`collection_id` 就是它的任务 ID。"""

    collection_id: str
    source_url: str
    state: CollectionState
    title: str | None = None
    bvid: str | None = None
    error: str | None = None
    # 进度由 Store.collection_progress 从分 P 实际状态算出后填入，
    # 不从表里读缓存列。
    total: int = 0
    ready: int = 0
    failed: int = 0

    @property
    def progress(self) -> str:
        """`3/16` 这样的进度文案；没有分 P 时给空串。"""
        if not self.total:
            return ""
        return f"{self.ready}/{self.total}"

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Collection:
        return cls(
            collection_id=row["collection_id"],
            source_url=row["source_url"],
            state=CollectionState(row["state"]),
            title=row["title"],
            bvid=row["bvid"],
            error=row["error"],
        )


class Store:
    """任务表读写。

    并行跑多个视频时，多个工作线程共用一个连接（`check_same_thread=False`），
    所有访问都套 `_lock` 串行化。SQLite 的写锁本来就是进程级的，多连接反而
    会撞 `database is locked`，共用一个连接更稳。
    """

    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self.conn.executescript(SCHEMA)
            self._migrate()
            self.conn.commit()

    def _migrate(self) -> None:
        """给老库补上多 P 需要的列。

        `CREATE TABLE IF NOT EXISTS` 对已存在的表是空操作，所以升级路径必须
        显式 ALTER。缺列时 `Job.from_row` 会退化成 None，不会炸。
        """
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(jobs)")}
        for name, ddl in (
            ("collection_id", "ALTER TABLE jobs ADD COLUMN collection_id TEXT"),
            ("part_index", "ALTER TABLE jobs ADD COLUMN part_index INTEGER"),
        ):
            if name not in columns:
                self.conn.execute(ddl)

        # 集合表的进度列。老库里的集合状态还是 State 的取值，
        # 这里顺手把 'translated' 之类不可能出现的值归到 pending。
        ccolumns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(collections)")
        }
        for name, ddl in (
            ("total", "ALTER TABLE collections ADD COLUMN total INTEGER DEFAULT 0"),
            ("ready", "ALTER TABLE collections ADD COLUMN ready INTEGER DEFAULT 0"),
            ("failed", "ALTER TABLE collections ADD COLUMN failed INTEGER DEFAULT 0"),
        ):
            if name not in ccolumns:
                self.conn.execute(ddl)
        valid = {s.value for s in CollectionState}
        for row in self.conn.execute("SELECT collection_id, state FROM collections"):
            if row["state"] not in valid:
                self.conn.execute(
                    "UPDATE collections SET state=? WHERE collection_id=?",
                    (CollectionState.PENDING.value, row["collection_id"]),
                )

    # ---------- 任务 ----------

    def create(self, video_id: str, source_url: str) -> Job:
        now = _now()
        with self._lock:
            self.conn.execute(
                "INSERT INTO jobs (video_id, source_url, state, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(video_id) DO UPDATE SET source_url=excluded.source_url",
                (video_id, source_url, State.PENDING.value, now, now),
            )
            self.conn.commit()
            job = self.get(video_id)
        assert job is not None
        return job

    def create_part(
        self, collection_id: str, part_index: int, video_id: str, source_url: str
    ) -> Job:
        """登记一个属于某集合的分 P。

        已存在的任务只补 collection_id / part_index，不重置状态——重复跑同一
        播放列表时不该把已翻译好的视频打回 pending。
        """
        now = _now()
        with self._lock:
            self.conn.execute(
                "INSERT INTO jobs"
                " (video_id, source_url, state, collection_id, part_index,"
                "  created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(video_id) DO UPDATE SET"
                "   source_url=excluded.source_url,"
                "   collection_id=excluded.collection_id,"
                "   part_index=excluded.part_index",
                (
                    video_id,
                    source_url,
                    State.PENDING.value,
                    collection_id,
                    part_index,
                    now,
                    now,
                ),
            )
            self.conn.commit()
            job = self.get(video_id)
        assert job is not None
        return job

    def get(self, video_id: str) -> Job | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM jobs WHERE video_id=?", (video_id,)
            ).fetchone()
        return Job.from_row(row) if row else None

    def list(self) -> list[Job]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC"
            ).fetchall()
        return [Job.from_row(r) for r in rows]

    def collection_progress(self, collection_id: str) -> tuple[int, int, int]:
        """(总数, 就绪数, 失败数)，从分 P 的实际状态算。

        不信 collections 表里的缓存列：中断、外部改动都会让缓存失真，
        而分 P 状态是唯一真相。
        """
        with self._lock:
            rows = self.conn.execute(
                "SELECT state FROM jobs WHERE collection_id=?", (collection_id,)
            ).fetchall()
        states = [State(r["state"]) for r in rows]
        ready = sum(
            1
            for st in states
            if st
            in (
                State.TRANSLATED,
                State.PUBLISHED,
                State.SUBTITLE_PUSHED,
                State.DONE,
            )
        )
        failed = sum(1 for st in states if st == State.FAILED)
        return len(states), ready, failed

    def parts(self, collection_id: str) -> list[Job]:
        """按分 P 顺序取集合成员。"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM jobs WHERE collection_id=? ORDER BY part_index",
                (collection_id,),
            ).fetchall()
        return [Job.from_row(r) for r in rows]

    def advance(self, video_id: str, state: State, note: str = "", **fields: object) -> None:
        """推进状态并记录事件。fields 可更新 title/bvid/aid/cid。"""
        now = _now()
        assignments = ["state=?", "updated_at=?", "error=NULL"]
        values: list[object] = [state.value, now]
        for key in ("title", "bvid", "aid", "cid"):
            if key in fields:
                assignments.append(f"{key}=?")
                values.append(fields[key])
        values.append(video_id)
        with self._lock:
            self.conn.execute(
                f"UPDATE jobs SET {', '.join(assignments)} WHERE video_id=?", values
            )
            self.conn.execute(
                "INSERT INTO events (video_id, state, note, created_at) VALUES (?, ?, ?, ?)",
                (video_id, state.value, note, now),
            )
            self.conn.commit()

    def set_ids(self, video_id: str, aid: int, cid: int) -> None:
        """只记 aid/cid，不动状态、不写事件。用于缓存稿件的分 P 信息。"""
        with self._lock:
            self.conn.execute(
                "UPDATE jobs SET aid=?, cid=?, updated_at=? WHERE video_id=?",
                (aid, cid, _now(), video_id),
            )
            self.conn.commit()

    def fail(self, video_id: str, error: str) -> None:
        now = _now()
        with self._lock:
            self.conn.execute(
                "UPDATE jobs SET state=?, error=?, updated_at=? WHERE video_id=?",
                (State.FAILED.value, error, now, video_id),
            )
            self.conn.execute(
                "INSERT INTO events (video_id, state, note, created_at) VALUES (?, ?, ?, ?)",
                (video_id, State.FAILED.value, error, now),
            )
            self.conn.commit()

    def collection_bvid(self, collection_id: str) -> str | None:
        """集合已建好的稿件 bvid（断点续传用）。"""
        with self._lock:
            row = self.conn.execute(
                "SELECT bvid FROM collections WHERE collection_id=?",
                (collection_id,),
            ).fetchone()
        return row["bvid"] if row and row["bvid"] else None

    def appended_parts(self, collection_id: str) -> set[str]:
        """已成功追加进稿件的分 P（video_id 集合）。

        用事件表记：追加成功就写一条 `appended` 事件。这样中断后重跑能跳过
        已追加的分 P，不必重新上传几百 MB。
        """
        with self._lock:
            rows = self.conn.execute(
                "SELECT video_id FROM events WHERE video_id IN"
                " (SELECT video_id FROM jobs WHERE collection_id=?)"
                " AND state=?",
                (collection_id, "appended"),
            ).fetchall()
        return {row["video_id"] for row in rows}

    def mark_appended(self, collection_id: str, video_id: str) -> None:
        """记一条「已追加」事件，不改变任务状态。"""
        with self._lock:
            self.conn.execute(
                "INSERT INTO events (video_id, state, note, created_at)"
                " VALUES (?, ?, ?, ?)",
                (video_id, "appended", f"已追加到集合 {collection_id}", _now()),
            )
            self.conn.commit()

    def events(self, video_id: str) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(
                "SELECT state, note, created_at FROM events WHERE video_id=? ORDER BY id",
                (video_id,),
            ).fetchall()

    # ---------- 集合（一个稿件多 P） ----------

    def create_collection(self, collection_id: str, source_url: str) -> Collection:
        now = _now()
        with self._lock:
            self.conn.execute(
                "INSERT INTO collections"
                " (collection_id, source_url, state, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(collection_id) DO UPDATE SET source_url=excluded.source_url",
                (collection_id, source_url, State.PENDING.value, now, now),
            )
            self.conn.commit()
            collection = self.get_collection(collection_id)
        assert collection is not None
        return collection

    def get_collection(self, collection_id: str) -> Collection | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM collections WHERE collection_id=?", (collection_id,)
            ).fetchone()
        if row is None:
            return None
        return self._with_progress(Collection.from_row(row))

    def list_collections(self) -> list[Collection]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM collections ORDER BY created_at DESC"
            ).fetchall()
        return [self._with_progress(Collection.from_row(r)) for r in rows]

    def _with_progress(self, collection: Collection) -> Collection:
        """填上从分 P 实际状态算出的进度。"""
        total, ready, failed = self.collection_progress(collection.collection_id)
        collection.total, collection.ready, collection.failed = total, ready, failed
        return collection

    def advance_collection(
        self,
        collection_id: str,
        state: CollectionState,
        note: str = "",
        **fields: object,
    ) -> None:
        now = _now()
        assignments = ["state=?", "updated_at=?", "error=NULL"]
        values: list[object] = [state.value, now]
        for key in ("title", "bvid", "total", "ready", "failed"):
            if key in fields:
                assignments.append(f"{key}=?")
                values.append(fields[key])
        values.append(collection_id)
        with self._lock:
            self.conn.execute(
                f"UPDATE collections SET {', '.join(assignments)}"
                " WHERE collection_id=?",
                values,
            )
            # 集合事件同样落 events，用集合 ID 作主键，`vtrans log` 能查
            self.conn.execute(
                "INSERT INTO events (video_id, state, note, created_at) VALUES (?, ?, ?, ?)",
                (collection_id, state.value, note, now),
            )
            self.conn.commit()

    def fail_collection(self, collection_id: str, error: str) -> None:
        now = _now()
        with self._lock:
            self.conn.execute(
                "UPDATE collections SET state=?, error=?, updated_at=?"
                " WHERE collection_id=?",
                (CollectionState.FAILED.value, error, now, collection_id),
            )
            self.conn.execute(
                "INSERT INTO events (video_id, state, note, created_at) VALUES (?, ?, ?, ?)",
                (collection_id, State.FAILED.value, error, now),
            )
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()


def next_state(state: State) -> State | None:
    """返回该状态之后应推进到的状态；终态返回 None。"""
    if state in (State.DONE, State.FAILED):
        return None
    try:
        idx = ORDER.index(state)
    except ValueError:
        return None
    return ORDER[idx + 1] if idx + 1 < len(ORDER) else None
