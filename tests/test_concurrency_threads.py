"""真实线程并发：撤回重算期间，另一连接上的调序/上报必须先办成。"""

from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient

import app.main as main_module
from app.main import create_app
from tests.conftest import move, records, revoke


def slow_first_plan(monkeypatch, delay: float = 0.4) -> threading.Event:
    """首次撤回重算时暂停，给并发操作留出真实窗口。"""

    original = main_module._revoke_plan
    sleeping = threading.Event()
    lock = threading.Lock()
    state = {"first": True}

    def hooked(snapshot, reorder_id):
        plan = original(snapshot, reorder_id)
        with lock:
            should_sleep = state["first"]
            state["first"] = False
        if should_sleep:
            sleeping.set()
            time.sleep(delay)
        return plan

    monkeypatch.setattr(main_module, "_revoke_plan", hooked)
    return sleeping


def test_field_move_completes_while_revoke_recomputes(
    initialized: TestClient, db_path: str, monkeypatch
) -> None:
    first = move(initialized, [5], 4)  # [1,2,3,5,4,6]
    second = move(initialized, [6], 5)  # [1,2,3,6,5,4]
    assert first.status_code == second.status_code == 201
    sleeping = slow_first_plan(monkeypatch)

    result: dict[str, object] = {}

    def do_revoke() -> None:
        with TestClient(create_app(db_path)) as worker:
            result["response"] = revoke(worker, second.json()["reorder_id"])

    thread = threading.Thread(target=do_revoke)
    thread.start()
    assert sleeping.wait(timeout=5), "撤回未进入重算"
    started = time.perf_counter()
    with TestClient(create_app(db_path)) as field:
        # 已演停在 3，之后的部分仍可由场务调整。
        report = field.post("/performance", json={"last_performed_program_id": 3})
        assert report.status_code == 200, report.text
        created = move(field, [4], 6)  # [1,2,3,4,6,5]
        assert created.status_code == 201, created.text
    elapsed = time.perf_counter() - started
    assert elapsed < 0.35, f"场务请求被撤回重算拖住 {elapsed:.3f}s"
    thread.join(timeout=10)
    assert not thread.is_alive()

    response = result["response"]
    assert response.status_code == 200, response.text
    # 撤回 #2 后按最新记录重放 #1 与并发 #3：两者都把 4 挪到 6 前，结果一致。
    assert response.json()["order"] == [1, 2, 3, 5, 4, 6]
    assert response.json()["performed"]["program_ids"] == [1, 2, 3]

    statuses = {record["reorder_id"]: record["status"] for record in records(initialized)}
    assert statuses == {1: "active", 2: "revoked", 3: "active"}
    schedule = initialized.get("/schedule").json()
    assert schedule["program_ids"] == [1, 2, 3, 5, 4, 6]
    assert schedule["performed"]["last_performed_program_id"] == 3
