"""档架不相邻盒抽样的核心领域逻辑（仅用标准库，便于独立测试）。

模型
----
单个档架有 ``n`` 个盒，按摆放顺序编号为位置 ``1..n``（位置即数组下标 +1）。
一次抽查给定盒数 ``k``，合法样本是一个 ``k`` 元位置子集，且任意两个被选位置
都不相邻（``|x_i - x_j| >= 2``）。

关键双射
~~~~~~~~
把不相邻组合 ``x_1 < ... < x_k``（``x_{j+1} >= x_j + 2``）映射为普通组合::

    y_j = x_j - (j - 1)          # j 从 1 开始

则 ``1 <= y_1 < ... < y_k <= n - k + 1``，是 ``[1, n-k+1]`` 的一个普通
``k`` 元组合；逆映射 ``x_j = y_j + (j - 1)``。因此在 ``[1, n-k+1]`` 上
均匀抽一个普通 ``k`` 组合，再逆映射，就得到所有合法组合上的等概率抽样。

合法组合总数为 ``C(n-k+1, k)``。
"""

from __future__ import annotations

import math
import random
from fractions import Fraction
from typing import Any, Iterable, Sequence

MAX_BOXES = 100
MAX_BOX_NO_LEN = 64


class SamplingError(Exception):
    """业务规则校验失败；携带机器可读 code 与附加字段。"""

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
# 盒号规范化与底册校验
# ---------------------------------------------------------------------------

def coerce_box_no(value: Any, *, index: int | None = None) -> str:
    """把 JSON 中可能出现的字符串/整数盒号规范化为非空字符串。"""
    where = f"第 {index} 个盒号" if index is not None else "盒号"
    if isinstance(value, bool):  # bool 是 int 的子类，先排除
        raise SamplingError(
            "INVALID_BOX_NO", f"{where}不能是布尔值",
            received=str(value),
        )
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise SamplingError(
                "INVALID_BOX_NO", f"{where}若是数字必须是整数",
                received=repr(value),
            )
        text = str(int(value))
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise SamplingError(
            "INVALID_BOX_NO", f"{where}必须是字符串或整数",
            received_type=type(value).__name__,
        )
    if not text:
        raise SamplingError("EMPTY_BOX_NO", f"{where}为空")
    if len(text) > MAX_BOX_NO_LEN:
        raise SamplingError(
            "BOX_NO_TOO_LONG",
            f"{where}长度超过 {MAX_BOX_NO_LEN} 个字符",
            box_no=text,
        )
    return text


def coerce_box_list(value: Any) -> list[str]:
    """接受 ``["A", 1]`` 或 ``[{"box_no": "A"}, ...]`` 形式的有序盒号列表。"""
    if not isinstance(value, list):
        raise SamplingError(
            "INVALID_ROSTER", "box_numbers 必须是按摆放顺序排列的盒号数组",
            received_type=type(value).__name__,
        )
    if len(value) == 0:
        raise SamplingError(
            "EMPTY_ROSTER", "盒号列表不能为空：单个档架至少需要 1 个盒",
        )
    if len(value) > MAX_BOXES:
        raise SamplingError(
            "TOO_MANY_BOXES",
            f"单个档架最多接收 {MAX_BOXES} 盒，本次提交 {len(value)} 盒",
            max_boxes=MAX_BOXES,
            received_count=len(value),
        )
    boxes: list[str] = []
    for idx, item in enumerate(value, start=1):
        if isinstance(item, dict):
            picked = None
            for key in ("box_no", "boxNumber", "box_nos", "no", "number", "id"):
                if key in item and item[key] is not None:
                    picked = item[key]
                    break
            if picked is None:
                raise SamplingError(
                    "INVALID_BOX_NO",
                    f"第 {idx} 个盒号对象缺少 box_no 字段",
                    index=idx,
                )
            boxes.append(coerce_box_no(picked, index=idx))
        else:
            boxes.append(coerce_box_no(item, index=idx))
    return boxes


def validate_k(n: int, k: Any) -> int:
    if isinstance(k, bool) or not isinstance(k, int):
        raise SamplingError(
            "INVALID_K", "抽取盒数 k 必须是整数",
            received_type=type(k).__name__,
        )
    if k < 1:
        raise SamplingError(
            "INVALID_K", "抽取盒数 k 必须 >= 1", k=k,
        )
    max_feasible = (n + 1) // 2  # 长度 n 的路径上最大独立集大小
    if k > max_feasible:
        raise SamplingError(
            "NO_VALID_COMBINATION",
            f"架上共 {n} 盒，不含相邻盒的组合最多只能抽 {max_feasible} 盒；"
            f"给定 k={k} 时不存在任何合法组合",
            n=n,
            k=k,
            max_feasible_k=max_feasible,
        )
    return k


# ---------------------------------------------------------------------------
# 组合计数与精确入样概率
# ---------------------------------------------------------------------------

def count_no_adjacent(length: int, k: int) -> int:
    """长度为 ``length`` 的位置序列中，选 ``k`` 个互不相邻位置的组合数。

    经典公式 ``C(length - k + 1, k)``；非法参数返回 0。
    """
    if length < 0 or k < 0:
        return 0
    if k == 0:
        return 1
    if k > length:
        return 0
    return math.comb(length - k + 1, k)


def count_combinations_containing(n: int, k: int, position: int) -> int:
    """包含指定位置（1-based）的合法 k 组合数量（精确大整数）。"""
    if not (1 <= position <= n):
        raise ValueError(f"position {position} 超出 1..{n}")
    # 与 position 至少隔一个位置：左侧可用段为 1..position-2，右侧为 position+2..n
    left_len = max(0, position - 2)
    right_len = max(0, n - position - 1)
    total = 0
    for left_pick in range(k):  # 左侧选 left_pick 个，右侧选 k-1-left_pick 个
        right_pick = k - 1 - left_pick
        total += (
            count_no_adjacent(left_len, left_pick)
            * count_no_adjacent(right_len, right_pick)
        )
    return total


def max_sample_size_containing(n: int, position: int) -> int:
    """包含 ``position`` 的最大合法样本量（判断该盒是否“永远抽不到”）。"""
    left_len = max(0, position - 2)
    right_len = max(0, n - position - 1)
    return 1 + (left_len + 1) // 2 + (right_len + 1) // 2


def build_probabilities(box_numbers: Sequence[str], k: int) -> tuple[list[dict[str, Any]], int]:
    """返回每盒的精确入样概率列表与合法组合总数。

    每个元素含 ``position``（1-based 摆放位）、``box_no``、
    ``fraction``（Fraction）、``numerator``/``denominator``（约分后）、
    ``probability``（float，仅供展示）与 ``inclusion_probability``（"p/q" 字符串）。
    """
    n = len(box_numbers)
    total = count_no_adjacent(n, k)
    if total <= 0:  # 理论上 validate_k 已拦截，这里双保险
        max_feasible = (n + 1) // 2
        raise SamplingError(
            "NO_VALID_COMBINATION",
            f"k={k} 对 n={n} 不存在不含相邻盒的组合（最大可抽 {max_feasible} 盒）",
            n=n, k=k, max_feasible_k=max_feasible,
        )
    rows: list[dict[str, Any]] = []
    for position, box_no in enumerate(box_numbers, start=1):
        containing = count_combinations_containing(n, k, position)
        frac = Fraction(containing, total)
        rows.append(
            {
                "position": position,
                "box_no": box_no,
                "containing_combinations": containing,
                "total_combinations": total,
                "fraction": frac,
                "numerator": frac.numerator,
                "denominator": frac.denominator,
                "probability": float(frac),
                "inclusion_probability": _fraction_text(frac),
                "ht_weight": _fraction_text(Fraction(frac.denominator, frac.numerator))
                if frac.numerator > 0
                else None,
            }
        )
    return rows, total


def _fraction_text(frac: Fraction) -> str:
    if frac.denominator == 1:
        return str(frac.numerator)
    return f"{frac.numerator}/{frac.denominator}"


def find_unsamplable(
    box_numbers: Sequence[str], k: int
) -> list[dict[str, Any]]:
    """找出在给定 k 下入样概率严格为 0 的盒（永远抽不到）。"""
    rows, _ = build_probabilities(box_numbers, k)
    dead: list[dict[str, Any]] = []
    for row in rows:
        if row["fraction"] == 0:
            dead.append(
                {
                    "position": row["position"],
                    "box_no": row["box_no"],
                    "max_sample_size": max_sample_size_containing(
                        len(box_numbers), row["position"]
                    ),
                }
            )
    return dead


# ---------------------------------------------------------------------------
# 等概率抽样
# ---------------------------------------------------------------------------

def make_rng(seed: int | str | bytes | None) -> random.Random:
    if seed is None:
        return random.Random()  # 系统熵
    return random.Random(seed)


def draw_positions(n: int, k: int, rng: random.Random) -> list[int]:
    """均匀抽取一组互不相邻位置（1-based，升序）。

    通过上述双射在 ``k`` 元普通组合上做 ``rng.sample``；
    因为 ``n <= 100``，映射域 ``n-k+1 <= 100``，无需枚举天文数字的组合数。
    """
    transformed_size = n - k + 1  # y 的取值上界 m
    ys = sorted(rng.sample(range(1, transformed_size + 1), k))
    positions = [y + offset for offset, y in enumerate(ys)]
    # 不变量自检（开销极小）
    assert len(positions) == k
    assert all(1 <= p <= n for p in positions)
    assert all(b - a >= 2 for a, b in zip(positions, positions[1:]))
    return positions


def draw_sample(
    box_numbers: Sequence[str],
    k: int,
    seed: int | str | None = None,
) -> dict[str, Any]:
    """完成一次完整抽单：校验 -> 概率 -> 等概率抽组。"""
    n = len(box_numbers)
    validate_k(n, k)
    prob_rows, total = build_probabilities(box_numbers, k)
    dead = [r for r in prob_rows if r["fraction"] == 0]
    if dead:
        # 由服务层转换为 SamplingError；这里也直接给出结构化结果
        details = [
            {"position": r["position"], "box_no": r["box_no"]} for r in dead
        ]
        raise SamplingError(
            "UNSAMPLABLE_BOXES",
            f"给定 k={k} 时，{len(details)} 个盒在所有不含相邻盒的组合中"
            f"入样概率为 0（永远抽不到），已退回："
            + "、".join(f"第{d['position']}位《{d['box_no']}》" for d in details),
            unsamplable_boxes=[d["box_no"] for d in details],
            unsamplable_positions=[d["position"] for d in details],
            unsamplable=details,
            max_feasible_k=(n + 1) // 2,
        )
    rng = make_rng(seed)
    positions = draw_positions(n, k, rng)
    sampled_boxes = [box_numbers[p - 1] for p in positions]
    return {
        "n": n,
        "k": k,
        "total_combinations": total,
        "probability_rows": prob_rows,
        "sampled_positions": positions,
        "sampled_boxes": sampled_boxes,
        "seed": None if seed is None else str(seed),
    }


# ---------------------------------------------------------------------------
# Horvitz-Thompson 回推整架错录率
# ---------------------------------------------------------------------------

def ht_estimate_rate(
    observations: Iterable[dict[str, Any]],
    probability_by_box: dict[str, Fraction],
    n: int,
) -> dict[str, Any]:
    """Horvitz-Thompson 估计整架总量/比率。

    ``observations`` 为抽中盒的实测值 ``y_i``（如盒错录指示 0/1，或盒内错录率）。
    估计量 ``\\hat Y = Σ_{i∈s} y_i / p_i``，整架比率 ``\\hat R = \\hat Y / n``。
    调用方需保证每个抽中盒都有观测。
    """
    total = Fraction(0, 1)
    weighted: list[dict[str, Any]] = []
    for obs in observations:
        box_no = obs["box_no"]
        value: Fraction = obs["value"]
        p = probability_by_box[box_no]
        contribution = value / p
        total += contribution
        weighted.append(
            {
                "box_no": box_no,
                "value": _fraction_text(value) if value.denominator != 1 else str(value.numerator),
                "inclusion_probability": _fraction_text(p),
                "weighted_contribution": _fraction_text(contribution),
                "weighted_contribution_float": float(contribution),
            }
        )
    rate = total / n
    return {
        "estimator": "Horvitz-Thompson",
        "estimated_total": _fraction_text(total),
        "estimated_total_float": float(total),
        "shelf_size_n": n,
        "estimated_rate": _fraction_text(rate),
        "estimated_rate_float": float(rate),
        "weighted": weighted,
    }
