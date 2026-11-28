"""随机化一致性测试：用独立重放模型核对调序与撤回结果。"""

from __future__ import annotations

import os
import random
import tempfile

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import move, revoke


def reference_move(order: list[int], group: list[int], before: int):
    """独立实现的参考模型：返回新顺序或 None 表示不成立。"""

    if before in group:
        return None
    positions = {program_id: index for index, program_id in enumerate(order)}
    if any(program_id not in positions for program_id in group):
        return None
    if before not in positions:
        return None
    start = positions[group[0]]
    if order[start : start + len(group)] != group:
        return None
    rest = [program_id for program_id in order if program_id not in set(group)]
    index = rest.index(before)
    return rest[:index] + group + rest[index:]


def reference_replay(initial: list[int], moves: list[tuple[int, list[int], int]]):
    order = list(initial)
    for reorder_id, group, before in moves:
        order = reference_move(order, group, before)
        if order is None:
            return None, reorder_id
    return order, None


def random_contiguous_group(rng: random.Random, order: list[int]) -> list[int]:
    start = rng.randrange(len(order))
    length = rng.randint(1, len(order) - start)
    return order[start : start + length]


def random_group_and_target(rng: random.Random, order: list[int]) -> tuple[list[int], int]:
    """选一个不会把整个节目单都搬走的组合（至少留一个目标在组外）。"""

    while True:
        group = random_contiguous_group(rng, order)
        if len(group) < len(order):
            return group, random_target(rng, order, group)


def random_target(rng: random.Random, order: list[int], group: list[int]) -> int:
    candidates = [program_id for program_id in order if program_id not in group]
    return rng.choice(candidates)


def test_random_moves_and_revocations_match_reference() -> None:
    rng = random.Random(20261128)
    initial = list(range(1, 9))

    for _ in range(12):
        db = os.path.join(tempfile.mkdtemp(prefix="fuzz-"), "schedule.db")
        with TestClient(create_app(db)) as client:
            client.post(
                "/programs/initialize",
                json={"programs": [{"id": program_id} for program_id in initial]},
            )
            model_order = list(initial)
            created: list[tuple[int, list[int], int]] = []
            revoked: set[int] = set()

            for _ in range(10):
                action = rng.random()
                if action < 0.7 or not created:
                    group, target = random_group_and_target(rng, model_order)
                    response = move(client, group, target)
                    reference = reference_move(model_order, group, target)
                    assert response.status_code == 201, response.text
                    assert response.json()["order"] == reference
                    move_id = response.json()["reorder_id"]
                    assert all(move_id != existing_id for existing_id, _, _ in created)
                    created.append((move_id, group, target))
                    model_order = reference
                else:
                    candidates = [move_id for move_id, _, _ in created if move_id not in revoked]
                    if not candidates:
                        continue
                    move_id = rng.choice(candidates)
                    remaining = [
                        entry for entry in created if entry[0] != move_id and entry[0] not in revoked
                    ]
                    expected_order, stuck_id = reference_replay(initial, remaining)
                    response = revoke(client, move_id)
                    if stuck_id is None:
                        assert response.status_code == 200, response.text
                        assert response.json()["order"] == expected_order
                        revoked.add(move_id)
                        model_order = expected_order
                    else:
                        assert response.status_code == 409, response.text
                        detail = response.json()["detail"]
                        assert detail["code"] == "reorder_chain_conflict"
                        assert detail["reorder_id"] == stuck_id
                        assert reference_replay(
                            initial,
                            [entry for entry in created if entry[0] not in revoked],
                        )[0] == model_order

            assert client.get("/schedule").json()["program_ids"] == model_order
            statuses = {
                record["reorder_id"]: record["status"]
                for record in client.get("/reorders").json()["records"]
            }
            for move_id, _, _ in created:
                assert statuses[move_id] == ("revoked" if move_id in revoked else "active")
            assert len(statuses) == len(created)
