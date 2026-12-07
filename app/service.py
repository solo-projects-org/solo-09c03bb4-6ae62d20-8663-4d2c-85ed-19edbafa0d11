"""业务编排：把领域计算与 SQLite 持久化组合成用例。"""

from __future__ import annotations

from fractions import Fraction
from typing import Any

from . import db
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
