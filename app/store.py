"""SQLite 持久化：节目、调序记录及由记录重放出的当前顺序。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .schedule import MoveError, replay_moves

SCHEMA = """
CREATE TABLE IF NOT EXISTS programs (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    initial_position INTEGER NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS reorders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    program_ids TEXT NOT NULL,
    before_program_id INTEGER NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1)),
    created_at TEXT NOT NULL
);

-- 场务报上的最后一个已演完节目；至多一行。节目编号为 NULL 表示尚未开场。
CREATE TABLE IF NOT EXISTS performance_marker (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_performed_program_id INTEGER,
    updated_at TEXT NOT NULL
);
"""


class StateInconsistent(RuntimeError):
    """已落库的调序记录无法重放（正常情况下不应发生）。"""


@dataclass(frozen=True)
class StoredMove:
    reorder_id: int
    program_ids: list[int]
    before_program_id: int
    revoked: bool
    created_at: str


@dataclass(frozen=True)
class ScheduleState:
    initialized: bool
    initial_order: list[int]
    order: list[int]
    titles: dict[int, str]
    active_moves: list[StoredMove]
    all_moves: list[StoredMove]
    last_performed_program_id: int | None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db(database_path: str) -> None:
    Path(database_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    with connect(database_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)


@contextmanager
def connect(database_path: str) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(database_path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    try:
        yield conn
    finally:
        conn.close()


def _row_to_move(row: sqlite3.Row) -> StoredMove:
    return StoredMove(
        reorder_id=row["id"],
        program_ids=list(json.loads(row["program_ids"])),
        before_program_id=row["before_program_id"],
        revoked=bool(row["revoked"]),
        created_at=row["created_at"],
    )


def load_state(conn: sqlite3.Connection) -> ScheduleState:
    program_rows = conn.execute(
        "SELECT id, title FROM programs ORDER BY initial_position"
    ).fetchall()
    if not program_rows:
        return ScheduleState(
            initialized=False,
            initial_order=[],
            order=[],
            titles={},
            active_moves=[],
            all_moves=[],
            last_performed_program_id=None,
        )

    initial_order = [row["id"] for row in program_rows]
    titles = {row["id"]: row["title"] for row in program_rows}
    move_rows = conn.execute(
        "SELECT id, program_ids, before_program_id, revoked, created_at "
        "FROM reorders ORDER BY id"
    ).fetchall()
    all_moves = [_row_to_move(row) for row in move_rows]
    active_moves = [move for move in all_moves if not move.revoked]

    order, error = replay_moves(
        initial_order,
        [
            (move.reorder_id, move.program_ids, move.before_program_id)
            for move in active_moves
        ],
    )
    if error is not None:
        raise StateInconsistent(_describe_replay_error(error))
    assert order is not None

    marker_row = conn.execute(
        "SELECT last_performed_program_id FROM performance_marker WHERE id = 1"
    ).fetchone()
    last_performed: int | None = None
    if marker_row is not None and marker_row["last_performed_program_id"] is not None:
        candidate = int(marker_row["last_performed_program_id"])
        # 标记按节目编号保存；若节目单被重录导致编号消失，按未开场处理。
        if candidate in titles:
            last_performed = candidate

    return ScheduleState(
        initialized=True,
        initial_order=initial_order,
        order=order,
        titles=titles,
        active_moves=active_moves,
        all_moves=all_moves,
        last_performed_program_id=last_performed,
    )


def _describe_replay_error(error: MoveError) -> str:
    return f"调序记录 #{error.reorder_id} 无法重放：{error.message}"


def insert_programs(
    conn: sqlite3.Connection, programs: list[tuple[int, str]]
) -> None:
    conn.executemany(
        "INSERT INTO programs (id, title, initial_position) VALUES (?, ?, ?)",
        [
            (program_id, title, position)
            for position, (program_id, title) in enumerate(programs)
        ],
    )


def insert_move(
    conn: sqlite3.Connection,
    program_ids: list[int],
    before_program_id: int,
) -> StoredMove:
    created_at = now_iso()
    cursor = conn.execute(
        "INSERT INTO reorders (program_ids, before_program_id, revoked, created_at) "
        "VALUES (?, ?, 0, ?)",
        (json.dumps(program_ids), before_program_id, created_at),
    )
    return StoredMove(
        reorder_id=int(cursor.lastrowid),
        program_ids=list(program_ids),
        before_program_id=before_program_id,
        revoked=False,
        created_at=created_at,
    )


def mark_revoked(conn: sqlite3.Connection, reorder_id: int) -> None:
    updated = conn.execute(
        "UPDATE reorders SET revoked = 1 WHERE id = ? AND revoked = 0",
        (reorder_id,),
    )
    if updated.rowcount != 1:
        raise StateInconsistent(f"调序 #{reorder_id} 撤回时状态已变化")



def set_performed_marker(
    conn: sqlite3.Connection, last_performed_program_id: int
) -> None:
    conn.execute(
        "INSERT INTO performance_marker (id, last_performed_program_id, updated_at) "
        "VALUES (1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET "
        "last_performed_program_id = excluded.last_performed_program_id, "
        "updated_at = excluded.updated_at",
        (last_performed_program_id, now_iso()),
    )


def clear_performed_marker(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM performance_marker WHERE id = 1")
