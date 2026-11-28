"""撤回行为测试：重放后续调序、指出卡住的一笔。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import move, records, revoke


def test_revoke_undoes_one_move(initialized: TestClient) -> None:
    first = move(initialized, [3, 4], 1)
    assert first.status_code == 201
    second = move(initialized, [5], 2)
    assert second.status_code == 201
    assert initialized.get("/schedule").json()["program_ids"] == [3, 4, 1, 5, 2, 6]

    response = revoke(initialized, first.json()["reorder_id"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["revoked"] is True
    assert body["order"] == [1, 5, 2, 3, 4, 6]
    assert initialized.get("/schedule").json()["program_ids"] == [1, 5, 2, 3, 4, 6]

    statuses = {record["reorder_id"]: record["status"] for record in records(initialized)}
    assert statuses == {1: "revoked", 2: "active"}


def test_revoke_later_move_replays_into_place(initialized: TestClient) -> None:
    move(initialized, [3, 4], 1)  # [3,4,1,2,5,6]
    second = move(initialized, [5], 2)  # [3,4,1,5,2,6]
    third = move(initialized, [1], 3)  # [1,3,4,5,2,6]
    assert third.status_code == 201

    response = revoke(initialized, second.json()["reorder_id"])
    assert response.status_code == 200, response.text
    # 从 [3,4,1,2,5,6] 重放 "1 移到 3 前" => [1,3,4,2,5,6]
    assert response.json()["order"] == [1, 3, 4, 2, 5, 6]


def test_revoke_reports_blocking_reorder_when_group_no_longer_contiguous(
    initialized: TestClient,
) -> None:
    first = move(initialized, [5], 1)  # [5,1,2,3,4,6]
    second = move(initialized, [5, 1], 3)  # [2,5,1,3,4,6]
    assert first.status_code == second.status_code == 201

    response = revoke(initialized, first.json()["reorder_id"])
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "reorder_chain_conflict"
    assert detail["reorder_id"] == second.json()["reorder_id"]
    assert detail["program_ids"] == [5, 1]

    # 失败不留痕：顺序和记录都保持原样。
    assert initialized.get("/schedule").json()["program_ids"] == [2, 5, 1, 3, 4, 6]
    statuses = {record["reorder_id"]: record["status"] for record in records(initialized)}
    assert statuses == {1: "active", 2: "active"}


def test_revoke_reports_blocking_reorder_when_group_order_changed(
    initialized: TestClient,
) -> None:
    first = move(initialized, [2, 3], 6)  # [1,4,5,2,3,6]
    second = move(initialized, [5, 2], 1)  # [5,2,1,4,3,6]
    assert first.status_code == second.status_code == 201

    response = revoke(initialized, first.json()["reorder_id"])
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["reorder_id"] == second.json()["reorder_id"]
    assert detail["code"] == "reorder_chain_conflict"
    assert initialized.get("/schedule").json()["program_ids"] == [5, 2, 1, 4, 3, 6]


def test_revoke_blocked_by_performed_programs(initialized: TestClient) -> None:
    first = move(initialized, [5], 1)  # [5,1,2,3,4,6]
    assert first.status_code == 201

    response = revoke(initialized, first.json()["reorder_id"], last_performed_program_id=1)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "performed_programs_would_move"
    # 当前已演段为 [5,1]；撤回后两者都会离开原位。
    assert set(detail["program_ids"]) == {1, 5}
    assert records(initialized)[0]["status"] == "active"
    assert initialized.get("/schedule").json()["program_ids"] == [5, 1, 2, 3, 4, 6]


def test_revoke_allows_change_after_performed_boundary(initialized: TestClient) -> None:
    move(initialized, [5], 4)  # [1,2,3,5,4,6]
    second = move(initialized, [6], 5)  # [1,2,3,6,5,4]
    assert second.status_code == 201

    response = revoke(initialized, second.json()["reorder_id"], last_performed_program_id=3)
    assert response.status_code == 200, response.text
    assert response.json()["order"] == [1, 2, 3, 5, 4, 6]
    assert response.json()["performed"]["program_ids"] == [1, 2, 3]


def test_revoke_unknown_and_double_revoke(initialized: TestClient) -> None:
    assert revoke(initialized, 42).status_code == 404

    created = move(initialized, [4], 1)
    reorder_id = created.json()["reorder_id"]
    assert revoke(initialized, reorder_id).status_code == 200
    again = revoke(initialized, reorder_id)
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "already_revoked"


def test_revoke_requires_initialization(client: TestClient) -> None:
    response = revoke(client, 1)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "not_initialized"


def test_revoke_then_new_move_gets_new_reorder_id(initialized: TestClient) -> None:
    first = move(initialized, [2], 5)
    assert first.json()["reorder_id"] == 1
    assert revoke(initialized, 1).status_code == 200
    second = move(initialized, [2], 6)
    assert second.status_code == 201
    assert second.json()["reorder_id"] == 2
    assert initialized.get("/schedule").json()["program_ids"] == [1, 3, 4, 5, 2, 6]


def test_full_sequence_matches_stored_order(initialized: TestClient) -> None:
    moves = [
        ([3, 4], 1, [3, 4, 1, 2, 5, 6]),
        ([5], 2, [3, 4, 1, 5, 2, 6]),
        ([1], 3, [1, 3, 4, 5, 2, 6]),
        ([6], 2, [1, 3, 4, 5, 6, 2]),
    ]
    for group, before, expected in moves:
        response = move(initialized, group, before)
        assert response.status_code == 201, response.text
        assert response.json()["order"] == expected
        assert initialized.get("/schedule").json()["program_ids"] == expected
