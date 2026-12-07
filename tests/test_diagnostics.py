"""诊断对账纯领域逻辑测试：四类问题判定、最大序号对账、等待语义、字段规范化。"""

from __future__ import annotations

import pytest

from app.diagnostics import (
    ACTION_AWAIT,
    ACTION_REBUILD,
    ACTION_RERUN_OCR,
    DiagnosticError,
    ISSUE_CROSSED_PAGE,
    ISSUE_MISSING_RECEIPT,
    ISSUE_OCR_NOT_ARRIVED,
    ISSUE_OLD_SCAN,
    diagnose_order,
    normalize_page_no,
    normalize_position,
    normalize_result_no,
    normalize_scan_no,
    normalize_seq,
)


def page(position: int, page_no: str, scan: str) -> dict:
    return {"position": position, "page_no": page_no, "current_scan_no": scan}


def ocr(position: int, page_no: str, scan: str, result: str) -> dict:
    return {"position": position, "page_no": page_no, "scan_no": scan, "result_no": result}


def receipt(position: int, page_no: str, seq: int, result: str) -> dict:
    return {"position": position, "page_no": page_no, "seq": seq, "result_no": result}


# ---------------------------------------------------------------------------
# 字段规范化
# ---------------------------------------------------------------------------

def test_normalize_code_accepts_int_and_strips_string():
    assert normalize_page_no(12) == "12"
    assert normalize_page_no("  P-01 ") == "P-01"
    assert normalize_scan_no(9001) == "9001"
    assert normalize_result_no("R-1") == "R-1"


def test_normalize_rejects_blank_bool_and_float_fraction():
    with pytest.raises(DiagnosticError) as ei:
        normalize_page_no("   ")
    assert ei.value.code == "INVALID_PAGE_NO"
    with pytest.raises(DiagnosticError):
        normalize_scan_no(True)
    with pytest.raises(DiagnosticError):
        normalize_result_no(1.5)
    # 整数值浮点允许转成整数字符串
    assert normalize_scan_no(2.0) == "2"


def test_normalize_position_and_seq():
    assert normalize_position(3, n=5) == 3
    with pytest.raises(DiagnosticError) as ei:
        normalize_position(0)
    assert ei.value.code == "INVALID_POSITION"
    with pytest.raises(DiagnosticError) as ei:
        normalize_position(6, n=5)
    assert ei.value.code == "POSITION_OUT_OF_RANGE"
    with pytest.raises(DiagnosticError):
        normalize_position(True, n=5)
    assert normalize_seq(1) == 1
    with pytest.raises(DiagnosticError) as ei:
        normalize_seq(0)
    assert ei.value.code == "INVALID_SEQ"


# ---------------------------------------------------------------------------
# 诊断主流程
# ---------------------------------------------------------------------------

def test_empty_registration_has_no_problems():
    out = diagnose_order(pages=[], ocr_reports=[], receipts=[], order_no="SP-X")
    assert out["problem_pages"] == []
    assert out["registered_pages"] == 0
    assert out["problem_count"] == 0


def test_healthy_page_not_listed():
    pages = [page(2, "p1", "S1")]
    reports = [ocr(2, "p1", "S1", "R1")]
    receipts = [receipt(2, "p1", 1, "R1")]
    out = diagnose_order(pages=pages, ocr_reports=reports, receipts=receipts)
    assert out["problem_pages"] == []
    assert out["healthy_pages"] == 1


def test_missing_index_receipt_is_pending():
    out = diagnose_order(
        pages=[page(2, "p1", "S1")],
        ocr_reports=[ocr(2, "p1", "S1", "R1")],
        receipts=[],
    )
    prob = out["problem_pages"][0]
    assert prob["issue_code"] == ISSUE_MISSING_RECEIPT
    assert prob["action"] == ACTION_AWAIT
    assert prob["available_result_nos"] == []
    assert out["summary"]["pending_pages"] == 1


def test_receipt_can_arrive_before_ocr_and_is_pending():
    # 索引回执先到，OCR 回报尚未到达 -> 引用的识别回报未到（等待类）
    out = diagnose_order(
        pages=[page(2, "p1", "S1")],
        ocr_reports=[],
        receipts=[receipt(2, "p1", 1, "R-LATE")],
    )
    prob = out["problem_pages"][0]
    assert prob["issue_code"] == ISSUE_OCR_NOT_ARRIVED
    assert prob["referenced_result_no"] == "R-LATE"
    assert prob["adopted_seq"] == 1
    assert prob["action"] == ACTION_AWAIT

    # 迟到的 OCR 回报到达后，同一页转为健康页（从问题清单消失）
    out2 = diagnose_order(
        pages=[page(2, "p1", "S1")],
        ocr_reports=[ocr(2, "p1", "S1", "R-LATE")],
        receipts=[receipt(2, "p1", 1, "R-LATE")],
    )
    assert out2["problem_pages"] == []
    assert out2["healthy_pages"] == 1


def test_reconciliation_uses_max_seq_per_page():
    pages = [page(2, "p1", "S1")]
    reports = [ocr(2, "p1", "S1", "R1"), ocr(2, "p1", "S1", "R2")]

    # seq=1 错误指向 R9（不存在），seq=2 正确指向 R2 -> 采用最大序号 2，页面健康
    out = diagnose_order(
        pages=pages,
        ocr_reports=reports,
        receipts=[receipt(2, "p1", 1, "R9"), receipt(2, "p1", 2, "R2")],
    )
    assert out["problem_pages"] == []

    # 反过来：seq=1 正确，seq=2 改指不存在的 R9 -> 按最大序号判为“回报未到”
    out2 = diagnose_order(
        pages=pages,
        ocr_reports=reports,
        receipts=[receipt(2, "p1", 1, "R1"), receipt(2, "p1", 2, "R9")],
    )
    prob = out2["problem_pages"][0]
    assert prob["issue_code"] == ISSUE_OCR_NOT_ARRIVED
    assert prob["adopted_seq"] == 2
    assert prob["referenced_result_no"] == "R9"


def test_index_crossed_page_with_available_current_scan_result():
    # 索引把 p1 指到了同架位 p2 的识别结果 -> 串页；本页当前扫描件另有 OCR 结果可重建
    pages = [page(2, "p1", "S1"), page(2, "p2", "S1")]
    reports = [
        ocr(2, "p1", "S1", "R-P1"),
        ocr(2, "p2", "S1", "R-P2"),
    ]
    receipts = [
        receipt(2, "p1", 1, "R-P2"),   # 串页
        receipt(2, "p2", 1, "R-P2"),
    ]
    out = diagnose_order(pages=pages, ocr_reports=reports, receipts=receipts)
    assert len(out["problem_pages"]) == 1
    prob = out["problem_pages"][0]
    assert prob["position"] == 2 and prob["page_no"] == "p1"
    assert prob["issue_code"] == ISSUE_CROSSED_PAGE
    assert prob["result_actual_page_no"] == "p2"
    assert prob["action"] == ACTION_REBUILD
    assert prob["available_result_nos"] == ["R-P1"]


def test_index_crossed_page_without_current_scan_result_asks_rerun_ocr():
    pages = [page(2, "p1", "S1"), page(2, "p2", "S1")]
    reports = [ocr(2, "p2", "S1", "R-P2")]  # p1 当前扫描件完全没有 OCR 结果
    receipts = [receipt(2, "p1", 1, "R-P2")]
    out = diagnose_order(pages=pages, ocr_reports=reports, receipts=receipts)
    prob = next(p for p in out["problem_pages"] if p["page_no"] == "p1")
    assert prob["issue_code"] == ISSUE_CROSSED_PAGE
    assert prob["action"] == ACTION_RERUN_OCR
    assert prob["available_result_nos"] == []
    assert "补跑 OCR" in prob["recommendation"]
    # p2 没有索引回执，按“缺索引回执”等待类处理，不与串页结论混淆
    p2 = next(p for p in out["problem_pages"] if p["page_no"] == "p2")
    assert p2["issue_code"] == ISSUE_MISSING_RECEIPT
    assert p2["action"] == ACTION_AWAIT


def test_index_used_old_scan_rebuild_then_rerun():
    pages = [page(2, "p1", "S2")]  # 当前扫描件已换成 S2

    # 情形 A：当前扫描件 S2 已有新 OCR 结果 -> 重建索引
    reports_a = [
        ocr(2, "p1", "S1", "R-OLD"),
        ocr(2, "p1", "S2", "R-NEW"),
    ]
    out_a = diagnose_order(
        pages=pages, ocr_reports=reports_a,
        receipts=[receipt(2, "p1", 1, "R-OLD")],
    )
    prob_a = out_a["problem_pages"][0]
    assert prob_a["issue_code"] == ISSUE_OLD_SCAN
    assert prob_a["indexed_scan_no"] == "S1"
    assert prob_a["current_scan_no"] == "S2"
    assert prob_a["action"] == ACTION_REBUILD
    assert prob_a["available_result_nos"] == ["R-NEW"]

    # 情形 B：当前扫描件 S2 没有任何 OCR 结果 -> 提示补跑 OCR
    reports_b = [ocr(2, "p1", "S1", "R-OLD")]
    out_b = diagnose_order(
        pages=pages, ocr_reports=reports_b,
        receipts=[receipt(2, "p1", 1, "R-OLD")],
    )
    prob_b = out_b["problem_pages"][0]
    assert prob_b["issue_code"] == ISSUE_OLD_SCAN
    assert prob_b["action"] == ACTION_RERUN_OCR
    assert "补跑 OCR" in prob_b["recommendation"]


def test_crossed_position_is_also_crossed_page():
    # 结果号属于另一个架位 -> 同样判串页
    pages = [page(2, "p1", "S1"), page(4, "p9", "S1")]
    reports = [ocr(4, "p9", "S1", "R-X")]
    receipts = [receipt(2, "p1", 1, "R-X")]
    out = diagnose_order(pages=pages, ocr_reports=reports, receipts=receipts)
    prob = next(p for p in out["problem_pages"] if p["page_no"] == "p1")
    assert prob["issue_code"] == ISSUE_CROSSED_PAGE
    assert prob["result_actual_position"] == 4
    assert prob["result_actual_page_no"] == "p9"


def test_summary_counts_and_stable_order():
    pages = [
        page(4, "b", "S1"),
        page(2, "a", "S1"),
        page(2, "b", "S1"),
        page(2, "c", "S1"),
    ]
    reports = [
        ocr(2, "a", "S1", "RA"),
        ocr(2, "b", "S1", "RB"),
        # 2/c 无 OCR
        ocr(4, "b", "S1", "R4"),
    ]
    receipts = [
        receipt(2, "a", 1, "RA"),                      # 健康
        receipt(2, "b", 1, "GHOST"),                  # 引用未到（等待）
        # 2/c 缺回执（等待）
        receipt(4, "b", 1, "RA"),                     # 串页，且本页有结果可重建
    ]
    out = diagnose_order(pages=pages, ocr_reports=reports, receipts=receipts)
    assert out["registered_pages"] == 4
    assert out["healthy_pages"] == 1
    assert out["problem_count"] == 3
    # 稳定顺序：先架位后页码
    keys = [(p["position"], p["page_no"]) for p in out["problem_pages"]]
    assert keys == [(2, "b"), (2, "c"), (4, "b")]
    summary = out["summary"]
    assert summary["by_issue"][ISSUE_MISSING_RECEIPT] == 1
    assert summary["by_issue"][ISSUE_OCR_NOT_ARRIVED] == 1
    assert summary["by_issue"][ISSUE_CROSSED_PAGE] == 1
    assert summary["by_issue"][ISSUE_OLD_SCAN] == 0
    assert summary["pending_pages"] == 2
    assert summary["by_action"][ACTION_AWAIT] == 2
    assert summary["by_action"][ACTION_REBUILD] == 1
    # 同一已提交状态反复查询结果完全一致
    again = diagnose_order(pages=pages, ocr_reports=reports, receipts=receipts)
    assert again["problem_pages"] == out["problem_pages"]
