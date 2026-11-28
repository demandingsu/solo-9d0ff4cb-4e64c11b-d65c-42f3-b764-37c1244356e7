"""旧 SQLite 数据卷迁移：无 current_position 时按历史重放一次并保留编号/状态。"""

from __future__ import annotations

import json
import sqlite3

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import move, revoke

OLD_SCHEMA = """
CREATE TABLE programs (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    initial_position INTEGER NOT NULL UNIQUE
);
CREATE TABLE reorders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    program_ids TEXT NOT NULL,
    before_program_id INTEGER NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE TABLE performance_marker (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_performed_program_id INTEGER,
    updated_at TEXT NOT NULL
);
"""


def build_legacy_db(path: str, *, performed: int | None = None) -> None:
    """按旧格式建库：无 current_position，程序从未写过该列。"""

    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    programs = [(pid, f"节目{pid}") for pid in range(1, 7)]
    conn.executemany(
        "INSERT INTO programs (id, title, initial_position) VALUES (?, ?, ?)",
        [(pid, title, index) for index, (pid, title) in enumerate(programs)],
    )
    # 旧库里的历史：1) 3,4 移到 1 前；2) 5 移到 2 前（已撤回）；3) 1 移到 3 前。
    conn.executemany(
        "INSERT INTO reorders (program_ids, before_program_id, revoked, created_at) "
        "VALUES (?, ?, ?, ?)",
        [
            (json.dumps([3, 4]), 1, 0, "2026-01-01T00:00:00+00:00"),
            (json.dumps([5]), 2, 1, "2026-01-01T00:00:01+00:00"),
            (json.dumps([1]), 3, 0, "2026-01-01T00:00:02+00:00"),
        ],
    )
    if performed is not None:
        conn.execute(
            "INSERT INTO performance_marker (id, last_performed_program_id, updated_at) "
            "VALUES (1, ?, '2026-01-01T00:00:03+00:00')",
            (performed,),
        )
    conn.commit()
    conn.close()


def test_legacy_volume_is_migrated_in_place(db_path: str) -> None:
    build_legacy_db(db_path)

    with TestClient(create_app(db_path)) as client:
        # 初始 [1..6]；(3,4) 到 1 前 => [3,4,1,2,5,6]；(1) 到 3 前 => [1,3,4,2,5,6]
        assert client.get("/schedule").json()["program_ids"] == [1, 3, 4, 2, 5, 6]
        records = client.get("/reorders").json()["records"]
        assert [record["reorder_id"] for record in records] == [1, 2, 3]
        assert [record["status"] for record in records] == ["active", "revoked", "active"]
        assert records[2]["created_at"] == "2026-01-01T00:00:02+00:00"

        # 迁移后新调序仍拿新编号。
        created = move(client, [6], 1)
        assert created.status_code == 201, created.text
        assert created.json()["reorder_id"] == 4

        # 撤回旧记录仍按原历史成立：去掉 #1 后重放 #3、#4。
        undone = revoke(client, 1)
        assert undone.status_code == 200, undone.text
        assert undone.json()["order"] == [2, 6, 1, 3, 4, 5]


def test_legacy_marker_is_preserved(db_path: str) -> None:
    build_legacy_db(db_path, performed=3)
    with TestClient(create_app(db_path)) as client:
        schedule = client.get("/schedule").json()
        assert schedule["performed"]["last_performed_program_id"] == 3
        assert schedule["performed"]["program_ids"] == [1, 3]


def test_legacy_volume_reopen_is_idempotent(db_path: str) -> None:
    build_legacy_db(db_path)
    with TestClient(create_app(db_path)) as first:
        migrated = first.get("/schedule").json()["program_ids"]
        assert move(first, [6], 1).status_code == 201
        order_after = first.get("/schedule").json()["program_ids"]

    with TestClient(create_app(db_path)) as second:
        assert order_after != migrated
        assert second.get("/schedule").json()["program_ids"] == order_after
