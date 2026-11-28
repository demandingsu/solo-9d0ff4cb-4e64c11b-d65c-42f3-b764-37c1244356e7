"""与存储无关的节目单调序逻辑。

节目单始终是节目编号的一个排列。一次调序由两部分组成：
- ``program_ids``：一组在当前节目单中连续且按当前顺序排列的节目；
- ``before_program_id``：目标节目，必须存在且不在节目组内。

调序会把节目组原样抽出，再插到目标节目前面。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence


@dataclass(frozen=True)
class MoveError:
    """无法完成一次调序时返回的结构化原因。"""

    code: str
    message: str
    program_ids: tuple[int, ...] = ()
    reorder_id: int | None = None


def _positions(order: Sequence[int]) -> dict[int, int]:
    return {program_id: index for index, program_id in enumerate(order)}


def apply_move(
    order: Sequence[int],
    program_ids: Sequence[int],
    before_program_id: int,
    *,
    reorder_id: int | None = None,
) -> tuple[list[int] | None, MoveError | None]:
    """把 ``program_ids`` 移到 ``before_program_id`` 之前。

    节目组必须是当前顺序中的连续片段，且调用方给出的顺序与当前顺序一致。
    成功时返回 ``(新顺序, None)``，失败时返回 ``(None, MoveError)``。
    """

    group = list(program_ids)
    if not group:
        return None, MoveError(
            code="empty_program_group",
            message="节目组不能为空",
            reorder_id=reorder_id,
        )
    if len(set(group)) != len(group):
        return None, MoveError(
            code="duplicate_program_in_group",
            message="节目组内不能有重复节目",
            program_ids=tuple(group),
            reorder_id=reorder_id,
        )

    current = list(order)
    position = _positions(current)

    missing_group = [program_id for program_id in group if program_id not in position]
    if missing_group:
        return None, MoveError(
            code="unknown_program",
            message=f"节目组中的节目不存在：{missing_group}",
            program_ids=tuple(missing_group),
            reorder_id=reorder_id,
        )
    if before_program_id not in position:
        return None, MoveError(
            code="unknown_program",
            message=f"目标节目不存在：{before_program_id}",
            program_ids=(before_program_id,),
            reorder_id=reorder_id,
        )
    if before_program_id in group:
        return None, MoveError(
            code="target_in_program_group",
            message="目标节目不能在被移动的节目组内",
            program_ids=tuple(group),
            reorder_id=reorder_id,
        )

    start = position[group[0]]
    actual_slice = current[start : start + len(group)]
    if actual_slice != group:
        return None, MoveError(
            code="group_not_contiguous",
            message=(
                "节目组必须是当前节目单中连续的一段，"
                "并按当前演出顺序原样给出（不可跨节目、不可改内部顺序）"
            ),
            program_ids=tuple(group),
            reorder_id=reorder_id,
        )

    group_set = set(group)
    remaining = [program_id for program_id in current if program_id not in group_set]
    target_index = remaining.index(before_program_id)
    new_order = remaining[:target_index] + group + remaining[target_index:]
    return new_order, None


def replay_moves(
    initial_order: Sequence[int],
    moves: Iterable[tuple[int, Sequence[int], int]],
) -> tuple[list[int] | None, MoveError | None]:
    """从初始顺序开始，按时间顺序重放调序记录。

    ``moves`` 中每项为 ``(reorder_id, program_ids, before_program_id)``。
    只要有一笔记录不再成立，就带着该笔调序编号返回错误。
    """

    order = list(initial_order)
    for reorder_id, program_ids, before_program_id in moves:
        new_order, error = apply_move(
            order,
            program_ids,
            before_program_id,
            reorder_id=reorder_id,
        )
        if error is not None:
            return None, error
        assert new_order is not None
        order = new_order
    return order, None


def moved_programs(
    before_order: Sequence[int],
    after_order: Sequence[int],
    watched_program_ids: Iterable[int],
) -> list[int]:
    """返回在前后两个顺序中位置发生变化的受关注节目。

    位置按节目单下标比较；用于检查已演节目是否仍留在原位。
    """

    before = _positions(before_order)
    after = _positions(after_order)
    moved: list[int] = []
    for program_id in watched_program_ids:
        if program_id not in before or program_id not in after:
            moved.append(program_id)
        elif before[program_id] != after[program_id]:
            moved.append(program_id)
    return moved


def performed_prefix(
    order: Sequence[int],
    last_performed_program_id: int | None,
) -> list[int]:
    """根据最后一个已演节目，取当前顺序中从开场到该节目的前缀。"""

    if last_performed_program_id is None:
        return []
    current = list(order)
    if last_performed_program_id not in current:
        return []
    end = current.index(last_performed_program_id) + 1
    return current[:end]
