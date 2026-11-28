from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# app.main 在导入时会按 DATABASE_PATH 建库；测试导入前先指向临时位置，
# 避免在仓库里留下 data/schedule.db。
os.environ.setdefault(
    "DATABASE_PATH", os.path.join(tempfile.mkdtemp(prefix="schedule-import-"), "schedule.db")
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402

PROGRAM_IDS = [1, 2, 3, 4, 5, 6]


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    return str(tmp_path / "schedule.db")


@pytest.fixture
def client(db_path: str):
    app = create_app(db_path)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def initialized(client: TestClient) -> TestClient:
    response = client.post(
        "/programs/initialize",
        json={"programs": [{"id": program_id, "title": f"节目{program_id}"} for program_id in PROGRAM_IDS]},
    )
    assert response.status_code == 201, response.text
    return client


def move(client: TestClient, program_ids: list[int], before: int, **extra):
    payload = {"program_ids": program_ids, "before_program_id": before, **extra}
    return client.post("/reorders", json=payload)


def revoke(client: TestClient, reorder_id: int, **extra):
    return client.post(f"/reorders/{reorder_id}/revoke", json=extra)


def records(client: TestClient) -> list[dict]:
    response = client.get("/reorders")
    assert response.status_code == 200, response.text
    return response.json()["records"]
