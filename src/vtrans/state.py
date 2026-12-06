"""SQLite 状态机：记录每个视频走到哪个阶段，支持断点续跑。"""

from __future__ import annotations

import sqlite3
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
    video_id     TEXT PRIMARY KEY,
    source_url   TEXT NOT NULL,
    state        TEXT NOT NULL,
    title        TEXT,
    bvid         TEXT,
    aid          INTEGER,
    cid          INTEGER,
    error        TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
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

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Job:
        return cls(
            video_id=row["video_id"],
            source_url=row["source_url"],
            state=State(row["state"]),
            title=row["title"],
            bvid=row["bvid"],
            aid=row["aid"],
            cid=row["cid"],
            error=row["error"],
        )


class Store:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def create(self, video_id: str, source_url: str) -> Job:
        now = _now()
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

    def get(self, video_id: str) -> Job | None:
        row = self.conn.execute("SELECT * FROM jobs WHERE video_id=?", (video_id,)).fetchone()
        return Job.from_row(row) if row else None

    def list(self) -> list[Job]:
        rows = self.conn.execute("SELECT * FROM jobs ORDER BY created_at DESC").fetchall()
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
        self.conn.execute(
            "UPDATE jobs SET aid=?, cid=?, updated_at=? WHERE video_id=?",
            (aid, cid, _now(), video_id),
        )
        self.conn.commit()

    def fail(self, video_id: str, error: str) -> None:
        now = _now()
        self.conn.execute(
            "UPDATE jobs SET state=?, error=?, updated_at=? WHERE video_id=?",
            (State.FAILED.value, error, now, video_id),
        )
        self.conn.execute(
            "INSERT INTO events (video_id, state, note, created_at) VALUES (?, ?, ?, ?)",
            (video_id, State.FAILED.value, error, now),
        )
        self.conn.commit()

    def events(self, video_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT state, note, created_at FROM events WHERE video_id=? ORDER BY id",
            (video_id,),
        ).fetchall()

    def close(self) -> None:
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
