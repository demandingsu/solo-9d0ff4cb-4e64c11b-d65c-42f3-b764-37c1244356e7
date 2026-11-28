"""已演标记的持久化保护测试。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import PROGRAM_IDS, move, revoke


def report(client: TestClient, program_id: int):
    return client.post("/performance", json={"last_performed_program_id": program_id})


def test_reported_marker_applies_to_later_requests(initialized: TestClient) -> None:
    response = report(initialized, 3)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["last_performed_program_id"] == 3
    assert body["performed"]["program_ids"] == [1, 2, 3]

    # 未再上报，标记仍然生效。
    blocked = move(initialized, [2], 5)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "performed_programs_would_move"

    allowed = move(initialized, [5], 4)
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["order"] == [1, 2, 3, 5, 4, 6]


def test_marker_survives_restart(db_path: str) -> None:
    from app.main import create_app

    with TestClient(create_app(db_path)) as first:
        first.post(
            "/programs/initialize",
            json={"programs": [{"id": program_id} for program_id in PROGRAM_IDS]},
        )
        assert report(first, 2).status_code == 200

    with TestClient(create_app(db_path)) as second:
        schedule = second.get("/schedule").json()
        assert schedule["performed"]["last_performed_program_id"] == 2
        assert schedule["performed"]["program_ids"] == [1, 2]

        blocked = move(second, [1], 6)
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["code"] == "performed_programs_would_move"


def test_marker_never_regresses(initialized: TestClient) -> None:
    assert report(initialized, 4).status_code == 200

    # 报更早的节目不会缩小保护范围，标记仍停在 4。
    response = report(initialized, 2)
    assert response.status_code == 200
    assert response.json()["last_performed_program_id"] == 4
    assert response.json()["performed"]["program_ids"] == [1, 2, 3, 4]

    schedule = initialized.get("/schedule").json()
    assert schedule["performed"]["last_performed_program_id"] == 4

    blocked = move(initialized, [1], 6)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "performed_programs_would_move"


def test_move_with_reported_marker_is_one_off(initialized: TestClient) -> None:
    response = move(initialized, [5], 4, last_performed_program_id=3)
    assert response.status_code == 201, response.text
    assert response.json()["performed"]["program_ids"] == [1, 2, 3]

    # 请求中的值只约束本次操作，不会写入标记。
    schedule = initialized.get("/schedule").json()
    assert schedule["performed"]["last_performed_program_id"] is None
    assert move(initialized, [1], 6).status_code == 201


def test_one_off_marker_cannot_relax_persisted_marker(initialized: TestClient) -> None:
    assert report(initialized, 4).status_code == 200
    # 即使本次请求只报 2，持久标记 4 仍然生效。
    response = move(initialized, [2], 6, last_performed_program_id=2)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "performed_programs_would_move"
    assert set(detail["program_ids"]) == {2, 3, 4}


def test_revoke_uses_persisted_marker(initialized: TestClient) -> None:
    first = move(initialized, [5], 1)  # [5,1,2,3,4,6]
    assert first.status_code == 201
    assert report(initialized, 1).status_code == 200

    response = revoke(initialized, first.json()["reorder_id"])
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "performed_programs_would_move"
    assert set(detail["program_ids"]) == {1, 5}
    assert initialized.get("/reorders").json()["records"][0]["status"] == "active"


def test_performance_requires_initialization(client: TestClient) -> None:
    response = report(client, 1)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "not_initialized"


def test_performance_rejects_unknown_program(initialized: TestClient) -> None:
    response = report(initialized, 99)
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "unknown_program"
