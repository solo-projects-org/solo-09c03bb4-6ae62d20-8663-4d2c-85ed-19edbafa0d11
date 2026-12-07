"""业务编排：把领域计算与 SQLite 持久化组合成用例。"""

from __future__ import annotations

from fractions import Fraction
from typing import Any

from . import db, diagnostics
from .diagnostics import DiagnosticError
from .domain import SamplingError, coerce_box_no, draw_sample, ht_estimate_rate


def issue_order(
    conn,
    *,
    box_numbers: list[str],
    k: int,
    seed: int | str | None = None,
    shelf_id: str | None = None,
    roster_version: int | None = None,
    source: str = "inline",
) -> dict[str, Any]:
    """计算并落库一张抽查单，返回可直接序列化的单据字典。

    盒号顺序与概率在发单瞬间固化为快照；之后底册换报不影响本单。
    """
    result = draw_sample(box_numbers, k, seed=seed)
    prob_rows = result["probability_rows"]

    # 落库前把 Fraction 等不可 JSON 化对象去掉，保留精确分子分母与文本
    probabilities_snapshot = [
        {
            "position": row["position"],
            "box_no": row["box_no"],
            "containing_combinations": row["containing_combinations"],
            "total_combinations": row["total_combinations"],
            "numerator": row["numerator"],
            "denominator": row["denominator"],
            "inclusion_probability": row["inclusion_probability"],
            "probability": row["probability"],
            "ht_weight": row["ht_weight"],
        }
        for row in prob_rows
    ]

    record = {
        "order_no": db.generate_order_no(conn),
        "shelf_id": shelf_id,
        "roster_version": roster_version,
        "status": "issued",
        "n": result["n"],
        "k": result["k"],
        "seed": result["seed"],
        "total_combinations": result["total_combinations"],
        "box_numbers": list(box_numbers),
        "probabilities": probabilities_snapshot,
        "sampled_positions": result["sampled_positions"],
        "sampled_boxes": result["sampled_boxes"],
        "source": source,
        "created_at": db.now_iso(),
    }
    return db.insert_order(conn, record)


def replace_roster(
    conn, shelf_id: str, box_numbers: list[str], *, source: str = "api"
) -> dict[str, Any]:
    return db.replace_roster(conn, shelf_id, box_numbers, source=source)


def get_order_or_404(conn, order_no: str) -> dict[str, Any]:
    order = db.get_order(conn, order_no)
    if order is None:
        raise SamplingError(
            "ORDER_NOT_FOUND", f"抽查单 {order_no} 不存在或未发出",
            status_code=404, order_no=order_no,
        )
    return order


def estimate_from_payload(order: dict[str, Any], payload: Any) -> dict[str, Any]:
    """校验审计请求并计算 Horvitz-Thompson 整架错录率估计。"""
    sampled_boxes = order["sampled_boxes"]
    sampled_set = set(sampled_boxes)

    observations: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload.observations:
        box_no = coerce_box_no(item.box_no)
        if box_no not in sampled_set:
            raise SamplingError(
                "BOX_NOT_IN_SAMPLE",
                f"盒《{box_no}》不在抽查单 {order['order_no']} 的抽中集合中，"
                f"HT 估计只需对抽中盒录入实测结果",
                order_no=order["order_no"],
                sampled_boxes=sampled_boxes,
                box_no=box_no,
            )
        if box_no in seen:
            raise SamplingError(
                "DUPLICATE_OBSERVATION", f"盒《{box_no}》的实测结果重复提交",
                box_no=box_no,
            )
        seen.add(box_no)

        if item.value is not None:
            value = Fraction(str(item.value))
            if value < 0 or value > 1:
                # 允许总量型？这里约定 value 为比率/指示量，限定 [0,1]
                raise SamplingError(
                    "INVALID_OBSERVATION_VALUE",
                    f"盒《{box_no}》的 value 应在 [0,1] 之间（错录指示或错录率）",
                    box_no=box_no, value=item.value,
                )
        elif item.misrecorded is not None:
            value = Fraction(1 if item.misrecorded else 0, 1)
        elif item.error_records is not None and item.records_checked is not None:
            if item.error_records > item.records_checked:
                raise SamplingError(
                    "INVALID_AUDIT_COUNTS",
                    f"盒《{box_no}》错录记录数不能大于检查记录数",
                    box_no=box_no,
                    error_records=item.error_records,
                    records_checked=item.records_checked,
                )
            value = Fraction(item.error_records, item.records_checked)
        else:
            raise SamplingError(
                "MISSING_OBSERVATION_VALUE",
                f"盒《{box_no}》必须提供 value、misrecorded 或 "
                "error_records+records_checked 之一",
                box_no=box_no,
            )
        observations.append({"box_no": box_no, "value": value})

    missing = [b for b in sampled_boxes if b not in seen]
    if missing:
        raise SamplingError(
            "MISSING_AUDIT_OBSERVATIONS",
            "Horvitz-Thompson 估计需要全部抽中盒的实测结果，缺少："
            + "、".join(f"《{b}》" for b in missing),
            order_no=order["order_no"],
            missing_boxes=missing,
            sampled_boxes=sampled_boxes,
        )

    probs_by_box: dict[str, Fraction] = {
        p["box_no"]: Fraction(p["numerator"], p["denominator"])
        for p in order["probabilities"]
    }
    return ht_estimate_rate(observations, probs_by_box, order["n"])


# ---------------------------------------------------------------------------
# 诊断用例：页登记 / OCR 回报 / 索引回执 / 对账查询
# ---------------------------------------------------------------------------

def register_order_pages(conn, order_no: str, payload: Any) -> dict[str, Any]:
    """按单号登记（或补扫换编号更新）抽中架位上的页码与当前扫描件编号。"""
    order = get_order_or_404(conn, order_no)
    sampled_positions = set(order["sampled_positions"])
    n = order["n"]

    if not payload.pages:
        raise DiagnosticError("EMPTY_PAGES", "pages 登记项不能为空")

    # 先做整批规范化与校验，避免半批写入
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for idx, item in enumerate(payload.pages, start=1):
        position = diagnostics.normalize_position(item.position, n=n)
        page_no = diagnostics.normalize_page_no(item.page_no)
        scan_no = diagnostics.normalize_scan_no(item.current_scan_no)
        if position not in sampled_positions:
            raise DiagnosticError(
                "POSITION_NOT_SAMPLED",
                f"架位 {position} 不在抽查单 {order_no} 发单时抽中的架位"
                f"{sorted(sampled_positions)} 中，不能登记页码",
                order_no=order_no,
                position=position,
                sampled_positions=order["sampled_positions"],
                index=idx,
            )
        key = (position, page_no)
        if key in seen:
            raise DiagnosticError(
                "DUPLICATE_PAGE_REGISTRATION",
                f"同一请求中架位 {position} 页码 {page_no} 登记了多次",
                position=position,
                page_no=page_no,
                index=idx,
            )
        seen.add(key)
        normalized.append(
            {"position": position, "page_no": page_no, "current_scan_no": scan_no}
        )

    results = [
        db.upsert_order_page(conn, order_no=order_no, **item) for item in normalized
    ]
    created = sum(1 for r in results if r["status"] == "created")
    updated = sum(1 for r in results if r["status"] == "updated")
    unchanged = sum(1 for r in results if r["status"] == "unchanged")
    return {
        "order_no": order_no,
        "received": len(results),
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "pages": results,
    }


def report_ocr(conn, order_no: str, payload: Any) -> dict[str, Any]:
    """登记一条 OCR 识别回报。

    * 原样重报（结果号相同且架位/页码/扫描件完全一致）：幂等，只记一次；
    * 同结果号改指别的来源：退回 422，已提交记录不被改写。
    """
    order = get_order_or_404(conn, order_no)
    position = diagnostics.normalize_position(payload.position, n=order["n"])
    page_no = diagnostics.normalize_page_no(payload.page_no)
    scan_no = diagnostics.normalize_scan_no(payload.scan_no)
    result_no = diagnostics.normalize_result_no(payload.result_no)

    existing = db.get_ocr_report(conn, order_no, result_no)
    if existing is not None:
        same_source = (
            int(existing["position"]) == position
            and str(existing["page_no"]) == page_no
            and str(existing["scan_no"]) == scan_no
        )
        if same_source:
            return {
                "order_no": order_no,
                "result_no": result_no,
                "status": "duplicate_ignored",
                "message": "与已提交 OCR 回报完全一致，原样重报只记一次",
                "report": {
                    "position": position,
                    "page_no": page_no,
                    "scan_no": scan_no,
                    "result_no": result_no,
                    "reported_at": existing["reported_at"],
                },
            }
        raise DiagnosticError(
            "OCR_RESULT_SOURCE_CONFLICT",
            f"识别结果号 {result_no} 已登记过别的来源"
            f"（架位 {existing['position']} 页码 {existing['page_no']} "
            f"扫描件 {existing['scan_no']}），同号改来源已退回；"
            "如确为新识别请使用新的唯一结果号",
            order_no=order_no,
            result_no=result_no,
            existing_report={
                "position": int(existing["position"]),
                "page_no": existing["page_no"],
                "scan_no": existing["scan_no"],
                "reported_at": existing["reported_at"],
            },
            rejected_report={
                "position": position,
                "page_no": page_no,
                "scan_no": scan_no,
            },
        )

    record = db.insert_ocr_report(
        conn,
        order_no=order_no,
        result_no=result_no,
        position=position,
        page_no=page_no,
        scan_no=scan_no,
    )
    return record


def report_index_receipt(conn, order_no: str, payload: Any) -> dict[str, Any]:
    """登记一条索引端回执（允许先于 OCR 回报到达）。

    * 同页同序号原样重报：幂等，只记一次；
    * 同页同序号改指另一结果号：退回 422。
    对账时每页只采用最大序号的回执（见 :func:`diagnose_order`）。
    """
    order = get_order_or_404(conn, order_no)
    position = diagnostics.normalize_position(payload.position, n=order["n"])
    page_no = diagnostics.normalize_page_no(payload.page_no)
    seq = diagnostics.normalize_seq(payload.seq)
    result_no = diagnostics.normalize_result_no(payload.result_no)

    existing = db.get_index_receipt(conn, order_no, position, page_no, seq)
    if existing is not None:
        if str(existing["result_no"]) == result_no:
            return {
                "order_no": order_no,
                "position": position,
                "page_no": page_no,
                "seq": seq,
                "result_no": result_no,
                "status": "duplicate_ignored",
                "message": "同页同序号回执完全一致，原样重报只记一次",
                "received_at": existing["received_at"],
            }
        raise DiagnosticError(
            "INDEX_RECEIPT_RESULT_CONFLICT",
            f"架位 {position} 页码 {page_no} 序号 {seq} 已采用结果号 "
            f"{existing['result_no']}，同页同序号改指 {result_no} 已退回；"
            "如确为新一次索引请递增序号后再报",
            order_no=order_no,
            position=position,
            page_no=page_no,
            seq=seq,
            existing_result_no=existing["result_no"],
            rejected_result_no=result_no,
        )

    return db.insert_index_receipt(
        conn,
        order_no=order_no,
        position=position,
        page_no=page_no,
        seq=seq,
        result_no=result_no,
    )


def diagnose(conn, order_no: str) -> dict[str, Any]:
    """基于同一已提交状态做只读对账，只返回有问题的页及相关编号。"""
    order = get_order_or_404(conn, order_no)
    result = diagnostics.diagnose_order(
        order_no=order_no,
        pages=db.list_order_pages(conn, order_no),
        ocr_reports=db.list_ocr_reports(conn, order_no),
        receipts=db.list_index_receipts(conn, order_no),
    )
    result["shelf_id"] = order.get("shelf_id")
    return result
