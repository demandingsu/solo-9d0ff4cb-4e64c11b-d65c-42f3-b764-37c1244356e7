"""FastAPI 应用：节目单录入、调序、撤回与查询。"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from .schedule import MoveError, apply_move, moved_programs, performed_prefix, replay_moves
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
    ScheduleState,
    StateInconsistent,
    connect,
    init_db,
    insert_move,
    insert_programs,
    load_state,
    mark_revoked,
    set_performed_marker,
)

DEFAULT_DATABASE_PATH = os.environ.get("DATABASE_PATH", "data/schedule.db")

TAGS = [
    {"name": "节目单", "description": "录入初始顺序、查询当前演出顺序"},
    {"name": "调序", "description": "成组移动连续节目，记录调序编号"},
    {"name": "撤回", "description": "撤掉一笔调序并重放其余调序"},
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


def _program_rows(state: ScheduleState) -> list[ProgramOut]:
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


def _validate_performed_id(state: ScheduleState, program_id: int | None) -> None:
    if program_id is not None and program_id not in state.order:
        raise _error(
            status.HTTP_400_BAD_REQUEST,
            "unknown_program",
            f"最后一个已演节目不存在：{program_id}",
            program_ids=[program_id],
        )


def _resolve_marker(state: ScheduleState, reported: int | None) -> int | None:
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
    later = max(
        (reported, persisted), key=lambda program_id: state.order.index(program_id)
    )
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


def create_app(database_path: str | None = None) -> FastAPI:
    db_path = database_path or os.environ.get("DATABASE_PATH", DEFAULT_DATABASE_PATH)
    init_db(db_path)

    app = FastAPI(
        title="小剧场节目单 API",
        version="1.0.0",
        description=(
            "录入节目单初始顺序，按组移动连续节目，并可单独撤回某一笔调序。\n\n"
            "撤回时会从初始顺序重放其余调序：若某笔所选节目已不再连续或顺序已变，"
            "或最终顺序会挪动已演节目，则整次撤回被拒绝，节目单与调序记录保持原状。"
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
            state = load_state(conn)
            if state.initialized:
                raise _error(
                    status.HTTP_409_CONFLICT,
                    "already_initialized",
                    "节目单已录入；如需重来请清空数据库",
                )
            insert_programs(conn, programs)
            state = load_state(conn)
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
            state = load_state(conn)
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
            "传入最后一个已演完的节目，返回从开场到该节目的已演节目列表；"
            "这些节目在后续调序/撤回中必须留在原位。"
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
            state = load_state(conn)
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
        ),
    )
    def report_performed(payload: PerformedReport) -> PerformedResponse:
        with _write_transaction(db_path) as conn:
            state = load_state(conn)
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
            "成功返回调序编号。"
        ),
    )
    def create_reorder(payload: MoveRequest) -> MoveResponse:
        with _write_transaction(db_path) as conn:
            state = load_state(conn)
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
            # 以落库后重放的结果为准，防止记录与返回不一致。
            committed = load_state(conn)
            if committed.order != new_order:
                raise _error(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    "state_inconsistent",
                    "落库后的顺序与预期不一致",
                )

        return MoveResponse(
            reorder_id=move.reorder_id,
            program_ids=move.program_ids,
            before_program_id=move.before_program_id,
            order=committed.order,
            performed=_performed_info(committed.order, marker),
        )

    @app.post(
        "/reorders/{reorder_id}/revoke",
        response_model=RevokeResponse,
        tags=["撤回"],
        summary="撤回一笔调序",
        description=(
            "把指定调序标记为撤回，并从初始顺序重放其余有效调序。\n\n"
            "若重放中某笔调序的节目组已不再连续/顺序已变，返回 409 并指出卡住的调序编号；"
            "若撤回后最终顺序会挪动已演节目，返回 409 并指出被挪动的节目。"
            "任何失败都不会改动节目单或调序记录。"
        ),
    )
    def revoke_reorder(reorder_id: int, payload: RevokeRequest | None = None) -> RevokeResponse:
        if payload is None:
            payload = RevokeRequest()
        with _write_transaction(db_path) as conn:
            state = load_state(conn)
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
            marker = _resolve_marker(state, payload.last_performed_program_id)

            remaining = [move for move in state.active_moves if move.reorder_id != reorder_id]
            new_order, error = replay_moves(
                state.initial_order,
                [
                    (move.reorder_id, move.program_ids, move.before_program_id)
                    for move in remaining
                ],
            )
            if error is not None:
                raise _error(
                    status.HTTP_409_CONFLICT,
                    "reorder_chain_conflict",
                    f"撤回 #{reorder_id} 后，调序 #{error.reorder_id} 无法按原样成立："
                    f"{error.message}；节目单和调序记录保持不变",
                    reorder_id=error.reorder_id,
                    program_ids=error.program_ids,
                )
            assert new_order is not None
            _check_performed_guard(
                state.order,
                new_order,
                marker,
                reorder_id=reorder_id,
            )

            mark_revoked(conn, reorder_id)
            committed = load_state(conn)
            if committed.order != new_order:
                raise _error(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    "state_inconsistent",
                    "落库后的顺序与预期不一致",
                )

        return RevokeResponse(
            reorder_id=reorder_id,
            revoked=True,
            order=committed.order,
            performed=_performed_info(committed.order, marker),
        )

    return app


app = create_app()
