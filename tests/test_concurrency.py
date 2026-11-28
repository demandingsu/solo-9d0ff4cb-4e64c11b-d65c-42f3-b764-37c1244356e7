"""撤回重算期间的现场操作：新调序/已演上报必须保留，并按最新状态复核。"""

from __future__ import annotations

from fastapi.testclient import TestClient

import app.main as main_module
from app.main import create_app
from tests.conftest import move, records, revoke


def report(client: TestClient, program_id: int):
    return client.post("/performance", json={"last_performed_program_id": program_id})


def install_hook(monkeypatch, actions):
    """在第一次撤回重算前后插入并发操作，模拟场务在重算期间办事。"""

    original = main_module._revoke_plan
    state = {"calls": 0}

    def hooked(snapshot, reorder_id):
        state["calls"] += 1
        plan = original(snapshot, reorder_id)
        if state["calls"] == 1:
            # 首次重算已经算完，但尚未进入写事务；此时场务办事。
            actions()
        return plan

    monkeypatch.setattr(main_module, "_revoke_plan", hooked)
    return state


def test_new_move_during_revoke_is_kept_and_revoke_recomputed(
    initialized: TestClient, db_path: str, monkeypatch
) -> None:
    first = move(initialized, [5, 6], 1)  # [5,6,1,2,3,4]
    second = move(initialized, [1], 5)  # [1,5,6,2,3,4]
    assert first.status_code == second.status_code == 201
    reorder_id = first.json()["reorder_id"]

    concurrent: dict[str, object] = {}

    def actions() -> None:
        with TestClient(create_app(db_path)) as other:
            created = move(other, [4], 2)  # [1,5,6,4,2,3]
            assert created.status_code == 201, created.text
            concurrent["id"] = created.json()["reorder_id"]
            concurrent["order"] = created.json()["order"]

    install_hook(monkeypatch, actions)

    response = revoke(initialized, reorder_id)
    assert response.status_code == 200, response.text
    # #1 撤回后从初始顺序重放 #2（1 到 5 前）与并发的 #3（4 到 2 前）。
    assert response.json()["order"] == [4, 2, 3, 1, 5, 6]
    assert concurrent["id"] == 3

    statuses = {record["reorder_id"]: record["status"] for record in records(initialized)}
    assert statuses == {1: "revoked", 2: "active", 3: "active"}
    assert initialized.get("/schedule").json()["program_ids"] == [4, 2, 3, 1, 5, 6]


def test_performance_during_revoke_blocks_revoke_and_is_kept(
    initialized: TestClient, db_path: str, monkeypatch
) -> None:
    first = move(initialized, [5, 6], 1)  # [5,6,1,2,3,4]
    second = move(initialized, [1], 5)  # [1,5,6,2,3,4]
    assert first.status_code == second.status_code == 201
    reorder_id = first.json()["reorder_id"]

    def actions() -> None:
        with TestClient(create_app(db_path)) as other:
            assert report(other, 6).status_code == 200

    install_hook(monkeypatch, actions)

    response = revoke(initialized, reorder_id)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "performed_programs_would_move"
    # 撤回后重放 #2 得 [2,3,4,1,5,6]，已演前缀 [1,5,6] 全部会挪位。
    assert set(detail["program_ids"]) == {1, 5, 6}

    # 期间的上报保留，撤回未生效。
    schedule = initialized.get("/schedule").json()
    assert schedule["performed"]["last_performed_program_id"] == 6
    assert schedule["program_ids"] == [1, 5, 6, 2, 3, 4]
    assert records(initialized)[0]["status"] == "active"


def test_chain_conflict_against_latest_history_keeps_concurrent_move(
    initialized: TestClient, db_path: str, monkeypatch
) -> None:
    first = move(initialized, [3], 1)  # [3,1,2,4,5,6]
    second = move(initialized, [6], 3)  # [6,3,1,2,4,5]
    assert first.status_code == second.status_code == 201
    reorder_id = first.json()["reorder_id"]

    def actions() -> None:
        with TestClient(create_app(db_path)) as other:
            # 当前顺序里 [3,1] 连续；撤回 #1 后这笔调序将不再成立。
            created = move(other, [3, 1], 4)  # [6,2,3,1,4,5]
            assert created.status_code == 201, created.text

    install_hook(monkeypatch, actions)

    response = revoke(initialized, reorder_id)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "reorder_chain_conflict"
    assert detail["reorder_id"] == 3
    assert detail["program_ids"] == [3, 1]

    # 并发调序保留，撤回记录未变，当前顺序仍是并发调序后的结果。
    assert initialized.get("/schedule").json()["program_ids"] == [6, 2, 3, 1, 4, 5]
    statuses = {record["reorder_id"]: record["status"] for record in records(initialized)}
    assert statuses == {1: "active", 2: "active", 3: "active"}


def test_blocking_move_revoked_during_recompute_lets_revoke_succeed(
    initialized: TestClient, db_path: str, monkeypatch
) -> None:
    first = move(initialized, [3], 1)  # [3,1,2,4,5,6]
    second = move(initialized, [6], 3)  # [6,3,1,2,4,5]
    assert first.status_code == second.status_code == 201
    blocking_id = second.json()["reorder_id"]

    def actions() -> None:
        # 重算时发现 #2 卡住；但 #2 在此期间被撤回，因此 #1 的撤回应改用最新
        # 历史重算并成功，而不是误报链路冲突。
        with TestClient(create_app(db_path)) as other:
            assert revoke(other, blocking_id).status_code == 200

    install_hook(monkeypatch, actions)

    response = revoke(initialized, first.json()["reorder_id"])
    assert response.status_code == 200, response.text
    # 撤回 #1 与 #2 后只剩初始顺序。
    assert response.json()["order"] == [1, 2, 3, 4, 5, 6]
    statuses = {record["reorder_id"]: record["status"] for record in records(initialized)}
    assert statuses == {1: "revoked", 2: "revoked"}
