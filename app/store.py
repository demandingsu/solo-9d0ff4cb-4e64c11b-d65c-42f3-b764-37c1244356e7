"""SQLite 持久化：节目、当前位次、调序记录及已演标记。

当前顺序不再在每次请求时从调序记录重放，而是作为 ``programs.current_position``
随每次调序/撤回在同一事务里落库。读取当前顺序只需按位次排序节目，开销只与节目
数量有关，与调序历史长度无关。

调序记录（``reorders``）仍然完整保留，包括编号、创建时间和撤回状态；只有撤回
旧调序需要重算时才按历史重放，而且重放在写事务之外完成。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Sequence

from .schedule import MoveError, replay_moves

SCHEMA = """
CREATE TABLE IF NOT EXISTS programs (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    initial_position INTEGER NOT NULL UNIQUE,
    current_position INTEGER NOT NULL DEFAULT 0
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
    """已落库的数据无法解释（正常情况下不应发生）。"""


@dataclass(frozen=True)
class StoredMove:
    reorder_id: int
    program_ids: list[int]
    before_program_id: int
    revoked: bool
    created_at: str


@dataclass(frozen=True)
class ProgramState:
    """与调序历史无关的状态：读它不会扫描 ``reorders``。"""

    initialized: bool
    initial_order: list[int]
    order: list[int]
    titles: dict[int, str]
    last_performed_program_id: int | None


@dataclass(frozen=True)
class ScheduleState(ProgramState):
    """完整状态，供 /reorders 与撤回使用。"""

    active_moves: list[StoredMove]
    all_moves: list[StoredMove]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db(database_path: str) -> None:
    Path(database_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    with connect(database_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        _ensure_current_positions(conn)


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


def _ensure_current_positions(conn: sqlite3.Connection) -> None:
    """给旧数据卷补上 ``current_position``，必要时按历史重放一次。

    这一步只在启动时发生：旧库没有物化位次，必须从调序记录算出一次；之后所有
    请求都直接读 ``current_position``。整个迁移在一个写事务内完成，编号与撤回
    状态原样保留。
    """

    conn.execute("BEGIN IMMEDIATE")
    try:
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(programs)")
        }
        if "current_position" not in columns:
            try:
                conn.execute("ALTER TABLE programs ADD COLUMN current_position INTEGER")
            except sqlite3.OperationalError as exc:
                # 多个进程同时启动时可能已被别的进程加上；视为已完成。
                if "duplicate column" not in str(exc).lower():
                    raise

        rows = conn.execute(
            "SELECT id, current_position FROM programs ORDER BY initial_position"
        ).fetchall()
        if rows:
            positions = [row["current_position"] for row in rows]
            valid = all(position is not None for position in positions) and sorted(
                positions
            ) == list(range(len(rows)))
            if not valid:
                _rebuild_positions(conn)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _rebuild_positions(conn: sqlite3.Connection) -> None:
    initial_order = [
        row["id"]
        for row in conn.execute("SELECT id FROM programs ORDER BY initial_position")
    ]
    move_rows = conn.execute(
        "SELECT id, program_ids, before_program_id FROM reorders "
        "WHERE revoked = 0 ORDER BY id"
    ).fetchall()
    order, error = replay_moves(
        initial_order,
        [
            (row["id"], json.loads(row["program_ids"]), row["before_program_id"])
            for row in move_rows
        ],
    )
    if error is not None:
        raise StateInconsistent(f"迁移当前位次失败：{_describe_replay_error(error)}")
    assert order is not None
    write_positions(conn, order)


def _row_to_move(row: sqlite3.Row) -> StoredMove:
    return StoredMove(
        reorder_id=row["id"],
        program_ids=list(json.loads(row["program_ids"])),
        before_program_id=row["before_program_id"],
        revoked=bool(row["revoked"]),
        created_at=row["created_at"],
    )


def _read_marker(conn: sqlite3.Connection, titles: dict[int, str]) -> int | None:
    marker_row = conn.execute(
        "SELECT last_performed_program_id FROM performance_marker WHERE id = 1"
    ).fetchone()
    if marker_row is None or marker_row["last_performed_program_id"] is None:
        return None
    candidate = int(marker_row["last_performed_program_id"])
    # 标记按节目编号保存；若节目单被重录导致编号消失，按未开场处理。
    return candidate if candidate in titles else None


def load_program_state(conn: sqlite3.Connection) -> ProgramState:
    """读取节目与当前位次；不查询、不重放 ``reorders``。"""

    program_rows = conn.execute(
        "SELECT id, title, initial_position, current_position "
        "FROM programs ORDER BY initial_position"
    ).fetchall()
    if not program_rows:
        return ProgramState(
            initialized=False,
            initial_order=[],
            order=[],
            titles={},
            last_performed_program_id=None,
        )

    initial_order = [row["id"] for row in program_rows]
    titles = {row["id"]: row["title"] for row in program_rows}
    positions = [row["current_position"] for row in program_rows]
    if any(position is None for position in positions) or sorted(positions) != list(
        range(len(program_rows))
    ):
        raise StateInconsistent("当前位次不完整；请检查数据库迁移")
    order = [
        row["id"] for row in sorted(program_rows, key=lambda row: row["current_position"])
    ]
    return ProgramState(
        initialized=True,
        initial_order=initial_order,
        order=order,
        titles=titles,
        last_performed_program_id=_read_marker(conn, titles),
    )


def load_moves(conn: sqlite3.Connection) -> list[StoredMove]:
    rows = conn.execute(
        "SELECT id, program_ids, before_program_id, revoked, created_at "
        "FROM reorders ORDER BY id"
    ).fetchall()
    return [_row_to_move(row) for row in rows]


def load_state(conn: sqlite3.Connection) -> ScheduleState:
    """完整状态（含历史记录），供 /reorders 与撤回使用。不重放历史。"""

    programs = load_program_state(conn)
    all_moves = load_moves(conn)
    return ScheduleState(
        initialized=programs.initialized,
        initial_order=programs.initial_order,
        order=programs.order,
        titles=programs.titles,
        last_performed_program_id=programs.last_performed_program_id,
        active_moves=[move for move in all_moves if not move.revoked],
        all_moves=all_moves,
    )


def load_current_order(conn: sqlite3.Connection) -> list[int]:
    return load_program_state(conn).order


def write_positions(conn: sqlite3.Connection, order: Sequence[int]) -> None:
    """把当前顺序写回 ``programs.current_position``（与调用方同一事务）。"""

    conn.executemany(
        "UPDATE programs SET current_position = ? WHERE id = ?",
        [(position, program_id) for position, program_id in enumerate(order)],
    )


def _describe_replay_error(error: MoveError) -> str:
    return f"调序记录 #{error.reorder_id} 无法重放：{error.message}"


def insert_programs(
    conn: sqlite3.Connection, programs: list[tuple[int, str]]
) -> None:
    conn.executemany(
        "INSERT INTO programs (id, title, initial_position, current_position) "
        "VALUES (?, ?, ?, ?)",
        [
            (program_id, title, position, position)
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
