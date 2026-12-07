"""档案馆档架数字化抽查采样服务（FastAPI + SQLite）。

核心流程
--------
1. ``PUT/POST /api/shelves/{shelf_id}/roster`` 整架换报底册（按摆放顺序的盒号，<=100）。
2. ``POST /api/shelves/{shelf_id}/orders`` 按给定盒数 k 发抽查单；
   或直接 ``POST /api/sampling-orders`` 自带盒号发单（可顺带登记底册）。
3. 发单时在“所有不含相邻盒的 k 组合”上等概率抽一组，并返回每盒精确入样概率；
   若存在入样概率为 0 的盒，退回 422 并指出盒号。
4. ``GET /api/sampling-orders/{order_no}`` 按单号重取，返回发单当时的快照。
5. ``POST /api/sampling-orders/{order_no}/ht-estimate`` 用实测结果回推整架错录率。
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import db, service
from .diagnostics import DiagnosticError
from .domain import SamplingError
from .schemas import (
    EstimateIn,
    IndexReceiptIn,
    OcrReportIn,
    OrderCreateIn,
    PageRegisterIn,
    RosterIn,
    ShelfOrderIn,
)

SHELF_ID_RE = re.compile(r"^[\w.\-一-鿿]{1,64}$", re.UNICODE)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="档案馆档架不相邻抽查采样 API",
    description=(
        "接收单个档架按摆放顺序排列的盒号（最多 100 盒），按给定盒数从所有"
        "不含相邻盒的组合中等概率抽取一组，附每盒精确入样概率；"
        "存在永远抽不到的盒时退回并指出盒号；抽查单快照持久化，按单号重取不变。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(SamplingError)
async def sampling_error_handler(request: Request, exc: SamplingError) -> JSONResponse:
    # 扁平结构：code/message 与业务字段同时放在顶层，便于各类调用方与校验脚本取用
    content: dict[str, Any] = {
        "code": exc.code,
        "message": exc.message,
        "detail": exc.message,
    }
    content.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=content)


@app.exception_handler(DiagnosticError)
async def diagnostic_error_handler(request: Request, exc: DiagnosticError) -> JSONResponse:
    content: dict[str, Any] = {
        "code": exc.code,
        "message": exc.message,
        "detail": exc.message,
    }
    content.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=content)


def get_conn():
    conn = db.connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _check_shelf_id(shelf_id: str) -> str:
    shelf_id = (shelf_id or "").strip()
    if not SHELF_ID_RE.match(shelf_id):
        raise SamplingError(
            "INVALID_SHELF_ID",
            "档架编号只能包含中英文、数字、下划线、点、连字符，长度 1..64",
            shelf_id=shelf_id,
        )
    return shelf_id


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------

@app.get("/", tags=["meta"])
def root() -> dict[str, str]:
    return {
        "service": "archive-shelf-no-adjacent-sampling",
        "name": "档案馆档架不相邻抽查采样 API",
        "docs": "/docs",
        "health": "/health",
    }


@app.get("/health", tags=["meta"])
def health() -> dict[str, Any]:
    try:
        conn = db.connect()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {"status": "ok", "database": "ok"}
    except Exception as exc:  # pragma: no cover - 仅在环境异常时
        return JSONResponse(
            status_code=503, content={"status": "degraded", "database": str(exc)}
        )


# ---------------------------------------------------------------------------
# 底册：整架换报 / 查询 / 列表
# ---------------------------------------------------------------------------

@app.put(
    "/api/shelves/{shelf_id}/roster",
    tags=["roster"],
    summary="整架换报（覆盖）单个档架的盒号底册",
)
@app.post(
    "/api/shelves/{shelf_id}/roster",
    tags=["roster"],
    summary="整架换报（覆盖）单个档架的盒号底册",
)
def replace_shelf_roster(
    shelf_id: str,
    payload: RosterIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    shelf_id = _check_shelf_id(shelf_id)
    result = service.replace_roster(conn, shelf_id, payload.box_numbers, source="roster-api")
    return {
        "ok": True,
        "message": f"档架 {shelf_id} 底册已整架换报为第 {result['version']} 版，共 {result['n']} 盒",
        **result,
    }


@app.get(
    "/api/shelves/{shelf_id}/roster",
    tags=["roster"],
    summary="获取档架当前底册（按摆放顺序）",
)
def get_shelf_roster(
    shelf_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    shelf_id = _check_shelf_id(shelf_id)
    roster = db.get_current_roster(conn, shelf_id)
    if roster is None:
        raise SamplingError(
            "ROSTER_NOT_FOUND",
            f"档架 {shelf_id} 尚无底册，请先整架上报盒号",
            status_code=404, shelf_id=shelf_id,
        )
    return {"ok": True, **roster}


@app.get("/api/shelves", tags=["roster"], summary="列出所有已登记档架")
def list_shelves(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    return {"ok": True, "shelves": db.list_shelves(conn)}


# 底册别名路由（“底册/ledger”语义）
@app.put("/api/ledgers/{shelf_id}", tags=["roster-alias"], summary="底册换报别名")
@app.post("/api/ledgers/{shelf_id}", tags=["roster-alias"], summary="底册换报别名")
def replace_ledger_alias(
    shelf_id: str, payload: RosterIn, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return replace_shelf_roster(shelf_id, payload, conn)


@app.get("/api/ledgers/{shelf_id}", tags=["roster-alias"])
def get_ledger_alias(
    shelf_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return get_shelf_roster(shelf_id, conn)


# ---------------------------------------------------------------------------
# 抽查单
# ---------------------------------------------------------------------------

@app.post(
    "/api/shelves/{shelf_id}/orders",
    tags=["orders"],
    summary="基于档架当前底册发抽查单（盒号取最新整架版本的快照）",
)
def create_order_for_shelf(
    shelf_id: str,
    payload: ShelfOrderIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    shelf_id = _check_shelf_id(shelf_id)
    roster = db.get_current_roster(conn, shelf_id)
    if roster is None:
        raise SamplingError(
            "ROSTER_NOT_FOUND",
            f"档架 {shelf_id} 尚无底册，无法发单；请先 PUT /api/shelves/{shelf_id}/roster",
            status_code=404, shelf_id=shelf_id,
        )
    order = service.issue_order(
        conn,
        box_numbers=roster["box_numbers"],
        k=payload.k,
        seed=payload.seed,
        shelf_id=shelf_id,
        roster_version=roster["version"],
        source="shelf-roster",
    )
    return {"ok": True, "message": "抽查单已发出", **order}


@app.post(
    "/api/sampling-orders",
    tags=["orders"],
    summary="直接提交单架有序盒号并发抽查单（可带 shelf_id 顺带登记/换报底册）",
)
def create_order_inline(
    payload: OrderCreateIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    shelf_id = payload.shelf_id
    roster_version = None
    source = "inline"
    if shelf_id:
        shelf_id = _check_shelf_id(shelf_id)
        roster = service.replace_roster(
            conn, shelf_id, payload.box_numbers, source="order-inline-roster"
        )
        roster_version = roster["version"]
        source = "inline-with-roster"
    order = service.issue_order(
        conn,
        box_numbers=payload.box_numbers,
        k=payload.k,
        seed=payload.seed,
        shelf_id=shelf_id,
        roster_version=roster_version,
        source=source,
    )
    return {"ok": True, "message": "抽查单已发出", **order}


# 发单路由别名
@app.post("/api/sampling", tags=["orders-alias"])
def create_order_sampling_alias(
    payload: OrderCreateIn, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return create_order_inline(payload, conn)


@app.post("/api/orders", tags=["orders-alias"])
def create_order_alias(
    payload: OrderCreateIn, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return create_order_inline(payload, conn)


@app.get(
    "/api/sampling-orders/{order_no}",
    tags=["orders"],
    summary="按单号重取抽查单（永远返回发单当时的盒号与概率快照）",
)
def get_order(
    order_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return service.get_order_or_404(conn, order_no)


@app.get("/api/orders/{order_no}", tags=["orders-alias"])
def get_order_alias(
    order_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return service.get_order_or_404(conn, order_no)


@app.get("/api/sampling/{order_no}", tags=["orders-alias"])
def get_order_sampling_alias(
    order_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    return service.get_order_or_404(conn, order_no)


@app.get(
    "/api/sampling-orders",
    tags=["orders"],
    summary="列出抽查单（可按 shelf_id 过滤）",
)
def list_orders(
    shelf_id: str | None = None,
    limit: int = 100,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    if shelf_id:
        shelf_id = _check_shelf_id(shelf_id)
    orders = db.list_orders(conn, shelf_id=shelf_id, limit=limit)
    return {"ok": True, "count": len(orders), "orders": orders}


@app.post(
    "/api/sampling-orders/{order_no}/ht-estimate",
    tags=["estimate"],
    summary="录入抽中盒实测结果，用精确入样概率做 Horvitz-Thompson 整架错录率回推",
)
def ht_estimate(
    order_no: str,
    payload: EstimateIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    order = service.get_order_or_404(conn, order_no)
    estimate = service.estimate_from_payload(order, payload)
    return {
        "ok": True,
        "order_no": order_no,
        "shelf_id": order.get("shelf_id"),
        **estimate,
        "usage": (
            "observations 中每个抽中盒的 value 取 0/1（该盒是否有错录）时，"
            "estimated_rate 即整架错录盒占比；value 取盒内错录率时，"
            "estimated_rate 为按入样概率加权的整架错录率估计。"
        ),
    }


# ---------------------------------------------------------------------------
# 全文库检索诊断：页登记 / OCR 回报 / 索引回执 / 对账查询
# ---------------------------------------------------------------------------

@app.put(
    "/api/sampling-orders/{order_no}/pages",
    tags=["diagnostics"],
    summary="按单号+抽中架位登记页码与当前扫描件编号（补扫可换编号，原样重报幂等）",
)
@app.post(
    "/api/sampling-orders/{order_no}/pages",
    tags=["diagnostics"],
    summary="按单号+抽中架位登记页码与当前扫描件编号（补扫可换编号，原样重报幂等）",
)
def register_order_pages(
    order_no: str,
    payload: PageRegisterIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    result = service.register_order_pages(conn, order_no, payload)
    return {
        "ok": True,
        "message": (
            f"已登记 {result['received']} 页：新建 {result['created']}、"
            f"补扫换编号 {result['updated']}、原样不变 {result['unchanged']}"
        ),
        **result,
    }


@app.get(
    "/api/sampling-orders/{order_no}/pages",
    tags=["diagnostics"],
    summary="列出抽查单已登记的页（架位/页码/当前扫描件编号）",
)
def list_order_pages(
    order_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    service.get_order_or_404(conn, order_no)
    pages = db.list_order_pages(conn, order_no)
    return {"ok": True, "order_no": order_no, "count": len(pages), "pages": pages}


@app.post(
    "/api/sampling-orders/{order_no}/ocr-reports",
    tags=["diagnostics"],
    summary="上报 OCR 识别结果（架位/页码/扫描件编号/唯一结果号；原样重报只记一次，同号改来源退回）",
)
def report_ocr(
    order_no: str,
    payload: OcrReportIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    result = service.report_ocr(conn, order_no, payload)
    return {"ok": True, **result}


@app.post(
    "/api/sampling-orders/{order_no}/index-receipts",
    tags=["diagnostics"],
    summary="上报索引端回执（架位/页码/采用结果号/序号；可先于 OCR 到达，同页同序号改指退回）",
)
def report_index_receipt(
    order_no: str,
    payload: IndexReceiptIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    result = service.report_index_receipt(conn, order_no, payload)
    return {"ok": True, **result}


@app.get(
    "/api/sampling-orders/{order_no}/diagnostics",
    tags=["diagnostics"],
    summary="对账诊断：只列有问题的页及相关编号，区分四类问题并给出补跑 OCR / 重建索引建议",
)
def get_diagnostics(
    order_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    result = service.diagnose(conn, order_no)
    return {
        "ok": True,
        "message": (
            f"共登记 {result['registered_pages']} 页，发现 {result['problem_count']} 个问题页"
            f"（其中 {result['summary']['pending_pages']} 页等待回报、先保留疑点），"
            f"健康页 {result['healthy_pages']} 个未列出"
        ),
        **result,
    }
