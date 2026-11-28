"""纯逻辑单元测试：不经过 HTTP 层。"""

from __future__ import annotations

from app.schedule import apply_move, moved_programs, performed_prefix, replay_moves


def test_apply_move_is_stable_for_group_order() -> None:
    order = [1, 2, 3, 4, 5, 6]
    new_order, error = apply_move(order, [5, 6], 1)
    assert error is None
    assert new_order == [5, 6, 1, 2, 3, 4]


def test_apply_move_noop_when_target_already_follows() -> None:
    order = [1, 2, 3, 4]
    new_order, error = apply_move(order, [1, 2], 3)
    assert error is None
    assert new_order == order


def test_apply_move_rejects_empty_and_duplicate_group() -> None:
    order = [1, 2, 3]
    _, empty_error = apply_move(order, [], 2)
    assert empty_error is not None and empty_error.code == "empty_program_group"
    _, dup_error = apply_move(order, [1, 1], 2)
    assert dup_error is not None and dup_error.code == "duplicate_program_in_group"


def test_replay_stops_at_first_broken_move() -> None:
    order, error = replay_moves(
        [1, 2, 3, 4, 5],
        [
            (1, [4], 1),
            (2, [1, 2], 5),
            (3, [9], 1),
        ],
    )
    assert order is None
    assert error is not None
    assert error.reorder_id == 3
    assert error.code == "unknown_program"


def test_moved_programs_compares_positions_only() -> None:
    before = [1, 2, 3, 4]
    after = [1, 4, 3, 2]
    assert moved_programs(before, after, [1, 2, 3]) == [2]


def test_performed_prefix_handles_missing_or_none() -> None:
    assert performed_prefix([1, 2, 3], None) == []
    assert performed_prefix([1, 2, 3], 99) == []
    assert performed_prefix([1, 2, 3], 2) == [1, 2]
