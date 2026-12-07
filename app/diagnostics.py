"""抽查单 OCR / 索引对账诊断（纯领域逻辑，不依赖数据库与 HTTP）。

背景
----
全文库搜不到某档案页时，馆员要判断是 **OCR 没跑** 还是 **索引建错了**。
一张抽查单登记了“抽中架位 -> 页码 -> 当前扫描件编号”，随后会收到两类回报：

* OCR 回报（``ocr_reports``）：在某架位某页码上、对某扫描件编号识别出一个
  **唯一结果号**（``result_no``）。同一结果号原样重报只记一次；
  同号改指别的来源（架位/页码/扫描件）必须退回，不允许静默改写。
* 索引回执（``index_receipts``）：索引端按架位+页码报“实际采用的结果号”及
  同页递增的 **序号**（``seq``）。回执可能先于 OCR 回报到达；
  同页同序号改指另一结果必须退回。**对账只采用每页收到的最大序号**。

四类问题（``issue_code``）
--------------------------
1. ``MISSING_INDEX_RECEIPT``        缺索引回执（等待类，先保留疑点）
2. ``REFERENCED_OCR_NOT_ARRIVED``   索引引用的识别回报还没到（等待类，保留疑点）
3. ``INDEX_CROSSED_PAGE``           索引串页：采用的结果号属于本架位别的页码
4. ``INDEX_USED_OLD_SCAN``          索引用了旧扫描件：结果号在本页但扫描件编号
                                     与该页当前扫描件不一致

处置建议（``action``）
----------------------
* 等待类（前两类）：``AWAITING_REPORTS`` —— 先保留疑点，等迟到的回报到齐再判。
* 已坐实问题（后两类）：
  - 本页“当前扫描件”已有 OCR 结果 -> ``REBUILD_INDEX``，并列出可用结果号；
  - 本页当前扫描件没有任何 OCR 结果 -> ``RERUN_OCR``，提示先补跑 OCR。
"""

from __future__ import annotations

from typing import Any, Sequence

MAX_CODE_LEN = 128
MAX_PAGE_NO_LEN = 64

# 稳定的机器可读问题码与中文说明
ISSUE_MISSING_RECEIPT = "MISSING_INDEX_RECEIPT"
ISSUE_OCR_NOT_ARRIVED = "REFERENCED_OCR_NOT_ARRIVED"
ISSUE_CROSSED_PAGE = "INDEX_CROSSED_PAGE"
ISSUE_OLD_SCAN = "INDEX_USED_OLD_SCAN"

ISSUE_LABELS = {
    ISSUE_MISSING_RECEIPT: "缺索引回执",
    ISSUE_OCR_NOT_ARRIVED: "所引用的识别回报未到",
    ISSUE_CROSSED_PAGE: "索引串页",
    ISSUE_OLD_SCAN: "索引用了旧扫描件",
}

# 处置建议
ACTION_AWAIT = "AWAITING_REPORTS"
ACTION_REBUILD = "REBUILD_INDEX"
ACTION_RERUN_OCR = "RERUN_OCR"

ACTION_LABELS = {
    ACTION_AWAIT: "等待回报，先保留疑点",
    ACTION_REBUILD: "用列出的当前扫描件 OCR 结果号重建索引",
    ACTION_RERUN_OCR: "本页当前扫描件缺 OCR 结果，请补跑 OCR",
}

# 等待类问题码集合（先保留疑点，不给重建/补跑结论）
PENDING_ISSUES = frozenset({ISSUE_MISSING_RECEIPT, ISSUE_OCR_NOT_ARRIVED})


class DiagnosticError(Exception):
    """诊断域校验失败；携带机器可读 code、HTTP 状态码与附加字段。"""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 422,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = extra


# ---------------------------------------------------------------------------
# 字段规范化（页码/编号允许整数或字符串；扫描件编号、结果号按字符串保留原样）
# ---------------------------------------------------------------------------

def _clean_code(value: Any, field: str, code: str, *, max_len: int = MAX_CODE_LEN) -> str:
    if isinstance(value, bool):
        raise DiagnosticError(code, f"{field}不能是布尔值", field=field)
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        if not value.is_integer():
            raise DiagnosticError(code, f"{field}若是数字必须是整数", field=field)
        text = str(int(value))
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise DiagnosticError(
            code, f"{field}必须是字符串或整数", field=field,
            received_type=type(value).__name__,
        )
    if not text:
        raise DiagnosticError(code, f"{field}不能为空", field=field)
    if len(text) > max_len:
        raise DiagnosticError(
            code, f"{field}长度超过 {max_len} 个字符", field=field, length=len(text)
        )
    return text


def normalize_page_no(value: Any) -> str:
    return _clean_code(value, "页码 page_no", "INVALID_PAGE_NO", max_len=MAX_PAGE_NO_LEN)


def normalize_scan_no(value: Any) -> str:
    return _clean_code(value, "扫描件编号 scan_no", "INVALID_SCAN_NO")


def normalize_result_no(value: Any) -> str:
    return _clean_code(value, "识别结果号 result_no", "INVALID_RESULT_NO")


def normalize_position(value: Any, *, n: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DiagnosticError(
            "INVALID_POSITION",
            "架位 position 必须是整数",
            received_type=type(value).__name__,
        )
    if value < 1:
        raise DiagnosticError("INVALID_POSITION", "架位 position 必须 >= 1", position=value)
    if n is not None and value > n:
        raise DiagnosticError(
            "POSITION_OUT_OF_RANGE",
            f"架位 position={value} 超出抽查单范围 1..{n}",
            position=value, n=n,
        )
    return value


def normalize_seq(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DiagnosticError(
            "INVALID_SEQ", "序号 seq 必须是整数", received_type=type(value).__name__
        )
    if value < 1:
        raise DiagnosticError("INVALID_SEQ", "序号 seq 必须 >= 1", seq=value)
    return value


# ---------------------------------------------------------------------------
# 纯函数对账：输入均为“同一已提交状态”下的只读快照
# ---------------------------------------------------------------------------

def _page_key(rec: dict[str, Any]) -> tuple[int, str]:
    return int(rec["position"]), str(rec["page_no"])


def diagnose_order(
    *,
    pages: Sequence[dict[str, Any]],
    ocr_reports: Sequence[dict[str, Any]],
    receipts: Sequence[dict[str, Any]],
    order_no: str | None = None,
) -> dict[str, Any]:
    """对一张抽查单的已登记页做诊断，只返回有问题的页。

    参数
    ----
    pages:        已登记页 ``{position, page_no, current_scan_no}``
    ocr_reports:  OCR 回报 ``{position, page_no, scan_no, result_no}``
    receipts:     索引回执 ``{position, page_no, seq, result_no}``

    返回
    ----
    ``{"order_no", "registered_pages", "problem_pages", "problem_count",
       "healthy_pages", "summary": {...按问题码/建议聚合...}}``。
    只查已提交状态、纯读不写；同一状态反复查询结果稳定一致。
    """
    # 1) OCR：结果号 -> 回报记录；同页 -> 全部回报（用于找“当前扫描件的可用结果”）
    ocr_by_result: dict[str, dict[str, Any]] = {}
    ocr_by_page: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for rep in ocr_reports:
        record = dict(rep)
        record["position"] = int(record["position"])
        record["page_no"] = str(record["page_no"])
        ocr_by_result[str(record["result_no"])] = record
        ocr_by_page.setdefault(_page_key(record), []).append(record)

    # 2) 回执按页分组，取每页最大序号（同序号已在写入侧保证唯一）
    receipts_by_page: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for rec in receipts:
        record = dict(rec)
        record["position"] = int(record["position"])
        record["page_no"] = str(record["page_no"])
        record["seq"] = int(record["seq"])
        receipts_by_page.setdefault(_page_key(record), []).append(record)

    adopted_by_page: dict[tuple[int, str], dict[str, Any]] = {}
    for key, group in receipts_by_page.items():
        adopted_by_page[key] = max(group, key=lambda r: r["seq"])

    problems: list[dict[str, Any]] = []
    issue_counter: dict[str, int] = {}
    action_counter: dict[str, int] = {}

    # 稳定顺序：架位、页码（字符串自然序）、登记先后
    ordered_pages = sorted(
        (dict(p) for p in pages),
        key=lambda p: (int(p["position"]), str(p["page_no"])),
    )

    for page in ordered_pages:
        position = int(page["position"])
        page_no = str(page["page_no"])
        current_scan = str(page["current_scan_no"])
        key = (position, page_no)
        adopted = adopted_by_page.get(key)

        issue_code: str
        detail: dict[str, Any] = {}

        if adopted is None:
            # ① 缺索引回执 —— 等待类
            issue_code = ISSUE_MISSING_RECEIPT
        else:
            ref_result_no = str(adopted["result_no"])
            ocr_match = ocr_by_result.get(ref_result_no)
            if ocr_match is None:
                # ② 回执先到 / OCR 回报迟到：引用的识别回报未到 —— 等待类
                issue_code = ISSUE_OCR_NOT_ARRIVED
                detail = {
                    "adopted_seq": adopted["seq"],
                    "referenced_result_no": ref_result_no,
                    "receipt_received_at": adopted.get("received_at"),
                }
            elif int(ocr_match["position"]) != position or str(ocr_match["page_no"]) != page_no:
                # ③ 索引串页：采用的结果号属于别的架位/页码
                issue_code = ISSUE_CROSSED_PAGE
                detail = {
                    "adopted_seq": adopted["seq"],
                    "referenced_result_no": ref_result_no,
                    "result_actual_position": int(ocr_match["position"]),
                    "result_actual_page_no": str(ocr_match["page_no"]),
                    "result_scan_no": str(ocr_match["scan_no"]),
                    "receipt_received_at": adopted.get("received_at"),
                }
            elif str(ocr_match["scan_no"]) != current_scan:
                # ④ 索引用了旧扫描件：结果号确属本页，但不是当前扫描件识别出来的
                issue_code = ISSUE_OLD_SCAN
                detail = {
                    "adopted_seq": adopted["seq"],
                    "referenced_result_no": ref_result_no,
                    "indexed_scan_no": str(ocr_match["scan_no"]),
                    "current_scan_no": current_scan,
                    "receipt_received_at": adopted.get("received_at"),
                }
            else:
                # 健康页：最大序号回执指向本页当前扫描件的 OCR 结果，不列入问题
                continue

        problem: dict[str, Any] = {
            "position": position,
            "page_no": page_no,
            "current_scan_no": current_scan,
            "issue_code": issue_code,
            "issue": ISSUE_LABELS[issue_code],
        }
        problem.update(detail)

        if issue_code in PENDING_ISSUES:
            # 等待回报的页先保留疑点，不给重建/补跑结论
            problem["action"] = ACTION_AWAIT
            problem["action_label"] = ACTION_LABELS[ACTION_AWAIT]
            problem["available_result_nos"] = []
            problem["recommendation"] = ACTION_LABELS[ACTION_AWAIT]
        else:
            # 已坐实的问题页：看本页当前扫描件有没有 OCR 结果
            available = sorted(
                str(r["result_no"])
                for r in ocr_by_page.get(key, [])
                if str(r["scan_no"]) == current_scan
            )
            if available:
                problem["action"] = ACTION_REBUILD
                problem["action_label"] = ACTION_LABELS[ACTION_REBUILD]
                problem["available_result_nos"] = available
                problem["recommendation"] = (
                    f"用当前扫描件 {current_scan} 的 OCR 结果号 "
                    f"{'、'.join(available)} 重建本页索引"
                )
            else:
                problem["action"] = ACTION_RERUN_OCR
                problem["action_label"] = ACTION_LABELS[ACTION_RERUN_OCR]
                problem["available_result_nos"] = []
                problem["recommendation"] = (
                    f"本页当前扫描件 {current_scan} 没有任何 OCR 结果，请先补跑 OCR"
                )

        problems.append(problem)
        issue_counter[issue_code] = issue_counter.get(issue_code, 0) + 1
        action_counter[problem["action"]] = action_counter.get(problem["action"], 0) + 1

    return {
        "order_no": order_no,
        "registered_pages": len(ordered_pages),
        "problem_count": len(problems),
        "healthy_pages": len(ordered_pages) - len(problems),
        "problem_pages": problems,
        "summary": {
            "by_issue": {code: issue_counter.get(code, 0) for code in ISSUE_LABELS},
            "by_action": {code: action_counter.get(code, 0) for code in ACTION_LABELS},
            "pending_pages": sum(issue_counter.get(code, 0) for code in PENDING_ISSUES),
        },
        "issue_codes": dict(ISSUE_LABELS),
        "action_codes": dict(ACTION_LABELS),
    }
