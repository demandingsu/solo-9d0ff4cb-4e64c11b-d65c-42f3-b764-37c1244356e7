from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import move, revoke


def test_failed_revoke_leaves_database_untouched(client: TestClient) -> None:
    client.post(
        "/programs/initialize",
        json={"programs": [{"id": pid} for pid in range(1, 7)]},
    )
    first = move(client, [5], 1)
    second = move(client, [5, 1], 3)
    assert first.status_code == second.status_code == 201
    before = client.get("/reorders").json()

    failed = revoke(client, first.json()["reorder_id"])
    assert failed.status_code == 409

    after = client.get("/reorders").json()
    assert after == before


def test_state_survives_new_app_instance(db_path: str) -> None:
    from app.main import create_app

    with TestClient(create_app(db_path)) as first_client:
        first_client.post(
            "/programs/initialize",
            json={"programs": [{"id": pid} for pid in range(1, 5)]},
        )
        move(first_client, [3], 1)
        move(first_client, [4], 2)

    with TestClient(create_app(db_path)) as second_client:
        assert second_client.get("/schedule").json()["program_ids"] == [3, 1, 4, 2]
        assert [record["reorder_id"] for record in second_client.get("/reorders").json()["records"]] == [1, 2]
        assert revoke(second_client, 1).json()["order"] == [1, 4, 2, 3]


def test_revoke_order_and_status_survive_restart(db_path: str) -> None:
    from app.main import create_app

    with TestClient(create_app(db_path)) as first_client:
        first_client.post(
            "/programs/initialize",
            json={"programs": [{"id": pid} for pid in range(1, 7)]},
        )
        first = move(first_client, [5], 1)  # [5,1,2,3,4,6]
        assert first.status_code == 201
        assert move(first_client, [6], 2).status_code == 201  # [5,1,6,2,3,4]
        revoked = revoke(first_client, first.json()["reorder_id"])
        assert revoked.status_code == 200, revoked.text
        expected_order = revoked.json()["order"]

    with TestClient(create_app(db_path)) as second_client:
        assert second_client.get("/schedule").json()["program_ids"] == expected_order
        statuses = {
            record["reorder_id"]: record["status"]
            for record in second_client.get("/reorders").json()["records"]
        }
        assert statuses == {1: "revoked", 2: "active"}


def test_docs_endpoints_available(client: TestClient) -> None:
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    assert "/reorders/{reorder_id}/revoke" in schema["paths"]
