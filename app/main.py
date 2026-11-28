"""FastAPI 应用：节目单录入、调序、撤回与查询。"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator, Sequence

from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from .schedule import (
    MoveError,
    apply_move,
    moved_programs,
    performed_prefix,
    replay_moves,
)
from .schemas import (
    InitializeRequest,
    MoveRequest,
    MoveResponse,
    PerformedInfo,
    PerformedReport,
    PerformedResponse,
    ProblemDetail,
    ProgramListResponse,
    ProgramOut,
    ReorderListResponse,
    ReorderRecord,
    RevokeRequest,
    RevokeResponse,
    ScheduleResponse,
)
from .store import (
    ProgramState,
    ScheduleState,
    StateInconsistent,
    StoredMove,
    connect,
    init_db,
    insert_move,
    insert_programs,
    load_program_state,
    load_state,
    mark_revoked,
    set_performed_marker,
    write_positions,
)

DEFAULT_DATABASE_PATH = os.environ.get("DATABASE_PATH", "data/schedule.db")

# 撤回旧调序时先无锁重算，再在写事务里复核最新记录。若期间有新调序落库，
# 最多重算这么多次，避免无限占用请求；每次都基于最新记录，绝不覆盖别人的写入。
REVOKE_PLAN_ATTEMPTS = 20

TAGS = [
    {"name": "节目单", "description": "录入初始顺序、查询当前演出顺序"},
    {"name": "调序", "description": "成组移动连续节目，记录调序编号"},
    {"name": "撤回", "description": "撤掉一笔调序并重算当前顺序"},
    {"name": "已演", "description": "上报最后一个已演完的节目，锁定已演区间"},
]


def _error(
    status_code: int,
    code: str,
    message: str,
    *,
    reorder_id: int | None = None,
    program_ids: list[int] | tuple[int, ...] | None = None,
) -> HTTPException:
    detail = ProblemDetail(
        code=code,
        message=message,
        reorder_id=reorder_id,
        program_ids=list(program_ids or []),
    ).model_dump()
    return HTTPException(status_code=status_code, detail=detail)


@contextmanager
def _write_transaction(database_path: str) -> Iterator[object]:
    with connect(database_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")


@contextmanager
def _read_snapshot(database_path: str) -> Iterator[object]:
    """让多次查询读到同一个快照，避免读到写入过程中的半新半旧状态。"""

    with connect(database_path) as conn:
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            conn.execute("ROLLBACK")


def _program_rows(state: ProgramState) -> list[ProgramOut]:
    current_position = {
        program_id: index for index, program_id in enumerate(state.order)
    }
    return [
        ProgramOut(
            id=program_id,
            title=state.titles.get(program_id, ""),
            initial_position=index,
            current_position=current_position[program_id],
        )
        for index, program_id in enumerate(state.initial_order)
    ]


def _performed_info(order: list[int], last_performed_program_id: int | None) -> PerformedInfo:
    return PerformedInfo(
        last_performed_program_id=last_performed_program_id,
        program_ids=performed_prefix(order, last_performed_program_id),
    )


def _validate_performed_id(state: ProgramState, program_id: int | None) -> None:
    if program_id is not None and program_id not in state.order:
        raise _error(
            status.HTTP_400_BAD_REQUEST,
            "unknown_program",
            f"最后一个已演节目不存在：{program_id}",
            program_ids=[program_id],
        )


def _resolve_marker(state: ProgramState, reported: int | None) -> int | None:
    """确定本次操作使用的已演边界。

    已演边界是一个前缀：请求里报的节目与已保存的标记取更靠后的一个。
    这样持久标记不会被单次请求里报出的更早节目放宽；请求里的值只影响本次
    操作，只有 ``POST /performance`` 才会保存标记。
    """

    _validate_performed_id(state, reported)
    persisted = state.last_performed_program_id
    if reported is None:
        return persisted
    if persisted is None:
        return reported
    positions = {program_id: index for index, program_id in enumerate(state.order)}
    later = reported if positions[reported] >= positions[persisted] else persisted
    return later


def _check_performed_guard(
    order_before: list[int],
    order_after: list[int],
    last_performed_program_id: int | None,
    *,
    reorder_id: int | None,
) -> None:
    """保证已演节目（从开场到最后一个已演节目）在新顺序中位次不变。"""

    if last_performed_program_id is None:
        return
    prefix = performed_prefix(order_before, last_performed_program_id)
    moved = moved_programs(order_before, order_after, prefix)
    if moved:
        raise _error(
            status.HTTP_409_CONFLICT,
            "performed_programs_would_move",
            "该操作会挪动已演节目，已拒绝；节目单和调序记录保持不变",
            reorder_id=reorder_id,
            program_ids=moved,
        )


def _move_error(error: MoveError) -> HTTPException:
    if error.code == "unknown_program":
        return _error(
            status.HTTP_400_BAD_REQUEST,
            error.code,
            error.message,
            reorder_id=error.reorder_id,
            program_ids=error.program_ids,
        )
    return _error(
        status.HTTP_409_CONFLICT,
        error.code,
        error.message,
        reorder_id=error.reorder_id,
        program_ids=error.program_ids,
    )


def _replay(initial_order: Sequence[int], moves: Sequence[StoredMove]):
    return replay_moves(
        initial_order,
        [
            (move.reorder_id, move.program_ids, move.before_program_id)
            for move in moves
        ],
    )


def _revoke_plan(
    state: ScheduleState, reorder_id: int
) -> tuple[list[int] | None, MoveError | None]:
    """从初始顺序重放除目标外的有效调序，得到撤回后的顺序。"""

    remaining = [move for move in state.active_moves if move.reorder_id != reorder_id]
    return _replay(state.initial_order, remaining)


def create_app(database_path: str | None = None) -> FastAPI:
    db_path = database_path or os.environ.get("DATABASE_PATH", DEFAULT_DATABASE_PATH)
    init_db(db_path)

    app = FastAPI(
        title="小剧场节目单 API",
        version="1.1.0",
        description=(
            "录入节目单初始顺序，按组移动连续节目，并可单独撤回某一笔调序。\n\n"
            "当前顺序随每次调序/撤回在同一事务内落库，查询与常规调序不重放历史；"
            "撤回旧调序会先重算再按最新调序记录与已演范围复核。"
        ),
        openapi_tags=TAGS,
    )
    app.state.database_path = db_path

    @app.exception_handler(StateInconsistent)
    async def _inconsistent_handler(request: Request, exc: StateInconsistent):
        detail = ProblemDetail(
            code="state_inconsistent",
            message=str(exc),
        ).model_dump()
        return JSONResponse(status_code=500, content={"detail": detail})

    @app.get("/health", summary="健康检查")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(
        "/programs/initialize",
        response_model=ProgramListResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["节目单"],
        summary="录入节目单初始顺序",
        description=(
            "按开场到收场的顺序提交节目固定编号。只允许录入一次；"
            "如需重来，请清空 SQLite 数据（Compose 环境可 `docker compose down -v`）。"
        ),
    )
    def initialize(payload: InitializeRequest) -> ProgramListResponse:
        programs = [(program.id, program.title) for program in payload.programs]
        with _write_transaction(db_path) as conn:
            state = load_program_state(conn)
            if state.initialized:
                raise _error(
                    status.HTTP_409_CONFLICT,
                    "already_initialized",
                    "节目单已录入；如需重来请清空数据库",
                )
            insert_programs(conn, programs)
            state = load_program_state(conn)
        return ProgramListResponse(
            initialized=True,
            programs=_program_rows(state),
            program_ids=state.order,
        )

    @app.get(
        "/programs",
        response_model=ProgramListResponse,
        tags=["节目单"],
        summary="查询当前节目单",
    )
    def list_programs() -> ProgramListResponse:
        with _read_snapshot(db_path) as conn:
            state = load_program_state(conn)
        return ProgramListResponse(
            initialized=state.initialized,
            programs=_program_rows(state) if state.initialized else [],
            program_ids=state.order,
        )

    @app.get(
        "/schedule",
        response_model=ScheduleResponse,
        tags=["节目单"],
        summary="查询当前演出顺序及已演区间",
        description=(
            "直接读取已落库的当前位次，开销只与节目数量有关。传入最后一个已演完的"
            "节目，返回从开场到该节目的已演节目列表；这些节目在后续调序/撤回中"
            "必须留在原位。"
        ),
    )
    def get_schedule(
        last_performed_program_id: int | None = Query(
            None,
            gt=0,
            description="最后一个已演完的节目编号（可选；不传则用已保存的标记）",
        )
    ) -> ScheduleResponse:
        with _read_snapshot(db_path) as conn:
            state = load_program_state(conn)
        if not state.initialized:
            return ScheduleResponse(
                initialized=False,
                performed=PerformedInfo(last_performed_program_id=None),
            )
        _validate_performed_id(state, last_performed_program_id)
        marker = _resolve_marker(state, last_performed_program_id)
        return ScheduleResponse(
            initialized=True,
            program_ids=state.order,
            programs=_program_rows(state),
            performed=_performed_info(state.order, marker),
        )

    @app.post(
        "/performance",
        response_model=PerformedResponse,
        tags=["已演"],
        summary="上报最后一个已演完的节目",
        description=(
            "场务上报后，系统会保存该标记：从开场到这一项的节目在后续调序与撤回中"
            "都必须留在原位。已演区间只前进不回退：报更早的节目不会缩小保护范围。"
            "上报只读写一条标记记录，不依赖调序历史长度。"
        ),
    )
    def report_performed(payload: PerformedReport) -> PerformedResponse:
        with _write_transaction(db_path) as conn:
            state = load_program_state(conn)
            if not state.initialized:
                raise _error(
                    status.HTTP_409_CONFLICT,
                    "not_initialized",
                    "尚未录入节目单，请先调用 /programs/initialize",
                )
            marker = _resolve_marker(state, payload.last_performed_program_id)
            assert marker is not None
            set_performed_marker(conn, marker)
        return PerformedResponse(
            last_performed_program_id=marker,
            performed=_performed_info(state.order, marker),
            order=state.order,
        )

    @app.get(
        "/reorders",
        response_model=ReorderListResponse,
        tags=["调序"],
        summary="查询调序记录",
        description="按调序编号升序返回全部记录（含已撤回），并附当前有效顺序。",
    )
    def list_reorders() -> ReorderListResponse:
        with _read_snapshot(db_path) as conn:
            state = load_state(conn)
        return ReorderListResponse(
            records=[
                ReorderRecord(
                    reorder_id=move.reorder_id,
                    program_ids=move.program_ids,
                    before_program_id=move.before_program_id,
                    status="revoked" if move.revoked else "active",
                    created_at=move.created_at,
                )
                for move in state.all_moves
            ],
            order=state.order,
        )

    @app.post(
        "/reorders",
        response_model=MoveResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["调序"],
        summary="把一组连续节目移到指定节目之前",
        description=(
            "节目组必须是当前顺序中连续的一段，且按当前顺序给出，否则拒绝。"
            "可选传入最后一个已演节目（只对本次操作生效）；若本次调序会挪动"
            "已演节目则拒绝。已通过 POST /performance 上报的标记会一直生效。"
            "成功返回调序编号；当前顺序直接更新，不重放历史。"
        ),
    )
    def create_reorder(payload: MoveRequest) -> MoveResponse:
        with _write_transaction(db_path) as conn:
            state = load_program_state(conn)
            if not state.initialized:
                raise _error(
                    status.HTTP_409_CONFLICT,
                    "not_initialized",
                    "尚未录入节目单，请先调用 /programs/initialize",
                )
            marker = _resolve_marker(state, payload.last_performed_program_id)

            new_order, error = apply_move(
                state.order,
                payload.program_ids,
                payload.before_program_id,
            )
            if error is not None:
                raise _move_error(error)
            assert new_order is not None
            _check_performed_guard(
                state.order,
                new_order,
                marker,
                reorder_id=None,
            )

            move = insert_move(
                conn, list(payload.program_ids), payload.before_program_id
            )
            write_positions(conn, new_order)
            order = new_order

        return MoveResponse(
            reorder_id=move.reorder_id,
            program_ids=move.program_ids,
            before_program_id=move.before_program_id,
            order=order,
            performed=_performed_info(order, marker),
        )

    @app.post(
        "/reorders/{reorder_id}/revoke",
        response_model=RevokeResponse,
        tags=["撤回"],
        summary="撤回一笔调序",
        description=(
            "把指定调序标记为撤回，并从初始顺序重放其余有效调序得到新顺序。\n\n"
            "重算在写事务之外进行，期间场务仍可提交新调序和已演上报；生效前会在"
            "写事务内按最新调序记录和已演范围复核，期间办成的操作都会保留。\n\n"
            "若重放中某笔调序的节目组已不再连续/顺序已变，返回 409 并指出卡住的调序编号；"
            "若撤回后最终顺序会挪动已演节目，返回 409 并指出被挪动的节目。"
            "任何失败都不会改动节目单或调序记录。"
        ),
    )
    def revoke_reorder(reorder_id: int, payload: RevokeRequest | None = None) -> RevokeResponse:
        if payload is None:
            payload = RevokeRequest()
        reported = payload.last_performed_program_id

        for _ in range(REVOKE_PLAN_ATTEMPTS):
            # 1) 无锁重算：读取快照、按历史重放，不阻塞其他请求。
            with _read_snapshot(db_path) as conn:
                snapshot = load_state(conn)
            _validate_revoke_target(snapshot, reorder_id)
            _validate_performed_id(snapshot, reported)
            # 防御性校验：物化位次应等于当前有效调序的重放结果。放在写事务之外，
            # 避免长时间占用写锁；写事务内用调序集合比对确认历史未变化即可。
            _verify_materialized_order(snapshot)
            planned_order, plan_error = _revoke_plan(snapshot, reorder_id)
            planned_active = _active_ids(snapshot, reorder_id)

            # 2) 写事务内复核并生效。复核针对最新落库的记录与已演标记，而不是
            #    快照；期间场务办成的新调序和上报都已提交，这里只做一致性校验。
            #    若快照已过期就回到第 1 步按最新记录重算，绝不覆盖别人的写入。
            with _write_transaction(db_path) as conn:
                latest = load_state(conn)
                _validate_revoke_target(latest, reorder_id)
                _validate_performed_id(latest, reported)
                if _active_ids(latest, reorder_id) != planned_active:
                    # 快照之后有新调序/撤回生效；放弃本次重算，按最新记录重来。
                    continue
                if plan_error is not None:
                    # 参与重放的调序完全相同，冲突在最新记录下依然成立。
                    raise _chain_conflict(reorder_id, plan_error)
                assert planned_order is not None

                marker = _resolve_marker(latest, reported)
                _check_performed_guard(
                    latest.order,
                    planned_order,
                    marker,
                    reorder_id=reorder_id,
                )
                mark_revoked(conn, reorder_id)
                write_positions(conn, planned_order)

            return RevokeResponse(
                reorder_id=reorder_id,
                revoked=True,
                order=planned_order,
                performed=_performed_info(planned_order, marker),
            )

        raise _error(
            status.HTTP_409_CONFLICT,
            "reorder_history_changed",
            "撤回重算期间调序记录多次变化，未执行撤回；此间的调序与已演上报均已保留，请重试",
            reorder_id=reorder_id,
        )

    return app


def _validate_revoke_target(state: ScheduleState, reorder_id: int) -> None:
    if not state.initialized:
        raise _error(
            status.HTTP_409_CONFLICT,
            "not_initialized",
            "尚未录入节目单，请先调用 /programs/initialize",
        )
    target = next(
        (move for move in state.all_moves if move.reorder_id == reorder_id),
        None,
    )
    if target is None:
        raise _error(
            status.HTTP_404_NOT_FOUND,
            "reorder_not_found",
            f"调序 #{reorder_id} 不存在",
            reorder_id=reorder_id,
        )
    if target.revoked:
        raise _error(
            status.HTTP_409_CONFLICT,
            "already_revoked",
            f"调序 #{reorder_id} 已撤回",
            reorder_id=reorder_id,
        )


def _verify_materialized_order(state: ScheduleState) -> None:
    """撤回落库前核对：物化位次必须等于当前有效调序的重放结果。

    正常写入路径始终满足该不变量；这里只是防止位次被外部改动后，撤回基于
    错误的前序状态生效。只有撤回会付出这一次重放。
    """

    expected, error = _replay(state.initial_order, state.active_moves)
    if error is not None:
        raise StateInconsistent(f"当前调序记录无法重放：{error.message}")
    if expected != state.order:
        raise StateInconsistent("当前位次与调序记录不一致，请检查数据库")


def _active_ids(state: ScheduleState, exclude_reorder_id: int) -> frozenset[int]:
    """撤回后应当参与重放的调序编号集合，用于判断快照是否已过期。"""

    return frozenset(
        move.reorder_id
        for move in state.active_moves
        if move.reorder_id != exclude_reorder_id
    )


def _chain_conflict(reorder_id: int, error: MoveError) -> HTTPException:
    return _error(
        status.HTTP_409_CONFLICT,
        "reorder_chain_conflict",
        f"撤回 #{reorder_id} 后，调序 #{error.reorder_id} 无法按原样成立："
        f"{error.message}；节目单和调序记录保持不变",
        reorder_id=error.reorder_id,
        program_ids=error.program_ids,
    )


app = create_app()
