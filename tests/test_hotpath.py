"""热路径自测：/schedule、/reorders、/performance 不随调序历史增长。

这里既有确定性的 SQL 断言（三个热路径都不查询 ``reorders`` 表），也有短/长历史
的耗时对比，阈值放得很宽，只用于发现「随历史线性变慢」这类回归。
"""

from __future__ import annotations

import random
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.main import create_app
from app.schedule import apply_move
from app.store import connect, insert_move, write_positions
from tests.conftest import move

PROGRAMS = list(range(1, 9))


def build_history(db_path: str, count: int) -> TestClient:
    """录入节目并直接落库 ``count`` 笔合法调序，避免 HTTP 噪声。"""

    client = TestClient(create_app(db_path))
    response = client.post(
        "/programs/initialize",
        json={"programs": [{"id": pid} for pid in PROGRAMS]},
    )
    assert response.status_code == 201

    rng = random.Random(7)
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = list(PROGRAMS)
        for _ in range(count):
            start = rng.randrange(len(order))
            end = rng.randrange(start + 1, len(order) + 1)
            group = order[start:end]
            candidates = [pid for pid in order if pid not in set(group)]
            if not candidates:
                continue
            target = rng.choice(candidates)
            new_order, error = apply_move(order, group, target)
            if error is not None:
                continue
            insert_move(conn, group, target)
            write_positions(conn, new_order)
            order = new_order
        conn.execute("COMMIT")
    return client


def traced_queries(monkeypatch, statements: list[str]) -> None:
    """让 app.main 建立的连接记录执行过的 SQL。"""

    original = main_module.connect

    class _Traced:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args):
            statements.append(sql)
            return self._real.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._real, name)

    def factory(path):
        real_ctx = original(path)

        class _Ctx:
            def __enter__(self):
                return _Traced(real_ctx.__enter__())

            def __exit__(self, *exc):
                return real_ctx.__exit__(*exc)

        return _Ctx()

    monkeypatch.setattr(main_module, "connect", factory)


@pytest.mark.parametrize("count", [3, 1500])
def test_hot_paths_never_select_reorder_history(
    tmp_path: Path, monkeypatch, count: int
) -> None:
    db_path = str(tmp_path / "schedule.db")
    client = build_history(db_path, count)

    statements: list[str] = []
    traced_queries(monkeypatch, statements)

    assert client.get("/schedule").status_code == 200
    assert client.post(
        "/performance", json={"last_performed_program_id": 1}
    ).status_code == 200
    # /schedule 与 /performance 都不应触碰 reorders（连写入都不需要）。
    assert not any("reorders" in sql for sql in statements), statements

    statements.clear()
    # /reorders 查询会给响应列出历史，这是它自身的语义；但不应重放。
    assert client.get("/reorders").status_code == 200

    statements.clear()
    current = client.get("/schedule").json()["program_ids"]
    allowed = client.post(
        "/reorders",
        json={"program_ids": [current[0]], "before_program_id": current[1]},
    )
    assert allowed.status_code == 201, allowed.text
    selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
    assert not any("FROM reorders" in sql for sql in selects), statements


def _median_latency(client: TestClient, path: str, *, repeats: int = 60) -> float:
    samples = []
    for _ in range(repeats):
        start = time.perf_counter()
        response = client.get(path)
        samples.append(time.perf_counter() - start)
        assert response.status_code == 200
    samples.sort()
    return samples[len(samples) // 2]


def test_schedule_latency_does_not_grow_with_history(tmp_path: Path) -> None:
    short = build_history(str(tmp_path / "short.db"), 5)
    long = build_history(str(tmp_path / "long.db"), 2000)

    short_latency = _median_latency(short, "/schedule")
    long_latency = _median_latency(long, "/schedule")

    # 绝对阈值很宽松（本机通常 < 3ms），主要用于拦住历史扫描。
    assert long_latency < 0.05, f"long history schedule took {long_latency:.3f}s"
    assert long_latency < short_latency * 8 + 0.005, (
        f"short={short_latency:.4f}s long={long_latency:.4f}s"
    )


def test_move_and_performance_latency_does_not_grow_with_history(
    tmp_path: Path,
) -> None:
    short = build_history(str(tmp_path / "short.db"), 5)
    long = build_history(str(tmp_path / "long.db"), 2000)

    def measure_moves(client: TestClient) -> float:
        times = []
        for _ in range(30):
            order = client.get("/schedule").json()["program_ids"]
            start = time.perf_counter()
            response = move(client, order[:1], order[-1])
            times.append(time.perf_counter() - start)
            assert response.status_code == 201, response.text
        times.sort()
        return times[len(times) // 2]

    def measure_performance(client: TestClient) -> float:
        # 已演标记一旦上报就会锁住前缀，因此只对固定节目重复上报（幂等且不移动）。
        times = []
        for _ in range(30):
            start = time.perf_counter()
            response = client.post(
                "/performance", json={"last_performed_program_id": 1}
            )
            times.append(time.perf_counter() - start)
            assert response.status_code == 200, response.text
        times.sort()
        return times[len(times) // 2]

    short_move = measure_moves(short)
    long_move = measure_moves(long)
    short_perf = measure_performance(short)
    long_perf = measure_performance(long)

    assert long_move < 0.05, f"long history move took {long_move:.3f}s"
    assert long_perf < 0.05, f"long history performance took {long_perf:.3f}s"
    assert long_move < short_move * 8 + 0.005, (
        f"move short={short_move:.4f}s long={long_move:.4f}s"
    )
    assert long_perf < short_perf * 8 + 0.005, (
        f"performance short={short_perf:.4f}s long={long_perf:.4f}s"
    )


def test_extra_storage_grows_with_programs_not_moves(tmp_path: Path) -> None:
    """新增的辅助存储只是每个节目一列位次，不随调序笔数增加。"""

    db_path = str(tmp_path / "schedule.db")
    build_history(db_path, 2)
    conn = sqlite3.connect(db_path)
    columns_before = [row[1] for row in conn.execute("PRAGMA table_info(programs)")]
    programs_before = conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0]
    moves_before = conn.execute("SELECT COUNT(*) FROM reorders").fetchone()[0]
    conn.close()

    bigger = str(tmp_path / "bigger.db")
    build_history(bigger, 800)
    conn = sqlite3.connect(bigger)
    columns_after = [row[1] for row in conn.execute("PRAGMA table_info(programs)")]
    programs_after = conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0]
    moves_after = conn.execute("SELECT COUNT(*) FROM reorders").fetchone()[0]
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()

    # 新增存储固定在 programs 表的一列；没有为历史另建索引/缓存表。
    assert columns_before == ["id", "title", "initial_position", "current_position"]
    assert columns_after == columns_before
    assert programs_after == programs_before
    assert moves_after > moves_before
    assert tables == {"programs", "reorders", "performance_marker", "sqlite_sequence"}
