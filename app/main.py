"""补考筛查服务：FastAPI 接口层。

答题卡背面考号看不清时，阅卷员照常录分：
- 正面按考号录分，背面按扫描编号录分；
- 每张背面登记至多 8 个候选考号，填错可整体改填；
- 录完一叠答题卡可按批（至多 120 张）一次上传补录背分，回执按批号入库，
  同批号同内容重发直接读回原回执；
- 查询传入及格线，按候选把两面一一配齐后给出每个考号的结论。
"""

from __future__ import annotations

import math
import os
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from .db import (
    MAX_BATCH_ITEMS,
    MAX_CANDIDATES,
    BatchConflictError,
    CapacityError,
    Database,
    UnknownCandidateError,
    canonical_batch_items,
)
from .screening import compute_screening

NameStr = Annotated[str, Path(min_length=1, max_length=64)]


def _json_safe(obj):
    """把错误详情中的非有限浮点（NaN/Inf）替换为字符串，保证 422 响应可序列化。"""
    if isinstance(obj, float) and not math.isfinite(obj):
        return repr(obj)
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


# ---------- 请求 / 响应模型 ----------

class ScoreBody(BaseModel):
    score: float | None = Field(
        default=None, ge=0, allow_inf_nan=False,
        description="分数（非负有限数）；null 表示只登记、暂不录分（再次提交可更正）",
    )


class CandidatesBody(BaseModel):
    candidates: list[str] = Field(
        default_factory=list,
        max_length=MAX_CANDIDATES,
        description=f"候选考号，至多 {MAX_CANDIDATES} 个，整体替换（填错可改）",
    )


class BackScoreBatchItem(BaseModel):
    scan_id: str = Field(min_length=1, max_length=64, description="背面扫描编号")
    score: float = Field(ge=0, allow_inf_nan=False, description="非负有限分数")


class BackScoreBatchBody(BaseModel):
    items: list[BackScoreBatchItem] = Field(
        min_length=1,
        max_length=MAX_BATCH_ITEMS,
        description=f"补录清单，一批至多 {MAX_BATCH_ITEMS} 张；扫描号互不重复",
    )


class BackScoreBatchReceipt(BaseModel):
    exam_id: str
    batch_id: str
    filled: list[str] = Field(description="补录成功的扫描号")
    already_scored: list[str] = Field(description="已有分数（未覆盖）的扫描号")
    unregistered: list[str] = Field(description="未登记的扫描号")
    replayed: bool = Field(description="true 表示同批号同内容重发，读回的是原回执")


class FrontResult(BaseModel):
    exam_number: str
    verdict: Literal["passed", "makeup", "ambiguous", "pending"]
    front_score: float | None
    possible_scan_ids: list[str]
    totals_by_scan_id: dict[str, float] | None = None
    pass_evidence_scan_id: str | None = None
    fail_evidence_scan_id: str | None = None
    pending_scan_ids: list[str] | None = None
    front_score_missing: bool = False


class Summary(BaseModel):
    total: int
    passed: int
    makeup: int
    ambiguous: int
    pending: int


class ConflictInfo(BaseModel):
    reason: Literal["front_back_count_mismatch", "no_complete_matching"]
    detail: str
    front_count: int
    back_count: int
    matched_pairs: int | None = None
    unmatched_exam_numbers: list[str] = []
    unmatched_scan_ids: list[str] = []


class ScreeningResponse(BaseModel):
    exam_id: str
    passline: float
    status: Literal["ok", "conflict"]
    summary: Summary | None = None
    results: list[FrontResult] | None = None
    conflict: ConflictInfo | None = None


# ---------- 应用工厂 ----------

def create_app(db: Database) -> FastAPI:
    app = FastAPI(
        title="补考筛查服务",
        version="1.0.0",
        description=(
            "答题卡背面考号不清时的补考筛查：正面按考号录分、背面按扫描编号录分，"
            "按候选考号把两面一一配齐，依据及格线给出 通过/补考/歧义/待录 结论。"
        ),
    )
    app.state.db = db
    # 测试钩子：快照读取之后、推算之前调用（默认空），用于验证快照隔离。
    app.state.after_snapshot_hook = None
    # 测试钩子：批量补录校验清单之后、提交事务之前调用（默认空），
    # 用于验证"校验后他人抢先录分"时提交事务内的权威分类。
    app.state.batch_before_commit_hook = None

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(request: Request, exc: RequestValidationError):
        # 默认处理在错误详情含 NaN/Inf 输入时无法序列化，先清洗再返回
        return JSONResponse(
            status_code=422,
            content={"detail": _json_safe(jsonable_encoder(exc.errors()))},
        )

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse(url="/docs")

    @app.get("/health", tags=["meta"])
    def health():
        return {"status": "ok"}

    @app.put("/exams/{exam_id}/fronts/{exam_number}", tags=["entry"])
    def put_front(
        body: ScoreBody,
        exam_id: NameStr,
        exam_number: NameStr,
    ):
        """登记正面考号并按考号录分（重复提交即更正；score=null 只登记不录分）。"""
        try:
            db.upsert_front(exam_id, exam_number, body.score)
        except CapacityError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return {"exam_id": exam_id, "exam_number": exam_number, "score": body.score}

    @app.put("/exams/{exam_id}/backs/{scan_id}/score", tags=["entry"])
    def put_back_score(
        body: ScoreBody,
        exam_id: NameStr,
        scan_id: NameStr,
    ):
        """按扫描编号给背面录分（重复提交即更正）。"""
        try:
            db.upsert_back_score(exam_id, scan_id, body.score)
        except CapacityError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return {"exam_id": exam_id, "scan_id": scan_id, "score": body.score}

    @app.put("/exams/{exam_id}/backs/{scan_id}/candidates", tags=["entry"])
    def put_back_candidates(
        body: CandidatesBody,
        exam_id: NameStr,
        scan_id: NameStr,
    ):
        """整体替换一张背面的候选考号（至多 8 个，须为已登记的正面考号）。"""
        if len(set(body.candidates)) != len(body.candidates):
            raise HTTPException(status_code=422, detail="候选考号存在重复")
        try:
            db.replace_candidates(exam_id, scan_id, body.candidates)
        except CapacityError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except UnknownCandidateError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"候选考号未登记为正面考号: {', '.join(exc.unknown)}",
            )
        return {
            "exam_id": exam_id,
            "scan_id": scan_id,
            "candidates": body.candidates,
        }

    @app.put(
        "/exams/{exam_id}/back-score-batches/{batch_id}",
        response_model=BackScoreBatchReceipt,
        tags=["batch"],
    )
    def put_back_score_batch(
        body: BackScoreBatchBody,
        exam_id: NameStr,
        batch_id: NameStr,
        request: Request,
    ):
        """批量补录背面分数（录完一叠答题卡一次上传，同场一批至多 120 张）。

        只给已登记且缺分的背页补分；回执分列 补录成功 / 已有分数 / 未登记。
        本批新增分数与回执一次提交，失败时都不落库；考试详情与补考筛查只能
        看到整批提交前或提交后的分数。同场同批号重发：清单（扫描号+分数）
        相同就直接读回原回执（顺序可变，重启后、他站持写锁时都能读回）；
        同号换内容则退回 409。
        """
        items = [(it.scan_id, it.score) for it in body.items]
        scan_ids = [s for s, _ in items]
        if len(set(scan_ids)) != len(scan_ids):
            raise HTTPException(status_code=422, detail="扫描号存在重复")
        canonical = canonical_batch_items(items)
        # 先只读查批：已提交过的批次直接读回或退回（他站持写锁时也能读）
        stored = db.get_back_score_batch(exam_id, batch_id)
        if stored is not None:
            if stored["items_json"] == canonical:
                return BackScoreBatchReceipt(
                    exam_id=exam_id, batch_id=batch_id, **stored["receipt"], replayed=True
                )
            raise HTTPException(
                status_code=409, detail=f"批号 {batch_id!r} 已存在且清单内容不同"
            )
        # 校验清单：只读快照、不持写锁，期间其他工位照常录分；
        # 权威分类在提交事务内重做，校验后被他人抢先录分的背页归为已有分数。
        db.check_back_scores(exam_id, scan_ids)
        hook = request.app.state.batch_before_commit_hook
        if hook is not None:
            hook()
        try:
            receipt, replayed = db.apply_back_score_batch(exam_id, batch_id, items)
        except BatchConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return BackScoreBatchReceipt(
            exam_id=exam_id, batch_id=batch_id, **receipt, replayed=replayed
        )

    @app.get(
        "/exams/{exam_id}/back-score-batches/{batch_id}",
        response_model=BackScoreBatchReceipt,
        tags=["batch"],
    )
    def get_back_score_batch(exam_id: NameStr, batch_id: NameStr):
        """读回某批已提交的回执（核对用；他站持写锁时也能读）。"""
        stored = db.get_back_score_batch(exam_id, batch_id)
        if stored is None:
            raise HTTPException(status_code=404, detail="批次不存在")
        return BackScoreBatchReceipt(
            exam_id=exam_id, batch_id=batch_id, **stored["receipt"], replayed=True
        )

    @app.get("/exams/{exam_id}", tags=["query"])
    def get_exam(exam_id: NameStr):
        """查看一场考试当前已登记的全部数据（核对用）。"""
        data = db.overview(exam_id)
        if data is None:
            raise HTTPException(status_code=404, detail="考试不存在")
        return data

    @app.delete("/exams/{exam_id}", tags=["query"])
    def delete_exam(exam_id: NameStr):
        """清空一场考试（演示/重录用）。"""
        if not db.delete_exam(exam_id):
            raise HTTPException(status_code=404, detail="考试不存在")
        return {"deleted": exam_id}

    @app.get(
        "/exams/{exam_id}/screening",
        response_model=ScreeningResponse,
        response_model_exclude_none=True,
        tags=["query"],
    )
    def screening(
        request: Request,
        exam_id: NameStr,
        passline: float = Query(ge=0, description="及格线（总分 >= 及格线 为及格）"),
    ):
        """补考筛查：使用查询开始时刻的同一份已提交候选与分数推算。

        推算期间的候选更正与录分照常入库，但不影响本次结果。
        """
        with db.read_snapshot(exam_id) as snap:
            if snap is None:
                raise HTTPException(status_code=404, detail="考试不存在")
            hook = request.app.state.after_snapshot_hook
            if hook is not None:
                hook()
            return compute_screening(snap, passline)

    return app


def _default_db_path() -> str:
    return os.environ.get("APP_DB", os.path.join("data", "screening.db"))


app = create_app(Database(_default_db_path()))
