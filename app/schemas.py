"""请求与响应模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class ProgramIn(BaseModel):
    id: int = Field(..., gt=0, description="节目固定编号")
    title: str = Field("", max_length=200, description="节目名称（可选）")

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        return value.strip()


class InitializeRequest(BaseModel):
    programs: list[ProgramIn] = Field(
        ...,
        min_length=1,
        description="按开场到收场的初始顺序给出的节目",
    )

    @field_validator("programs")
    @classmethod
    def unique_ids(cls, value: list[ProgramIn]) -> list[ProgramIn]:
        ids = [program.id for program in value]
        if len(set(ids)) != len(ids):
            raise ValueError("节目编号不能重复")
        return value


class ProgramOut(BaseModel):
    id: int
    title: str
    initial_position: int
    current_position: int


class ProgramListResponse(BaseModel):
    initialized: bool
    programs: list[ProgramOut]
    program_ids: list[int]


class PerformedInfo(BaseModel):
    last_performed_program_id: int | None
    program_ids: list[int] = Field(
        default_factory=list,
        description="从开场到最后一个已演节目的节目，均须留在当前位次",
    )


class ScheduleResponse(BaseModel):
    initialized: bool
    program_ids: list[int] = Field(default_factory=list)
    programs: list[ProgramOut] = Field(default_factory=list)
    performed: PerformedInfo


class MoveRequest(BaseModel):
    program_ids: list[int] = Field(
        ...,
        min_length=1,
        description="一组当前连续且按当前顺序给出的节目编号",
    )
    before_program_id: int = Field(..., gt=0, description="移到该节目之前")
    last_performed_program_id: int | None = Field(
        None,
        gt=0,
        description=(
            "可选：最后一个已演完的节目；只约束本次操作，不会保存为标记。"
            "若已有更靠后的已保存标记，以更靠后的为准"
        ),
    )

    @field_validator("program_ids")
    @classmethod
    def unique_program_ids(cls, value: list[int]) -> list[int]:
        if any(program_id <= 0 for program_id in value):
            raise ValueError("节目编号必须为正整数")
        if len(set(value)) != len(value):
            raise ValueError("节目组内不能有重复节目")
        return value


class MoveResponse(BaseModel):
    reorder_id: int
    program_ids: list[int]
    before_program_id: int
    order: list[int]
    performed: PerformedInfo


class RevokeRequest(BaseModel):
    last_performed_program_id: int | None = Field(
        None,
        gt=0,
        description=(
            "可选：最后一个已演完的节目；只约束本次撤回，不会保存为标记。"
            "若已有更靠后的已保存标记，以更靠后的为准"
        ),
    )


class PerformedReport(BaseModel):
    last_performed_program_id: int = Field(
        ..., gt=0, description="最后一个已演完的节目编号"
    )


class PerformedResponse(BaseModel):
    last_performed_program_id: int
    performed: PerformedInfo
    order: list[int]


class RevokeResponse(BaseModel):
    reorder_id: int
    revoked: bool
    order: list[int]
    performed: PerformedInfo


class ReorderRecord(BaseModel):
    reorder_id: int
    program_ids: list[int]
    before_program_id: int
    status: str
    created_at: str


class ReorderListResponse(BaseModel):
    records: list[ReorderRecord]
    order: list[int]


class ProblemDetail(BaseModel):
    code: str
    message: str
    reorder_id: int | None = None
    program_ids: list[int] = Field(default_factory=list)
