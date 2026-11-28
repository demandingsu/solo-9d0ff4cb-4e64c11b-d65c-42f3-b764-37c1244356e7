"""调序 API 的接口级测试。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import PROGRAM_IDS, move, records


def test_initialize_records_initial_order(client: TestClient) -> None:
    response = client.post(
        "/programs/initialize",
        json={"programs": [{"id": pid, "title": f"节目{pid}"} for pid in PROGRAM_IDS]},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["program_ids"] == PROGRAM_IDS
    assert [program["id"] for program in body["programs"]] == PROGRAM_IDS
    assert [program["current_position"] for program in body["programs"]] == list(range(6))
    assert [program["initial_position"] for program in body["programs"]] == list(range(6))

    schedule = client.get("/schedule").json()
    assert schedule["initialized"] is True
    assert schedule["program_ids"] == PROGRAM_IDS


def test_initialize_rejects_duplicate_ids(client: TestClient) -> None:
    response = client.post(
        "/programs/initialize",
        json={"programs": [{"id": 1}, {"id": 1}]},
    )
    assert response.status_code == 422


def test_initialize_only_once(initialized: TestClient) -> None:
    response = initialized.post(
        "/programs/initialize",
        json={"programs": [{"id": 9}, {"id": 8}]},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "already_initialized"
    assert initialized.get("/programs").json()["program_ids"] == PROGRAM_IDS


def test_move_contiguous_group(initialized: TestClient) -> None:
    response = move(initialized, [3, 4], 1)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["reorder_id"] == 1
    assert body["order"] == [3, 4, 1, 2, 5, 6]

    assert initialized.get("/schedule").json()["program_ids"] == [3, 4, 1, 2, 5, 6]


def test_move_preserves_group_internal_order(initialized: TestClient) -> None:
    response = move(initialized, [5, 6], 2)
    assert response.status_code == 201
    assert response.json()["order"] == [1, 5, 6, 2, 3, 4]


def test_move_rejects_non_contiguous_group(initialized: TestClient) -> None:
    response = move(initialized, [1, 3], 5)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "group_not_contiguous"
    assert initialized.get("/schedule").json()["program_ids"] == PROGRAM_IDS


def test_move_rejects_reordered_group(initialized: TestClient) -> None:
    response = move(initialized, [2, 1], 5)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "group_not_contiguous"


def test_move_rejects_target_inside_group(initialized: TestClient) -> None:
    response = move(initialized, [2, 3], 3)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "target_in_program_group"


def test_move_rejects_unknown_program(initialized: TestClient) -> None:
    response = move(initialized, [2, 3], 99)
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["code"] == "unknown_program"
    assert detail["program_ids"] == [99]


def test_move_before_self_is_rejected(initialized: TestClient) -> None:
    response = move(initialized, [4], 4)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "target_in_program_group"


def test_move_requires_initialization(client: TestClient) -> None:
    response = move(client, [1], 2)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "not_initialized"


def test_performed_guard_blocks_moving_performed_program(initialized: TestClient) -> None:
    response = move(initialized, [2], 5, last_performed_program_id=3)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "performed_programs_would_move"
    assert set(detail["program_ids"]) == {2, 3}
    assert records(initialized) == []
    assert initialized.get("/schedule").json()["program_ids"] == PROGRAM_IDS


def test_performed_guard_blocks_insertion_before_performed(initialized: TestClient) -> None:
    response = move(initialized, [6], 1, last_performed_program_id=3)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "performed_programs_would_move"
    assert set(detail["program_ids"]) == {1, 2, 3}


def test_performed_guard_allows_changes_after_performed(initialized: TestClient) -> None:
    response = move(initialized, [5], 4, last_performed_program_id=3)
    assert response.status_code == 201, response.text
    assert response.json()["order"] == [1, 2, 3, 5, 4, 6]
    performed = response.json()["performed"]
    assert performed["program_ids"] == [1, 2, 3]


def test_performed_guard_unknown_last_performed(initialized: TestClient) -> None:
    response = move(initialized, [5], 4, last_performed_program_id=99)
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "unknown_program"


def test_schedule_reports_performed_prefix(initialized: TestClient) -> None:
    body = initialized.get("/schedule", params={"last_performed_program_id": 4}).json()
    assert body["performed"]["program_ids"] == [1, 2, 3, 4]
    assert body["performed"]["last_performed_program_id"] == 4
